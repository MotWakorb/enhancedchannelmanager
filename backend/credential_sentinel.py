"""The redaction sentinel and its consumer-side predicates (bead ``…-6pilh``).

Cross-cutting utility (``docs/style_guide.md`` — "cross-cutting utilities at top
level"): a leaf module with no ECM imports, so both the artifact PRODUCER
(``routers.backup``) and the restore CONSUMERS (``dbas.importers.*``,
``config``) can share one definition without an import cycle.

WHY THIS EXISTS
---------------

The DBAS backup pipeline is redact-by-default: every credential-class value is
replaced with :data:`REDACTION_SENTINEL` before a byte enters the archive
(``routers.backup._redact_credentials_deep``). That is correct. What was missing
was the other half of the contract — the restore side had no way to RECOGNIZE
the placeholder, so it wrote the literal string straight into the destination's
credential field.

The failure mode that produced this module: a restored Xtream-Codes M3U account
whose ``password`` was the 14-character string ``***REDACTED***``. It presents
as fully configured — the UI shows a populated field and every truthiness-based
"is a credential present?" probe returns True — and then fails at the provider
with a 512, materializing zero streams. That is strictly WORSE than an empty
password, which is visibly incomplete and prompts the operator to act.

THE TWO RULES
-------------

1. **Never write the sentinel into a destination field.** Strip it and leave the
   credential unset (:func:`strip_redaction_sentinels`).
2. **Never let a presence check be fooled by it.** A value ECM itself wrote as a
   placeholder is ABSENT, not present (:func:`credential_is_present`).

Detection is by VALUE, not by key name. A key-name denylist has to be kept in
sync with every producer; "this exact string is our own placeholder" is true
regardless of which field carries it, including keys nested inside
``custom_properties`` blobs.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

# The single placeholder the backup pipeline substitutes for a credential-class
# value. Kept verbatim (not derived) because it is part of the on-disk artifact
# format: artifacts written by earlier ECM builds carry this exact string, and a
# restore of one of those must still recognize it.
REDACTION_SENTINEL = "***REDACTED***"

# Shared producer-side credential vocabulary. Keeping these names in this leaf
# lets logging and backup code harvest the same values without importing a
# FastAPI router into the logging path.
ADMIN_ONLY_READ_REDACTED_FIELDS: frozenset[str] = frozenset(
    {
        "discord_webhook_url",
        "telegram_bot_token",
        "telegram_chat_id",
    }
)
SETTINGS_CREDENTIAL_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            "password",
            "dispatcharr_api_key",
            "api_key",
            "smtp_password",
            "smtp_user",
            "telegram_bot_token",
            "mcp_api_key",
            "emby_api_key",
            "jellyfin_api_key",
            "plex_token",
            *sorted(ADMIN_ONLY_READ_REDACTED_FIELDS),
        )
    )
)
ALERT_METHOD_CREDENTIAL_KEYS: tuple[str, ...] = (
    "password",
    "bot_token",
    "webhook_url",
    "api_key",
    "access_token",
)
# The operator's name for each credential field a restore can ask to have
# re-entered (bead 5z0l7), as the Settings, Alert Methods and Dispatcharr pages
# label them. The one source: ``routers.settings`` reads its secret-destination
# labels from here, and :meth:`RestoreReport.record_credential_reentry` writes
# them onto each re-entry row. tests/dbas/test_5z0l7_credential_field_labels.py
# fails if a field in SETTINGS_CREDENTIAL_FIELDS or an alert-method field has
# no label.
SETTINGS_CREDENTIAL_LABELS: dict[str, str] = {
    "password": "Dispatcharr password",
    "dispatcharr_api_key": "Dispatcharr API key",
    # The legacy mirror of dispatcharr_api_key (bd-jmi1c): the same secret.
    "api_key": "Dispatcharr API key",
    "smtp_password": "SMTP password",
    "smtp_user": "SMTP username",
    "mcp_api_key": "MCP API key",
    "emby_api_key": "Emby API key",
    "jellyfin_api_key": "Jellyfin API key",
    "plex_token": "Plex token",
    "discord_webhook_url": "Discord webhook URL",
    "telegram_bot_token": "Telegram bot token",
    "telegram_chat_id": "Telegram chat ID",
}
# The operator's name for every other ECM setting (bead 9bspb), so a restore's
# ECM-settings skip rows can name a setting as the Settings page does instead
# of printing its key. Credential settings keep their label in
# SETTINGS_CREDENTIAL_LABELS above; settings_field_label() reads both.
# tests/dbas/test_9bspb_restore_text.py fails if a settings model field has
# no label in either table.
SETTINGS_FIELD_LABELS: dict[str, str] = {
    "allow_multi_provider_auto_sync": "Allow multi-provider auto-sync on shared groups",
    "auth_method": "Dispatcharr authentication method",
    "auto_creation_exclude_auto_sync_groups": "Exclude streams in Auto Channel Sync groups",
    "auto_creation_excluded_groups": "Channel Pipeline M3U group exclusions",
    "auto_creation_excluded_terms": "Channel Pipeline stream name exclusions",
    "auto_creation_run_on_refresh_disabled": "Channel Pipeline circuit breaker (Run on M3U refresh paused)",
    "auto_creation_snapshot_days": "Channel Pipeline snapshot retention (days)",
    "auto_creation_snapshot_max": "Channel Pipeline snapshots kept",
    "auto_hide_broken_channels_enabled": "Hide channels whose streams all fail probes",
    "auto_hide_broken_flags": "Probe flags that count a stream as broken (auto-hide)",
    "auto_hide_outage_guard_percent": "Auto-hide outage guard (largest share hidden in one run, %)",
    "auto_rename_channel_number": "Auto-rename channel when number changes",
    "auto_reorder_after_probe": "Auto-reorder streams after probe",
    "backend_log_file_backup_count": "Backend log files kept",
    "backend_log_file_max_bytes": "Backend log file size limit (bytes)",
    "backend_log_level": "Backend log level",
    "bitrate_sample_duration": "Bitrate measurement duration",
    "black_screen_detection_enabled": "Black screen detection",
    "black_screen_sample_duration": "Black screen sample duration (seconds)",
    "channel_number_separator": "Channel number separator",
    "country_separator": "Country prefix separator",
    "custom_network_prefixes": "Custom network prefixes",
    "custom_network_suffixes": "Custom network suffixes",
    "custom_normalization_tags": "Custom normalization tags",
    "date_format": "Date format",
    "dedup_m3u_toast_suppressed": "Suppress pending-merges toast after M3U refresh",
    "dedup_threshold": "Dedup confidence threshold",
    "default_channel_profile_ids": "Default profiles for new channels",
    "deprioritize_black_screen": "Deprioritize black screen streams",
    "deprioritize_failed_streams": "Deprioritize failed streams",
    "deprioritize_low_bitrate": "Deprioritize low bitrate streams",
    "deprioritize_low_fps": "Deprioritize low FPS streams",
    "deprioritize_stalled": "Deprioritize stalled streams",
    "deprioritize_unstable": "Deprioritize unstable streams",
    "disabled_builtin_tags": "Disabled built-in tags",
    "emby_base_url": "Emby base URL",
    "emby_enabled": "Emby user attribution enabled",
    "epg_auto_match_threshold": "EPG auto-match confidence threshold",
    "event_sync_team_aliases": "Event Sync team aliases",
    "failed_stream_sort_order": "Failed stream ordering",
    "frontend_log_level": "Frontend log level",
    "gracenote_conflict_mode": "Gracenote ID conflict handling",
    "hide_auto_sync_groups": "Hide auto-sync groups by default",
    "hide_epg_urls": "Hide EPG URLs",
    "hide_m3u_urls": "Hide M3U URLs",
    "hide_ungrouped_streams": "Hide ungrouped streams",
    "include_channel_number_in_name": "Include channel number in name",
    "include_country_in_name": "Normalize country prefix format",
    "jellyfin_base_url": "Jellyfin base URL",
    "jellyfin_enabled": "Jellyfin user attribution enabled",
    "last_auto_creation_consumed_refresh_at": "Last M3U refresh the Channel Pipeline used",
    "last_m3u_refresh_completed_at": "Last M3U refresh time",
    "league_delimiter_heal_applied": "One-time league name separator repair done",
    "linked_m3u_accounts": "Linked M3U accounts",
    "low_bitrate_threshold": "Low bitrate threshold",
    "low_fps_threshold": "Low FPS threshold",
    "m3u_account_priorities": "M3U account priorities",
    "m3u_change_log_days": "M3U change log retention (days)",
    "m3u_snapshot_days": "M3U snapshot retention (days)",
    "max_auto_created_channels_per_run": "Channels the Channel Pipeline creates per run",
    "max_auto_creation_log_entries": "Channel Pipeline log entries kept per run",
    "max_concurrent_probes": "Max concurrent probes",
    "mcp_bulk_delete_hard_cap": "Bulk delete hard limit (MCP)",
    "mcp_bulk_delete_soft_cap": "Bulk delete warning limit (MCP)",
    "mcp_bulk_merge_hard_cap": "Bulk merge hard limit (MCP)",
    "mcp_bulk_merge_soft_cap": "Bulk merge warning limit (MCP)",
    "mcp_clear_auto_created_group_soft_cap": "Clear auto-created group warning limit (MCP)",
    "normalize_on_channel_create": "Apply normalization by default when creating channels",
    "parallel_probing_enabled": "Enable parallel probing",
    "playback_reconnect_threshold": "Playback reconnect threshold",
    "playback_start_failure_threshold": "Playback start-failure threshold",
    "plex_base_url": "Plex base URL",
    "plex_enabled": "Plex user attribution enabled",
    "probe_capacity_wait_timeout": "Capacity wait timeout (seconds)",
    "probe_retry_count": "Probe retry count",
    "probe_retry_delay": "Probe retry delay (seconds)",
    "profile_distribution_strategy": "Profile distribution strategy",
    "public_base_url": "Public base URL",
    "push_stream_stats_to_dispatcharr": "Reflect stream stats to Dispatcharr",
    "refresh_m3us_before_probe": "Refresh M3Us before probing",
    "remove_country_prefix": "Remove country prefix from names",
    "show_stream_urls": "Show stream URLs in the UI",
    "skip_recently_probed_hours": "Skip recently probed streams (hours)",
    "smtp_from_email": "SMTP from email",
    "smtp_from_name": "SMTP from name",
    "smtp_host": "SMTP host",
    "smtp_port": "SMTP port",
    "smtp_use_ssl": "SMTP security: SSL",
    "smtp_use_tls": "SMTP security: TLS (STARTTLS)",
    "ssrf_outbound_mode": "Outbound address policy",
    "stats_poll_interval": "Stats poll interval (seconds)",
    "stream_fetch_page_limit": "Stream fetch page limit",
    "stream_preview_mode": "Browser playback mode",
    "stream_probe_schedule_time": "Scheduled probe time",
    "stream_probe_timeout": "Probe timeout (seconds)",
    "stream_provider_cache_ttl": "Stream provider cache lifetime (seconds)",
    "stream_sort_enabled": "Smart Sort criteria enabled",
    "stream_sort_point_rules": "Smart Sort point rules",
    "stream_sort_priority": "Smart Sort criteria order",
    "stream_sort_strategy": "Smart Sort strategy",
    "stream_sort_tie_order": "Smart Sort tie order",
    "stream_user_agent": "Stream user-agent",
    "stream_warning_excluded_groups": "Groups left out of the channels-without-streams warning",
    "stream_warning_exclusions_dropped": "Dropped channels-without-streams warning exclusions",
    "strike_threshold": "Strike threshold",
    "telemetry_client_errors_enabled": "Client error telemetry enabled",
    "telemetry_write_interval": "Telemetry write interval (seconds)",
    "theme": "Theme",
    "timezone_preference": "Default timezone for regional channel variants",
    "trusted_media_networks": "Trusted media networks",
    "unique_client_connection_days": "Client connection history retention (days)",
    "url": "Dispatcharr URL",
    "use_resdet_for_resolution": "Use resdet for resolution detection",
    "use_ws_channel_stats": "Use WebSocket channel stats",
    "user_timezone": "Timezone",
    "user_username_cache_ttl": "Dispatcharr username cache lifetime (seconds)",
    "username": "Dispatcharr username",
    "vlc_open_behavior": "Open in VLC behavior",
    "ws_suppress_poll_when_healthy": "Pause polling while WebSocket is healthy",
}
_ALERT_METHOD_FIELD_LABELS: dict[str, str] = {
    "password": "Password",
    "username": "Username",
    "bot_token": "Bot token",
    "chat_id": "Chat ID",
    "webhook_url": "Webhook URL",
    "api_key": "API key",
    "access_token": "Access token",
    "topic": "Topic",
    "server_url": "Server URL",
    "to_emails": "Recipients",
}
# Where one method type's form names a field differently.
_ALERT_METHOD_TYPE_FIELD_LABELS: dict[tuple[str, str], str] = {
    ("discord", "username"): "Post as",
}
# Dispatcharr's own M3U account and EPG source fields.
_DISPATCHARR_FIELD_LABELS: dict[str, str] = {
    "password": "Password",
    "username": "Username",
    "url": "URL",
    "server_url": "Server URL",
    "api_key": "API key",
    # A Dispatcharr user's XC login, the "XC Password" field of its user form.
    "custom_properties.xc_password": "XC password",
}
_WEBHOOK_HEADER_PREFIX = "headers."


def credential_field_label(entity_type: object, field: str, *, method_type: str | None = None) -> str:
    """The operator's name for one credential field of a restored entity (bead 5z0l7).

    Args:
        entity_type: The entity's ``EntityType`` (or its value); compared as
            text so this leaf module imports nothing from ``dbas``.
        field: The field name or dotted path the restore recorded.
        method_type: For an alert method, its type (``"discord"``, ...).

    Returns:
        The label, or ``field`` itself when it is not one this table knows.
    """
    kind = str(getattr(entity_type, "value", entity_type))
    if kind == "ecm_settings":
        return SETTINGS_CREDENTIAL_LABELS.get(field, field)
    if kind == "alert_method":
        if field.startswith(_WEBHOOK_HEADER_PREFIX) and len(field) > len(_WEBHOOK_HEADER_PREFIX):
            return "%s header" % field[len(_WEBHOOK_HEADER_PREFIX):]
        typed = _ALERT_METHOD_TYPE_FIELD_LABELS.get((method_type or "", field))
        return typed or _ALERT_METHOD_FIELD_LABELS.get(field, field)
    return _DISPATCHARR_FIELD_LABELS.get(field, field)


def settings_field_label(key: str) -> str:
    """The Settings page's name for one ECM setting (bead 9bspb).

    Credential settings first (:data:`SETTINGS_CREDENTIAL_LABELS`, the table
    re-entry rows use), then every other setting
    (:data:`SETTINGS_FIELD_LABELS`). A key neither table knows, such as one a
    newer version's backup carries, is returned as it is: it has no page.
    """
    return SETTINGS_CREDENTIAL_LABELS.get(key) or SETTINGS_FIELD_LABELS.get(key, key)


def credential_field_labels(
    entity_type: object, fields: list[str], *, method_type: str | None = None,
) -> list[str]:
    """:func:`credential_field_label` for each field, in order, each label once."""
    labels = (credential_field_label(entity_type, field, method_type=method_type) for field in fields)
    return list(dict.fromkeys(labels))


CREDENTIAL_SECRET_KEYS: frozenset[str] = frozenset(
    {key.lower() for key in SETTINGS_CREDENTIAL_FIELDS}
    | {key.lower() for key in ALERT_METHOD_CREDENTIAL_KEYS}
    | {
        "password",
        "passwd",
        "secret",
        "secret_key",
        "access_key",
        "access_token",
        "refresh_token",
        "client_secret",
        "private_key",
        "auth_token",
        "bearer_token",
        "passphrase",
        # A Dispatcharr user's Xtream Codes login password, in clear in its
        # ``custom_properties`` and returned by ``GET /api/accounts/users/``.
        # Matching is by exact key name, so ``password`` alone missed it and
        # standard artifacts carried it (bead gb50p).
        "xc_password",
    }
)
PROVIDER_IDENTITY_KEYS: frozenset[str] = frozenset({"username"})

# Query-parameter names that make a URL credential-bearing. Providers routinely
# put the whole credential in the query string (``get.php?username=…&password=…``
# for a plain-M3U account, ``xmltv.php?username=…&password=…`` for an XC-derived
# EPG source), where NO credential-named dict key carries it and a key denylist
# is therefore blind. Short aliases are included because provider URLs use them.
URL_CREDENTIAL_QUERY_KEYS = frozenset(
    CREDENTIAL_SECRET_KEYS
    | PROVIDER_IDENTITY_KEYS
    | {"user", "pass", "pwd", "token", "apikey", "auth", "key", "sig", "signature"}
)

# The ``[0]`` list positions ``strip_redaction_sentinels`` writes into a
# dotted path, read back by :func:`value_at_path`. Pre-compiled on a literal
# pattern (``docs/style_guide.md`` — no bare ``re.*`` on a built pattern).
_INDEX_PATTERN = re.compile(r"(\d+)\]")

# Dotted-path segment marking a credential ECM read out of the DESTINATION'S OWN
# CACHE of the provider's reply rather than out of an operator-editable field
# (bead ``…-posm1``). Dispatcharr stores the ``player_api.php`` response on an
# Xtream-Codes M3U account profile as
# ``profiles[N].custom_properties.user_info``, and that blob echoes the
# ``username`` and ``password`` it authenticated with — so the deep redactor
# strips them there too, and the restore reports them as fields to re-enter.
#
# There is no field on any screen to re-enter them INTO. The blob is rewritten
# wholesale by the destination on its next successful refresh, using whatever
# credentials the operator DID enter. Measured live on 0.29.0 (bead ``…-ukjx5``):
# after B's real provider credentials were entered, the account's own
# ``username``/``password`` dropped out of the action item and the row survived
# on these two paths alone, so the operator's line still read "1 account(s) need
# credentials re-entered" after they had done exactly what it asked.
#
# An action item that cannot be cleared by performing it is bead ``…-kcfru``'s
# crying-wolf failure, and bead ``…-15g1j`` is the ruling: a FAITHFUL absence is
# not a shortfall. This is one — the destination is not missing anything it will
# not repopulate itself.
CACHED_PROVIDER_RESPONSE_SEGMENT = "custom_properties.user_info."


def credential_path_is_operator_actionable(path: object) -> bool:
    """True unless ``path`` names a destination-owned cached-response field.

    The predicate that keeps :meth:`RestoreReport.record_credential_reentry` from
    reporting work the operator cannot do. Matches on the dotted PATH that
    :func:`strip_redaction_sentinels` emits, so it is indifferent to which
    profile index the blob sits under (``profiles[0]`` and ``profiles[3]`` are
    the same fact) and it never suppresses a real field that merely shares a
    leaf name: ``username`` and ``profiles[0].username`` stay actionable, and so
    does anything else under ``custom_properties`` — ``xc_id`` and its siblings
    are not credentials and never reach this list at all.

    Args:
        path: One dotted path exactly as ``strip_redaction_sentinels`` emitted
            it. Coerced with ``str`` so a caller cannot suppress the check by
            handing over a non-string.

    Returns:
        True when the operator has somewhere to re-enter the credential.
    """
    return CACHED_PROVIDER_RESPONSE_SEGMENT not in str(path)


def is_redaction_sentinel(value: object) -> bool:
    """True iff ``value`` is exactly the redaction placeholder.

    Exact match only — no trimming, no case folding. A credential that merely
    resembles the sentinel is a real credential and must survive untouched.

    Args:
        value: Any value read out of an archive or a settings blob.

    Returns:
        True when the value is ECM's own placeholder.
    """
    return isinstance(value, str) and value == REDACTION_SENTINEL


def credential_is_present(value: object) -> bool:
    """True iff ``value`` is a usable credential — NOT merely truthy.

    Use this anywhere the question is "has the operator supplied this
    credential?". Plain truthiness answers YES for the placeholder, which is how
    a non-functional restored account passed a before/after credential-presence
    diff as byte-identical while the instance was dead.

    Args:
        value: The credential value to test.

    Returns:
        True when the value is non-empty and is not the redaction placeholder.
    """
    return bool(value) and not is_redaction_sentinel(value)


# Generic webhook header names whose value is a credential however short it
# is. Exact names, then substrings (``X-Auth-Token``, ``X-Api-Key``,
# ``X-Hub-Signature``, ``X-Pass``, ``X-Api``, ``X-Client-Id``).
# Proxy-Authorization is a forbidden webhook header.
_WEBHOOK_SECRET_HEADER_NAMES = frozenset({"authorization", "cookie"})
_WEBHOOK_SECRET_HEADER_PARTS = (
    "token", "key", "secret", "auth", "signature", "pass", "api", "client-id",
    "client_id", "clientid",
)
# A name match alone does not register a value this short: the persistent
# sweep has no length floor of its own, and a substring match also catches
# ``X-Monkey: 1`` or ``X-Token-Type: v2``, whose values are routine data.
WEBHOOK_NAMED_HEADER_MIN_LENGTH = 4
# Trade-off: a header value at least this
# long is treated as a credential whatever its name. Shorter values under an
# ordinary name (``Priority: 4``, ``Tags: warning``) are routine data, and
# registering them made the scrubber rewrite ordinary log and journal text.
WEBHOOK_SECRET_HEADER_MIN_LENGTH = 16


def webhook_header_value_is_secret(name: object, value: object) -> bool:
    """Whether a generic webhook header value goes to the log scrubber.

    Only the scrubber harvest narrows on this. API reads, backups and the
    restore merge treat EVERY header value as a secret.
    """
    if not isinstance(value, str) or not value:
        return False
    lowered = str(name).lower()
    if lowered in _WEBHOOK_SECRET_HEADER_NAMES or any(
        part in lowered for part in _WEBHOOK_SECRET_HEADER_PARTS
    ):
        return len(value) >= WEBHOOK_NAMED_HEADER_MIN_LENGTH
    return len(value) >= WEBHOOK_SECRET_HEADER_MIN_LENGTH


def collect_credential_values(
    obj: object,
) -> tuple[frozenset[str], frozenset[str]]:
    """Harvest raw secret and provider-identity values from a nested payload.

    Args:
        obj: An unredacted dict, list, or scalar payload.

    Returns:
        Secret values and provider-identity values, excluding empty strings and
        the redaction sentinel.
    """
    secrets: set[str] = set()
    identities: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("method_type") == "ntfy" and isinstance(node.get("config"), dict):
                topic = node["config"].get("topic")
                if isinstance(topic, str) and topic and topic != REDACTION_SENTINEL:
                    secrets.add(topic)
            if node.get("method_type") == "webhook" and isinstance(node.get("config"), dict):
                # A generic webhook's header values are masked in reads and
                # backups ALL of them, but only credential-looking ones are
                # harvested here (security review W-1): this set feeds the
                # process-wide scrubber, whose persistent sweep has no minimum
                # length, so ``Priority: 4`` rewrote every "4" in the log.
                headers = node["config"].get("headers")
                if isinstance(headers, dict):
                    for name, value in headers.items():
                        if (
                            isinstance(value, str) and value and value != REDACTION_SENTINEL
                            and webhook_header_value_is_secret(name, value)
                        ):
                            secrets.add(value)
            for key, value in node.items():
                key_lower = key.lower() if isinstance(key, str) else None
                if (
                    isinstance(value, str)
                    and value
                    and value != REDACTION_SENTINEL
                ):
                    if key_lower in CREDENTIAL_SECRET_KEYS:
                        secrets.add(value)
                    elif key_lower in PROVIDER_IDENTITY_KEYS:
                        identities.add(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return frozenset(secrets), frozenset(identities - secrets)


def merge_redacted_webhook_config(archived: dict, local: object) -> tuple[dict, list[str]]:
    """Fill a restored webhook's redacted URL and header values from the local row.

    The generic webhook alert method (GH #1026 part 2) keeps its secrets in
    ``webhook_url`` and in every value of its ``headers`` object. A standard
    backup carries the sentinel for each. Both restore paths (the legacy ZIP
    merge-back by row id and the DBAS importer by type and name) share this
    rule, so they cannot drift:

    * A header value is filled from the local row only for the SAME
      destination: the archived URL is redacted (and so becomes the local
      one) or equals the local URL. A crafted artifact therefore cannot pair
      this instance's bearer token with a URL it chose.
    * A redacted URL is filled from the local row only when every archived
      header value is redacted or equal to the local one, so it cannot pair
      this instance's URL with headers it chose either.
    * Header names match case-insensitively. Anything that stays redacted is
      left as the sentinel (fail closed: the sender refuses the placeholder)
      and is listed by field NAME (``webhook_url``, ``headers.<Name>``).

    Args:
        archived: The restored config, a JSON object.
        local: The same destination's current config on this instance, or
            anything else when there is none (or it is another type).

    Returns:
        ``(merged, unresolved)``: a new dict, and the names still redacted.
    """
    cfg = dict(archived)
    local_cfg = local if isinstance(local, dict) else {}
    local_url = local_cfg.get("webhook_url")
    raw_local_headers = local_cfg.get("headers")
    local_headers = {
        str(name).lower(): value
        for name, value in (raw_local_headers.items() if isinstance(raw_local_headers, dict) else ())
        if credential_is_present(value)
    }
    headers = cfg.get("headers")
    header_items = list(headers.items()) if isinstance(headers, dict) else []

    url = cfg.get("webhook_url")
    if is_redaction_sentinel(url):
        same_destination = credential_is_present(local_url) and all(
            is_redaction_sentinel(value) or local_headers.get(str(name).lower()) == value
            for name, value in header_items
        )
        if same_destination:
            cfg["webhook_url"] = local_url
    else:
        same_destination = credential_is_present(local_url) and url == local_url

    unresolved: list[str] = []
    if isinstance(headers, dict):
        merged_headers = {}
        for name, value in header_items:
            key = str(name).lower()
            if is_redaction_sentinel(value) and same_destination and key in local_headers:
                value = local_headers[key]
            if is_redaction_sentinel(value):
                unresolved.append(f"headers.{name}")
            merged_headers[name] = value
        cfg["headers"] = merged_headers
    if is_redaction_sentinel(cfg.get("webhook_url")):
        unresolved.insert(0, "webhook_url")
    return cfg, unresolved


def strip_redaction_sentinels(payload: dict) -> tuple[dict, list[str]]:
    """Remove every sentinel-valued key, at any depth, without mutating input.

    Removal (rather than rewriting to ``""``) is deliberate: an absent key means
    "unset" to Dispatcharr's serializers, which is the state an operator can
    see and fix. Falsy values (``None`` / ``""``) are NOT touched — those are
    meaningful "explicitly unset" values the artifact carries on purpose (the
    deep redactor preserves them for exactly that reason).

    Args:
        payload: A record decoded from a backup artifact. Nested dicts and lists
            are walked too, so a placeholder inside a ``custom_properties`` blob
            is caught as well.

    Returns:
        ``(cleaned, removed_paths)`` — a new dict with the placeholder keys
        dropped, and the dotted paths of the keys that were removed (field NAMES
        only, never values), in document order.
    """
    removed: list[str] = []
    cleaned = _strip(payload, "", removed)
    return cleaned, removed  # type: ignore[return-value]  # dict in, dict out


def _strip(node: object, prefix: str, removed: list[str]) -> object:
    """Recursive worker for :func:`strip_redaction_sentinels`."""
    if isinstance(node, dict):
        out: dict = {}
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if is_redaction_sentinel(value):
                removed.append(path)
                continue
            out[key] = _strip(value, path, removed)
        return out
    if isinstance(node, list):
        return [
            _strip(item, f"{prefix}[{index}]", removed)
            for index, item in enumerate(node)
        ]
    return node


def value_at_path(payload: object, path: str) -> object:
    """Read back the value at one dotted path from :func:`strip_redaction_sentinels`.

    That function reports WHICH keys it removed, as dotted paths
    (``password``, ``custom_properties.password``, ``profiles[0].password``).
    The other half of the round trip is asking a DIFFERENT record — the one the
    destination currently holds — what IT has at the same path, which is how a
    repeat cycle tells "the operator has since re-entered this" from "the
    destination still has nothing here" (bead ``…-ukjx5``).

    A path that does not resolve yields ``None``, which
    :func:`credential_is_present` then reads as ABSENT. That is the fail-loud
    direction on purpose: a destination record that does not expose the field at
    all cannot be shown to have the credential, and reporting an action item the
    operator can dismiss is recoverable, where silently dropping one is the
    failure this bead exists to end.

    Args:
        payload: The record to read — typically the destination entity as its
            list endpoint returned it.
        path: One dotted path exactly as ``strip_redaction_sentinels`` emitted it.

    Returns:
        The value at ``path``, or ``None`` when any segment does not resolve.
    """
    node: object = payload
    for segment in path.split("."):
        key, _, indexes = segment.partition("[")
        if key:
            if not isinstance(node, dict) or key not in node:
                return None
            node = node[key]
        for index in _INDEX_PATTERN.findall(indexes):
            if not isinstance(node, list):
                return None
            position = int(index)
            if position >= len(node):
                return None
            node = node[position]
    return node


def rewrite_known_credential_segments(
    candidate: str, secrets: frozenset, identities: frozenset
) -> str | None:
    """Replace path segments that LITERALLY carry a known credential.

    THE SHAPE THIS EXISTS FOR (measured against a real Xtream Codes
    provider on 2026-08-20). Every one of the 1,409,363 stream URLs in that
    provider's playlist put the account's username and password in path
    segments — ``/live/<user>/<pass>/<id>.ts`` and the ``movie`` / ``series``
    variants — while the SAME provider authenticated its guide endpoint by query
    string. Neither the key-name denylist (a stream's key is ``url``) nor
    :func:`routers.backup._url_carries_credentials` could see it, so the pair
    crossed to a sync destination intact, on every scheduled cycle, while the
    run reported that credentials had been stripped.

    WHY THIS IS NOT THE GUESSING THE OLD DOCSTRING REFUSED. It is still true that
    no GENERAL rule separates ``/live/u/p/1.ts`` from an ordinary path. This rule
    is not general: it compares each segment against the values the source
    instance ACTUALLY holds, raw and percent-decoded. A path is rewritten because
    it contains this operator's password, not because it looks like it might
    contain someone's.

    THE PASSWORD IS THE GATE, and that is the whole of the false-positive
    defence. A URL is only rewritten once one of its segments carries a known
    SECRET; only then is the IDENTITY half redacted alongside it. Without that
    gate an operator whose XC username happened to be a structural path word
    (``live``, ``movie``, ``news``) would have every URL on the instance mangled,
    including credential-free ones belonging to other providers. With it, a
    username collision can only occur inside a URL already proven to carry the
    password — where the address needs the operator's attention regardless, so
    the extra sentinel costs nothing.

    WHAT THE REPLICA GETS. The scheme, host, port, kind marker and stream id all
    survive; only the credential segments become the sentinel. Blanking the value
    instead would reproduce the blanked-address outcome one layer down — a replica
    holding streams with nowhere to point and no record of where they pointed.
    The destination reports the rewrite as a post-restore action item
    (``RestoreReport.stream_urls_redacted``) rather than absorbing it silently.

    Args:
        candidate: A single URL-shaped string.
        secrets: Known credential values (the authenticating half).
        identities: Known identity values (the identifying half).

    Returns:
        The rewritten URL, or ``None`` when no segment matched and the value must
        be left byte-identical.
    """
    if not secrets:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc or "/" not in parts.path:
        return None

    def carries(segment: str, values: frozenset) -> bool:
        # CONTAINMENT, not equality, and the whole segment then goes. A provider
        # that decorates the credential segment (``/<pass>-hd/``) is still
        # handing over the password, so equality would let it through; and a
        # segment that carries the password is not an address component worth
        # preserving byte-for-byte, so there is nothing to gain from splicing
        # only the matched run out of it. Whole-segment replacement is also the
        # only well-defined answer for a percent-encoded match, where the
        # matched span exists in the DECODED string and has no single
        # corresponding span in the encoded one.
        #
        # ``unquote`` never raises. A credential holding URL-reserved characters
        # arrives percent-encoded, and ``p%40ss`` is the same secret as ``p@ss``,
        # so an escape must not be a way through.
        return any(v in segment or v in unquote(segment) for v in values)

    segments = parts.path.split("/")
    if not any(carries(seg, secrets) for seg in segments):
        return None
    rewritten = [
        REDACTION_SENTINEL if carries(seg, secrets) or carries(seg, identities) else seg
        for seg in segments
    ]
    if rewritten == segments:
        return None
    return urlunsplit(
        (parts.scheme, parts.netloc, "/".join(rewritten), parts.query, parts.fragment)
    )


def url_is_redacted(value: object) -> bool:
    """True iff ``value`` is an address ECM cut a credential OUT of.

    The narrower sibling of :func:`url_can_serve`, and deliberately not the same
    question. ``url_can_serve`` answers "could this fetch anything?", which is
    ``False`` for an EMPTY url too; this one answers "is this our own record
    that the address carried a secret?" — the specific shortfall bead
    ``…-msqf7`` creates and bead ``…-ukjx5`` has to count on every cycle. An
    empty url is a different loss with a different remedy, and conflating them
    would put one population in the other's counter.

    Args:
        value: A ``url`` read off a stream record — archived or destination.

    Returns:
        True when the value is non-empty and carries the redaction placeholder.
    """
    return bool(value) and REDACTION_SENTINEL in str(value)


def url_can_serve(value: object) -> bool:
    """True iff ``value`` is an address that could actually fetch something.

    Use this anywhere the question is "does this stream have a usable address?".
    Plain truthiness answers YES for a redacted URL, which is how 53 channels on
    a replica fetched HTTP 404 while the run reported zero unplayable channels
    (bead ``…-1td94``).

    THE SECOND HALF OF :func:`credential_is_present`'S CONTRACT. That function
    covers a credential FIELD whose whole value ECM replaced. This one covers a
    URL that merely CONTAINS the placeholder: the credential-redacting producer
    (bead ``…-msqf7``) rewrites only the credential path segments of an Xtream
    Codes stream URL, so what crosses is a real-looking address —
    ``http://host/live/***REDACTED***/***REDACTED***/53.ts`` — that names where
    the stream pointed and resolves to nothing. Containment, not equality, is
    therefore the right test here, and equality the right test there.

    NOT A SUBSTITUTE FOR FETCHING. An address can be dead for reasons no local
    predicate can see (the provider revoked it, the host is gone). This answers
    the narrower question ECM can answer offline: is this an address at all, or
    is it ECM's own record that there ISN'T one? It exists as a single named
    function so a future reason an address is unusable is added HERE, once,
    rather than at each site that currently asks.

    Args:
        value: A ``url`` read off a stream record — archived or destination.

    Returns:
        True when the value is non-empty and carries no redaction placeholder.
    """
    return bool(value) and REDACTION_SENTINEL not in str(value)
