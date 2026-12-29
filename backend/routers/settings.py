"""
Settings router — Dispatcharr connection, preferences, and service management endpoints.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import asyncio
import copy
import logging
from collections.abc import Mapping
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt, field_validator
from sqlalchemy.orm import Session
from urllib.parse import urlparse, urlsplit, urlunparse

import journal
import journal_residue
from auth import (
    RequireAdminIfEnabled,
    RequireHumanAdminForOutboundPolicy,
    RequireHumanAdminForOutboundTest,
    RequireHumanAdminForServiceCredential,
    RequireHumanAdminForStatisticsReset,
)
from auth.dependencies import get_current_user, is_mcp_service_principal
from auth.mcp_service import rotate_mcp_service_credentials
from auth.confirmations import REVOKE_MCP_KEY_CONFIRMATION, require_typed_confirmation
from auth.settings import get_auth_settings
from config import (
    BACKEND_LOG_FILE_MAX_BACKUPS,
    BACKEND_LOG_FILE_MAX_BYTES,
    BACKEND_LOG_FILE_MIN_BACKUPS,
    BACKEND_LOG_FILE_MIN_BYTES,
    CLEANUP_RETENTION_MAX_DAYS,
    CLEANUP_RETENTION_MIN_DAYS,
    MCPApiKeyDurabilityIndeterminate,
    MCPApiKeyStorageError,
    get_settings,
    mcp_api_key_storage_error_detail,
    normalize_public_base_url,
    revoke_mcp_api_key as revoke_public_mcp_api_key,
    rotate_mcp_api_key as rotate_public_mcp_api_key,
    save_settings,
    clear_settings_cache,
    set_log_level,
    DispatcharrSettings,
    StreamSortPointRule,
    StreamSortStrategy,
    StreamSortTieOrder,
    stream_sort_point_rules_for_evaluator,
    MCP_SERVICE_FILE,
    MCP_SERVICE_FILENAME,
)
from dispatcharr_client import (
    DispatcharrClient,
    clamp_dispatcharr_version,
    classify_live_status_failure,
    dispatcharr_login_level_warning,
    dispatcharr_version_advisory,
    get_client,
    non_admin_user_level,
    reset_client,
    _settings_hash,
)
from emby_client import EmbyClient
from jellyfin_client import JellyfinClient
from plex_client import PlexClient
from media_connection_errors import (
    media_connection_error,
    media_server_origin,
    outbound_refusal_message,
    redact_media_diagnostic,
)
from cache import get_cache
from database import get_session
from discord_markdown import discord_body_for_log, no_mentions
from log_utils import (
    get_persistent_log_policy,
    redact_exception,
    redact_exception_text,
    redact_stored_credentials,
)
from credential_sentinel import (
    CREDENTIAL_SECRET_KEYS,
    PROVIDER_IDENTITY_KEYS,
    SETTINGS_CREDENTIAL_LABELS,
    is_redaction_sentinel,
)
from obfuscate import redact_url_credentials
from operator_time import is_accepted_timezone_name
from profile_recovery import recovery_destination
from settings_field_labels import settings_field_label
from notification_validation import (
    TELEGRAM_BOT_TOKEN_ERROR,
    is_redirect_status,
    is_valid_discord_webhook,
    is_valid_telegram_bot_token,
    redirect_refusal_message,
)
from stream_prober import StreamProber, get_prober, set_prober
from stream_user_agent import StreamUserAgent
from bandwidth_tracker import BandwidthTracker, get_tracker, set_tracker
from services.notification_service import create_notification_internal, update_notification_internal, delete_notifications_by_source_internal

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/settings", tags=["Settings"])

# GH #1253 (bead mowyv): a Settings save starts from the stored settings and
# overlays what the form sends, so a setting the form has no input for keeps
# its stored value. Retention windows, the Channel Pipeline auto-run circuit
# breaker and the MCP bulk caps used to reset to their defaults on every save
# because each such field had to be carried over by hand.
#
# The one field deliberately NOT carried over: ``api_key`` is the retired alias
# of ``dispatcharr_api_key`` (bd-jmi1c). A save has always left it empty for
# ``save_settings`` to mirror from the canonical field; keeping that means a
# stale legacy value on disk never outlives the canonical one.
_SETTINGS_NOT_CARRIED_OVER = frozenset({"api_key"})


def _merge_onto_stored_settings(current, form_values: dict) -> dict:
    """The stored settings, minus ``_SETTINGS_NOT_CARRIED_OVER``, with
    ``form_values`` laid over them."""
    merged = {
        name: copy.deepcopy(getattr(current, name))
        for name in DispatcharrSettings.model_fields
        if name not in _SETTINGS_NOT_CARRIED_OVER and name not in form_values
    }
    merged.update(form_values)
    return merged

# bd-snryv: serializes the entire stop/construct/set_tracker/set_prober/start
# sequence in ``_restart_background_services()``. Without it, two overlapping
# calls (the manual POST /restart-services racing the automatic rebuild this
# bead adds to ``update_settings()``, or two rapid settings saves) can
# interleave across that sequence — whichever ``set_tracker()``/``set_prober()``
# call lands last wins, orphaning the other call's live, running
# tracker/prober with no remaining reference able to stop it (a leak). One
# lock per process is correct here: there is exactly one tracker/prober
# singleton pair for the whole app, so there is nothing to shard the lock by.
_rebuild_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# kgz3k — field-level admin gate for POST /api/settings.
# ---------------------------------------------------------------------------
# POST /api/settings is ONE blob that mixes admin-only configuration
# (outbound base URLs, integration secrets, notification credentials,
# Dispatcharr connection) with per-user display preferences (theme,
# date_format). The whole endpoint historically had NO admin
# dependency, so any authenticated caller — INCLUDING the static MCP API
# key — could rewrite outbound base URLs + API keys, turning the runtime
# media-server pollers into an SSRF + key-exfiltration primitive.
#
# The gate is FIELD-LEVEL: a non-admin (auth enabled) may change ONLY
# allow-listed fields (none since bead 69z37); any attempt to CHANGE another
# field is rejected 403 with the refused settings named by their UI labels.
# A request that changes nothing passes. ``SettingsRequest`` field name -> ``DispatcharrSettings``
# attribute name; only the attribute on the LEFT is compared against the
# stored value, so a field whose value is unchanged never trips the gate
# (lets a non-admin POST the full settings blob the UI already holds).
_ADMIN_ONLY_SETTINGS_FIELDS: dict[str, str] = {
    # Dispatcharr connection (outbound base URL + credentials).
    "url": "url",
    "auth_method": "auth_method",
    "username": "username",
    # Outbound media-server base URLs (the SSRF sinks — runtime pollers GET
    # <base>/Sessions with the stored key every few seconds).
    "emby_base_url": "emby_base_url",
    "plex_base_url": "plex_base_url",
    "jellyfin_base_url": "jellyfin_base_url",
    # Canonical public origin for links ECM emails out (bead ...-qsqfv). Whoever
    # controls this controls where a password-reset link points, which is the
    # whole account-takeover surface the setting exists to close, so it is an
    # admin action and never a per-user preference.
    "public_base_url": "public_base_url",
    # Outbound notification settings (Discord / Telegram live in Alert
    # Methods since GH #1026).
    "smtp_host": "smtp_host",
    "smtp_port": "smtp_port",
    "smtp_user": "smtp_user",
    "smtp_from_email": "smtp_from_email",
    "smtp_from_name": "smtp_from_name",
    "smtp_use_tls": "smtp_use_tls",
    "smtp_use_ssl": "smtp_use_ssl",
    # Integration enable toggles (flipping these arms/disarms outbound pollers).
    "emby_enabled": "emby_enabled",
    "plex_enabled": "plex_enabled",
    "jellyfin_enabled": "jellyfin_enabled",
    # GH #473 auto-creation OOM safety-valve caps (skg35). Install-wide safety
    # knobs, NOT per-user prefs: lowering/disabling the channel cap re-opens the
    # runaway-creation OOM blast radius (186 -> 2400+ channels, container
    # crash), so changing them is an admin action. A non-admin / MCP key
    # supplying a different value is rejected 403.
    "max_auto_created_channels_per_run": "max_auto_created_channels_per_run",
    "max_auto_creation_log_entries": "max_auto_creation_log_entries",
    # bd-dgs64 (GH #591): enabling this removes the frontend guard that
    # prevents auto-syncing the same (global) Dispatcharr channel_group ID
    # from more than one M3U provider — an install-wide duplicate-channel
    # risk, so it's an admin action, not a per-user preference.
    "allow_multi_provider_auto_sync": "allow_multi_provider_auto_sync",
    "backend_log_file_max_bytes": "backend_log_file_max_bytes",
    "backend_log_file_backup_count": "backend_log_file_backup_count",
    # oo2mx: the operator timezone decides which calendar day Channel Pipeline
    # and Event Sync rule active windows use, so when admin-configured rules
    # run (and the bandwidth-stats day and scheduled probe times). An
    # install-wide schedule input, not a personal display preference.
    "user_timezone": "user_timezone",
    # bead zbnw7: Database Cleanup age windows. Lowering one deletes history
    # install-wide at the next cleanup, so it is an admin action.
    "m3u_snapshot_days": "m3u_snapshot_days",
    "m3u_change_log_days": "m3u_change_log_days",
    "unique_client_connection_days": "unique_client_connection_days",
}
# Credential fields use preserve-on-omit (None/empty => keep stored value), so
# a plain attribute compare can't see a "change". They are admin-only by
# nature: any NON-EMPTY value supplied by a non-admin is a change attempt ->
# 403. Checked separately from the dict above against the raw request value.
# (Identifiers here are deliberately neutral — only the field *names* are ever
# logged, never their values — so the clear-text-logging analyzer has no
# credential-named token flowing into the log sink.)
_ADMIN_ONLY_PROTECTED_FIELDS: tuple[str, ...] = (
    "password",
    "dispatcharr_api_key",
    "api_key",
    "emby_api_key",
    "plex_token",
    "jellyfin_api_key",
    "smtp_password",
)
# Bead phnto: the fields a NON-admin may change, listed explicitly. The gate
# is an allow-list: a field on none of the lists here (one added to
# ``SettingsRequest`` and never classified) is refused to a non-admin,
# compared against the same-named stored attribute, rather than silently
# writable. ``test_phnto_settings_allow_list.py`` fails until every
# ``SettingsRequest`` field is on exactly one list.
#
# Bead 69z37: the list is empty. ECM stores ONE settings blob for the whole
# install, so every field here, theme and date format included, is the value
# every user sees; none affects only the user who saves it. A field belongs on
# this list only if it is stored per user, which none is today.
_NON_ADMIN_SETTINGS_FIELDS: frozenset[str] = frozenset()
# Bead 69z37: the install-wide fields a non-admin could change until 69z37.
# They are admin-only like ``_ADMIN_ONLY_SETTINGS_FIELDS`` (the gate refuses
# a non-admin change to any field off the allow-list) but are kept apart from
# it because that dict also decides which changes get a before/after journal
# entry, and these never did.
_ADMIN_ONLY_OPERATIONAL_FIELDS: frozenset[str] = frozenset({
    # Display options (stored install-wide, not per user).
    "theme",
    "date_format",
    "timezone_preference",
    "vlc_open_behavior",
    "stream_preview_mode",
    "dedup_m3u_toast_suppressed",
    "frontend_log_level",
    "hide_auto_sync_groups",
    "hide_ungrouped_streams",
    "hide_m3u_urls",
    "hide_epg_urls",
    "show_stream_urls",
    # Channel naming and numbering.
    "auto_rename_channel_number",
    "channel_number_separator",
    "country_separator",
    "include_channel_number_in_name",
    "include_country_in_name",
    "remove_country_prefix",
    "custom_network_prefixes",
    "custom_network_suffixes",
    "normalize_on_channel_create",
    "normalization_settings",
    "default_channel_profile_ids",
    "profile_distribution_strategy",
    "gracenote_conflict_mode",
    "epg_auto_match_threshold",
    "dedup_threshold",
    # Auto-creation exclusions and M3U account ordering.
    "auto_creation_exclude_auto_sync_groups",
    "auto_creation_excluded_groups",
    "auto_creation_excluded_terms",
    "linked_m3u_accounts",
    "m3u_account_priorities",
    "stream_fetch_page_limit",
    # Stream probing and sorting.
    "auto_reorder_after_probe",
    "bitrate_sample_duration",
    "black_screen_detection_enabled",
    "black_screen_sample_duration",
    "deprioritize_black_screen",
    "deprioritize_failed_streams",
    "deprioritize_low_bitrate",
    "deprioritize_low_fps",
    "deprioritize_stalled",
    "deprioritize_unstable",
    "failed_stream_sort_order",
    "low_bitrate_threshold",
    "low_fps_threshold",
    "max_concurrent_probes",
    "parallel_probing_enabled",
    "probe_capacity_wait_timeout",
    "probe_retry_count",
    "probe_retry_delay",
    "refresh_m3us_before_probe",
    "skip_recently_probed_hours",
    "stream_probe_schedule_time",
    "stream_probe_timeout",
    "stream_sort_enabled",
    "stream_sort_point_rules",
    "stream_sort_priority",
    "stream_sort_strategy",
    "stream_sort_tie_order",
    "strike_threshold",
    "use_resdet_for_resolution",
    "playback_reconnect_threshold",
    "playback_start_failure_threshold",
    # Logging, polling, outbound identity and telemetry.
    "backend_log_level",
    "stats_poll_interval",
    "stream_user_agent",
    "push_stream_stats_to_dispatcharr",
    "telemetry_client_errors_enabled",
    "trusted_media_networks",
})
# GH #1026 retired the shared Discord webhook and Telegram bot from this
# contract: Discord and Telegram are Alert Methods rows now, behind the
# human-admin gates in routers/alert_methods.py, so ``discord_webhook_url``,
# ``telegram_bot_token`` and ``telegram_chat_id`` are neither read nor written
# here any more (bead 9ej7f's read redaction of them went with them). They
# stay on the settings model only as restore inputs for
# ``notification_migration``, and stay in
# ``config.ADMIN_ONLY_READ_REDACTED_FIELDS`` so every backup artifact still
# redacts them.


# Bead b423d: the journal entry for an admin-only change records this in place
# of a credential's before and after values.
_JOURNAL_CHANGED_MARKER = "changed"
# Journaled by their own dedicated entry (bd-dgs64) instead.
_SEPARATELY_JOURNALED_FIELDS = frozenset({"allow_multi_provider_auto_sync"})
# The legacy mirror of dispatcharr_api_key (bd-jmi1c): the same value, so it
# is not listed twice.
_JOURNAL_MIRROR_FIELDS = {"api_key": "dispatcharr_api_key"}


def _is_masked_in_journal(field: str) -> bool:
    """Whether the journal shows ``field`` only as changed, never its value.

    The credential tables in ``credential_sentinel`` decide: a field with a
    credential label, a credential key, or a provider identity (a username).
    """
    lowered = field.lower()
    return (
        field in SETTINGS_CREDENTIAL_LABELS
        or lowered in CREDENTIAL_SECRET_KEYS
        or lowered in PROVIDER_IDENTITY_KEYS
    )


def _admin_settings_journal_values(
    current: DispatcharrSettings, new: DispatcharrSettings
) -> Optional[tuple[dict, dict]]:
    """``(before, after)`` journal values for the admin-only settings that changed.

    Covers ``_ADMIN_ONLY_SETTINGS_FIELDS`` and ``_ADMIN_ONLY_PROTECTED_FIELDS``
    except those journaled on their own. A masked field
    (:func:`_is_masked_in_journal`) appears as ``"changed"`` on both sides, so
    no credential value ever reaches the journal. ``None`` when nothing
    changed.
    """
    attrs = dict(_ADMIN_ONLY_SETTINGS_FIELDS)
    attrs.update({name: name for name in _ADMIN_ONLY_PROTECTED_FIELDS})
    before: dict = {}
    after: dict = {}
    for field, attr in sorted(attrs.items()):
        if field in _SEPARATELY_JOURNALED_FIELDS:
            continue
        mirror = _JOURNAL_MIRROR_FIELDS.get(field)
        if mirror is not None and mirror in attrs:
            continue
        old_value = getattr(current, attr, None)
        new_value = getattr(new, attr, None)
        if old_value == new_value:
            continue
        if _is_masked_in_journal(field):
            before[field] = after[field] = _JOURNAL_CHANGED_MARKER
        else:
            before[field] = old_value
            after[field] = new_value
    if not after:
        return None
    return before, after


async def _resolve_settings_admin(
    request: Request,
    session: Session = Depends(get_session),
) -> bool:
    """Resolve whether the caller may write admin-only settings fields.

    Mirrors ``auth.dependencies.resolve_is_admin_if_enabled`` (no rejection —
    returns a bool the handler acts on) with ONE deliberate divergence: the
    static MCP service principal is treated as NON-admin here. The MCP key is
    an automation credential for channel/stream operations, not an operator
    identity; it has no business rewriting outbound base URLs or secrets, and
    the kgz3k threat model requires MCP-key-only callers be denied the
    admin-field path even though the principal carries ``is_admin=True`` for
    its other (channel-management) routes.

    Returns ``True`` when the caller may write admin-only fields (auth disabled
    / setup incomplete, or an authenticated human admin), ``False`` for an
    authenticated non-admin OR the MCP service principal. A missing/invalid
    token in auth-enabled mode still raises 401 via ``get_current_user``.
    """
    auth_settings = get_auth_settings()
    # Auth disabled (setup mode) — single-operator install, treat as admin so
    # behaviour is unchanged from before the gate existed.
    if not auth_settings.require_auth or not auth_settings.setup_complete:
        return True

    user = await get_current_user(request, session)
    # MCP service principal: explicitly NON-admin for settings writes (kgz3k).
    if is_mcp_service_principal(user):
        return False
    return bool(user.is_admin)


def _assert_admin_for_changed_fields(
    request: "SettingsRequest",
    current: DispatcharrSettings,
    is_admin: bool,
) -> None:
    """Reject (403) a non-admin attempting to CHANGE any field not on the allow-list.

    No-op when ``is_admin`` is True. For a non-admin, every request field that
    is not in :data:`_NON_ADMIN_SETTINGS_FIELDS` (bead phnto: an allow-list,
    so an unclassified field is refused too) is compared against the stored
    value, and any real change is refused with 403. Secret fields are
    change-attempts whenever a non-empty value is supplied (preserve-on-omit
    makes an empty/omitted secret a no-op). The 403 detail names each refused
    setting by its Settings UI label (:func:`_admin_only_refusal`).
    """
    if is_admin:
        return

    protected = set(_ADMIN_ONLY_PROTECTED_FIELDS)
    changed: list[str] = []
    for req_field in type(request).model_fields:
        if req_field in _NON_ADMIN_SETTINGS_FIELDS or req_field in protected:
            continue
        if req_field == "normalization_settings":
            # Stored as two attributes under other names, so it is compared
            # the way the write path applies it.
            if _normalization_settings_change(request.normalization_settings, current):
                changed.append(req_field)
            continue
        attr = _ADMIN_ONLY_SETTINGS_FIELDS.get(req_field, req_field)
        new_value = getattr(request, req_field)
        old_value = getattr(current, attr, None)
        if new_value == old_value:
            continue
        # A preserve-on-omit field (public_base_url) absent from the body is
        # None, which is not a value and therefore not a change attempt. The
        # write path resolves it back to the stored value.
        if new_value is None:
            continue
        changed.append(req_field)
    for protected_field in _ADMIN_ONLY_PROTECTED_FIELDS:
        # A non-empty value in the body is always an attempted write; an
        # empty/None value is preserve-on-omit and never a change.
        if getattr(request, protected_field):
            changed.append(protected_field)

    if changed:
        # ``changed`` holds field NAMES only — never any field VALUE — so this
        # log line discloses which admin-only setting a non-admin tried to
        # touch, not its (possibly credential) value.
        logger.warning(
            "[SETTINGS] Non-admin caller attempted to change admin-only "
            "field(s): %s — rejected 403", ", ".join(sorted(set(changed)))
        )
        raise HTTPException(status_code=403, detail=_admin_only_refusal(changed))


def _comparable_normalization_tags(tags) -> list[dict]:
    """Custom normalization tags as ``{"value", "mode"}`` dicts, as they are saved."""
    comparable = []
    for tag in tags or []:
        if isinstance(tag, Mapping):
            comparable.append({"value": tag.get("value"), "mode": tag.get("mode", "both")})
        else:
            comparable.append({"value": tag.value, "mode": tag.mode})
    return comparable


def _normalization_settings_change(
    value: Optional["NormalizationSettings"], current: DispatcharrSettings
) -> bool:
    """Whether a request's ``normalization_settings`` would change what is stored.

    The request object maps onto two stored attributes, ``disabled_builtin_tags``
    and ``custom_normalization_tags``. As on the write path (bead xb9i7), an
    omitted object, or an omitted half within it, keeps the stored value and
    so is no change.
    """
    if value is None:
        return False
    sent = value.model_fields_set
    if "disabledBuiltinTags" in sent and list(value.disabledBuiltinTags) != list(
        getattr(current, "disabled_builtin_tags", None) or []
    ):
        return True
    return "customTags" in sent and _comparable_normalization_tags(
        value.customTags
    ) != _comparable_normalization_tags(getattr(current, "custom_normalization_tags", None))


def _admin_only_refusal(changed: list[str]) -> str:
    """The operator-facing 403 text naming each refused setting by its UI label.

    Labels come from :mod:`settings_field_labels`, in request-field order, each
    named once (``api_key`` and ``dispatcharr_api_key`` share one label). Only
    labels are named, never a value.
    """
    labels = list(dict.fromkeys(settings_field_label(field) for field in changed))
    noun = "this setting" if len(labels) == 1 else "these settings"
    return (
        f"Only an administrator can change {noun}: {', '.join(labels)}. "
        "Nothing was saved. Ask an ECM administrator to make the change."
    )


def _validate_outbound_base_url_on_save(field_label: str, raw_url: str) -> str:
    """Validate + normalize an outbound base URL at SAVE time (kgz3k SEC-1/2).

    Until now ``_sanitize_base_url`` ran ONLY in the test-connection endpoints,
    so a malicious base URL (``http://169.254.169.254/`` etc.) was stored
    verbatim and the runtime media-server pollers happily GET'd it with the
    stored key every few seconds — SSRF + key exfiltration. This closes that
    by validating EVERY non-empty outbound base URL on save.

    Validation reuses the existing chokepoint — :func:`_sanitize_base_url` —
    which applies the scheme allowlist, netloc-only reconstruction (strips any
    path/query/fragment an attacker embedded) and the mode-aware host policy
    from ``security.ssrf.validate_outbound_url`` under the persisted
    ``ssrf_outbound_mode``.

    GH #754 / bead ``0yh70``: this used to be two stages, and stage 1 carried
    its OWN hardcoded loopback denylist that pre-empted the mode-aware stage 2
    — so ``lan_friendly`` (the shipped default, ADR-012 D4) could never be
    honoured for loopback and ``http://localhost:9191`` was un-saveable even
    though the app ran fine on it. Policy now lives in exactly one place, and
    the save path accepts precisely what the test-connection endpoints accept.

    Empty input is the caller's responsibility to skip (empty = operator
    disabling an integration; must remain allowed). Returns the sanitized URL
    (scheme + netloc only) for storage.
    """
    sanitized, err = _sanitize_base_url(raw_url)
    if err is not None or sanitized is None:
        logger.info(
            "[SETTINGS] Rejected %s on save (scheme/host): %s", field_label, err
        )
        raise HTTPException(
            status_code=400, detail=f"Invalid {field_label}: {err}"
        )
    return sanitized


def _smtp_host_save_error(host: str, mode: Any = None, subject: str = "the address") -> Optional[str]:
    """Why the save or a restore refuses ``host`` as the SMTP host, or None (bead nnqqz).

    The outbound address policy, as for the base URLs above
    (:func:`security.smtp_outbound.smtp_host_refusal`): the always-on denylist
    in every mode, the LAN band only under ``lan_friendly``, and a name that
    does not resolve passes (every connection checks again and fails closed).
    The port does not change the policy, so it is not part of this check.

    Args:
        host: the SMTP host the save or the restore would store.
        mode: the :class:`security.ssrf.SSRFMode` to apply; ``None`` means the
            live one. A restore passes the mode it leaves in place.
        subject: how the text names the host.

    Returns:
        Fixed operator text (:func:`security.ssrf.refusal_operator_text`),
        never the host or an address, or ``None`` when the host may be stored.
    """
    from security.smtp_outbound import smtp_host_refusal
    from security.ssrf import refusal_operator_text

    refusal = smtp_host_refusal(host, 25, mode)
    if refusal is None:
        return None
    return refusal_operator_text(subject, refusal)


def _validate_user_timezone_on_save(name: str) -> None:
    """Reject (400) a ``user_timezone`` the backend and browser would not agree on.

    Bead oo2mx: rule active windows are read with ``ZoneInfo``, which is
    case-sensitive, while the browser's ``Intl`` also accepts e.g.
    ``america/chicago``. Bead hmdmc: ``ZoneInfo`` also loads names browsers
    reject (``posix/...``, ``right/...``, ``localtime``, ``Factory``). The rule
    is :func:`operator_time.is_accepted_timezone_name`, shared with every
    settings restore. Empty means UTC and is allowed. The caller validates only
    a CHANGED value, so an already-stored invalid name (read as UTC at runtime)
    cannot block an unrelated save.
    """
    if not name:
        return
    if not is_accepted_timezone_name(name):
        logger.info("[SETTINGS] Rejected unknown user_timezone on save")
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown timezone {name!r}. Use an IANA timezone name such as "
                "America/Chicago or Europe/London (names are case-sensitive), "
                "or leave it empty for UTC."
            ),
        )


def _validate_public_base_url_on_save(raw_url: str) -> str:
    """Validate + normalize ``public_base_url`` at SAVE time (bead ...-qsqfv).

    Deliberately NOT ``_validate_outbound_base_url_on_save``: that one applies
    the SSRF host policy, which is about hosts ECM's own pollers dial. This
    value is never dialed by ECM. It is ECM's own public origin, pasted into
    email ECM sends to its users, so the policy that matters is "is this a bare
    http(s) origin" and a public DNS name is exactly what a correct value looks
    like. Shape is decided in ``config.normalize_public_base_url`` so the save
    path and the read path cannot drift.

    Empty input means the operator is clearing the setting and is allowed;
    it returns "". Returns the normalized origin for storage.
    """
    normalized, err = normalize_public_base_url(raw_url)
    if err is not None:
        logger.info("[SETTINGS] Rejected public_base_url on save: %s", err)
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid public base URL: {err}. Expected an origin such as "
                "https://ecm.example.com or http://192.168.1.10:6100."
            ),
        )
    return normalized


class NormalizationTag(BaseModel):
    """A normalization tag with its matching mode."""
    value: str
    mode: str = "both"  # "prefix", "suffix", or "both"


class NormalizationSettings(BaseModel):
    """User-configurable normalization settings."""
    # Built-in tags that user has disabled (format: "group:value", e.g., "country:US")
    disabledBuiltinTags: list[str] = []
    # User-added custom tags
    customTags: list[NormalizationTag] = []


class SettingsRequest(BaseModel):
    # Bead xb9i7: every field may be omitted, ``url`` included; an omitted
    # field keeps its stored value (see ``_with_omitted_form_fields_from_storage``).
    url: str = ""
    auth_method: str = "password"  # "password" or "api_key"
    username: str = ""
    password: Optional[str] = None  # Optional - only required if changing auth settings
    # bd-jmi1c (GH #273): canonical Dispatcharr REST token field. The legacy
    # ``api_key`` field below is accepted as a back-compat alias for one
    # release. New clients should send ``dispatcharr_api_key``.
    dispatcharr_api_key: Optional[str] = None  # Optional - only required if (re)setting Dispatcharr API key
    api_key: Optional[str] = None  # DEPRECATED — legacy alias for dispatcharr_api_key. Remove in v0.19.0 (bd-jmi1c, bd-ewm4h).
    auto_rename_channel_number: bool = False
    include_channel_number_in_name: bool = False
    channel_number_separator: str = "-"
    remove_country_prefix: bool = False
    include_country_in_name: bool = False
    country_separator: str = "|"
    timezone_preference: str = "both"
    show_stream_urls: bool = True
    hide_auto_sync_groups: bool = False
    hide_ungrouped_streams: bool = True
    hide_epg_urls: bool = False
    hide_m3u_urls: bool = False
    gracenote_conflict_mode: str = "ask"
    theme: str = "dark"
    date_format: str = "auto"
    default_channel_profile_ids: list[int] = []
    linked_m3u_accounts: list[list[int]] = []
    # bd-dgs64 (GH #591): opt out of the M3UGroupsModal single-owner auto-sync
    # guard. Admin-only (see _ADMIN_ONLY_SETTINGS_FIELDS). Default False.
    allow_multi_provider_auto_sync: bool = False
    epg_auto_match_threshold: int = 80
    # bd-ugzn4 (BD-K): dedup epic operator settings. Defaults match
    # config.DispatcharrSettings so an older frontend bundle that doesn't
    # send these fields persists the current value rather than getting
    # nudged back to a hardcoded default on every save. Pydantic validator
    # on the canonical field (bd-0b6xj / BD-B in backend/config.py) clamps
    # to [CONFIDENCE_FLOOR, 1.00] per ADR-008 §D2.
    dedup_threshold: float = 0.80
    dedup_m3u_toast_suppressed: bool = False
    custom_network_prefixes: list[str] = []
    custom_network_suffixes: list[str] = []
    stats_poll_interval: int = 10
    user_timezone: str = ""
    backend_log_level: str = "INFO"
    backend_log_file_max_bytes: Optional[int] = Field(
        default=None,
        ge=BACKEND_LOG_FILE_MIN_BYTES,
        le=BACKEND_LOG_FILE_MAX_BYTES,
    )
    backend_log_file_backup_count: Optional[int] = Field(
        default=None,
        ge=BACKEND_LOG_FILE_MIN_BACKUPS,
        le=BACKEND_LOG_FILE_MAX_BACKUPS,
    )
    frontend_log_level: str = "INFO"
    vlc_open_behavior: str = "m3u_fallback"
    # Stream probe settings (scheduled probing is controlled by Task Engine)
    stream_probe_timeout: int = 30
    # Optional so an older cached frontend preserves an enabled stored value.
    use_resdet_for_resolution: Optional[bool] = None
    stream_probe_schedule_time: str = "03:00"  # HH:MM format, 24h
    bitrate_sample_duration: int = 10  # Duration in seconds to sample stream for bitrate (10, 20, or 30)
    parallel_probing_enabled: bool = True  # Probe multiple streams from different M3Us simultaneously
    max_concurrent_probes: int = 8  # Max simultaneous probes when parallel probing is enabled (1-16)
    probe_capacity_wait_timeout: int = Field(default=300, ge=0, le=3600)
    profile_distribution_strategy: str = "fill_first"  # How to distribute probes across M3U profiles: fill_first, round_robin, least_loaded
    skip_recently_probed_hours: int = 0  # Skip streams successfully probed within last N hours (0 = always probe)
    refresh_m3us_before_probe: bool = True  # Refresh all M3U accounts before starting probe
    auto_reorder_after_probe: bool = False  # Automatically reorder streams in channels after probe completes
    push_stream_stats_to_dispatcharr: bool = False  # Reflect probe stats back to Dispatcharr after each probe
    probe_retry_count: int = 1  # Retries on transient ffprobe failure (0 = no retry, max 5)
    probe_retry_delay: int = 2  # Seconds between retries (1-30)
    stream_fetch_page_limit: int = 200  # Max pages when fetching streams (200 pages * 500 = 100K streams)
    stream_sort_priority: list[str] = ["resolution", "bitrate", "framerate", "video_codec", "m3u_priority", "audio_channels", "custom_streams", "catchup"]  # Priority order for Smart Sort
    stream_sort_strategy: Optional[StreamSortStrategy] = None
    stream_sort_point_rules: Optional[list[StreamSortPointRule]] = None
    # Bead ghevq: how tied streams are ordered. Omitted = keep the stored
    # value (older clients); an unknown value or null is a 422.
    stream_sort_tie_order: StreamSortTieOrder = "current_order"
    stream_sort_enabled: dict[str, bool] = {"resolution": True, "bitrate": True, "framerate": True, "video_codec": False, "m3u_priority": False, "audio_channels": False, "custom_streams": False, "catchup": False}  # Which criteria are enabled
    m3u_account_priorities: dict[str, int] = {}  # M3U account priorities (account_id -> priority value)
    black_screen_detection_enabled: bool = False  # Run ffmpeg blackdetect after successful probe
    black_screen_sample_duration: int = 5  # Seconds to sample for black screen detection (3-30)
    low_fps_threshold: int = 20  # FPS below this value is considered "low FPS" (5, 10, 15, or 20)
    low_bitrate_threshold: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    deprioritize_low_bitrate: bool = False
    playback_reconnect_threshold: float = Field(default=4.0, gt=0, allow_inf_nan=False)
    playback_start_failure_threshold: int = Field(default=2, ge=1)
    deprioritize_unstable: bool = False
    deprioritize_failed_streams: bool = True  # When enabled, failed/timeout/pending streams sort to bottom
    deprioritize_black_screen: bool = True  # When disabled, black screen streams sort by quality stats
    deprioritize_low_fps: bool = True  # When disabled, low FPS streams sort by quality stats
    deprioritize_stalled: bool = False  # GH-1056: streams whose bitrate sample stalled
    failed_stream_sort_order: list[str] = ["failed", "black_screen", "low_fps", "low_bitrate", "unstable", "stalled"]  # Order of deprioritized categories (first = sorted higher)
    strike_threshold: int = 3  # Consecutive failures before flagging stream (0 = disabled)
    normalization_settings: Optional[NormalizationSettings] = None  # User-configurable normalization tags
    normalize_on_channel_create: bool = False  # Default state for normalization toggle when creating channels
    # Canonical public origin (scheme://host[:port]) for links ECM emails out
    # (bead ...-qsqfv). Preserve-on-omit (None means the field was absent from
    # the body, so keep the stored value), the same pattern smtp_password uses
    # below: a cached frontend bundle that predates this field must not clear a
    # security setting and silently drop the install back to header-derived
    # reset links. An explicit "" from the current UI still clears it.
    public_base_url: Optional[str] = None
    # Shared SMTP settings
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: Optional[str] = None  # Optional - only required if changing SMTP auth
    smtp_from_email: str = ""
    smtp_from_name: str = "ECM Alerts"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    # Stream preview mode: "passthrough", "transcode", or "video_only"
    stream_preview_mode: str = "passthrough"
    stream_user_agent: StreamUserAgent = "dispatcharr"
    # Auto-creation pipeline exclusion settings
    auto_creation_excluded_terms: list[str] = []
    auto_creation_excluded_groups: list[str] = []
    auto_creation_exclude_auto_sync_groups: bool = False
    # GH #473 auto-creation OOM safety-valve caps (skg35). Admin-only — these
    # are install-wide safety/config knobs, not per-user prefs, so they live in
    # _ADMIN_ONLY_SETTINGS_FIELDS below. Defaults match config.DispatcharrSettings
    # so an older frontend bundle that omits them persists the stored value
    # rather than resetting it. <= 0 disables the cap (config validator
    # normalizes a negative to 0).
    max_auto_created_channels_per_run: int = 500
    max_auto_creation_log_entries: int = 500
    # Frontend error telemetry toggle (ADR-006 §10, bd-i6a1m).
    # Default ON; honored by both the backend /api/client-errors endpoint
    # and the frontend clientErrorReporter.
    telemetry_client_errors_enabled: bool = True
    # Emby integration (bd-8wc6q, epic bd-2cenq). Defaults match
    # config.DispatcharrSettings so an older frontend bundle that doesn't
    # send these fields persists the current value rather than getting
    # nudged back to a hardcoded default on every save.
    emby_enabled: bool = False
    emby_base_url: str = ""
    # ``emby_api_key`` is Optional so a partial POST that omits it preserves
    # the stored value (same preserve-on-omit contract as ``smtp_password``
    # and ``mcp_api_key`` — bd-vj8n9).
    emby_api_key: Optional[str] = None
    # Plex integration (bd-r5f0c.4, epic bd-r5f0c). Mirror the Emby
    # contract: an older frontend bundle that omits these fields must
    # NOT clobber stored values to defaults, so the saver applies the
    # preserve-on-omit pattern for ``plex_token`` and the existing
    # values for the toggle + base URL when the request key is absent.
    plex_enabled: bool = False
    plex_base_url: str = ""
    # ``plex_token`` is Optional so a partial POST that omits it preserves
    # the stored value (same posture as ``emby_api_key``).
    plex_token: Optional[str] = None
    # Jellyfin integration (bd-r5f0c.4, epic bd-r5f0c). Same posture
    # as Emby + Plex.
    jellyfin_enabled: bool = False
    jellyfin_base_url: str = ""
    jellyfin_api_key: Optional[str] = None
    # bd-mlcla: trusted media/proxy networks (CIDRs or bare IPs) used ONLY
    # to RANK media-server attribution candidates, never to gate. Optional
    # so an older frontend bundle that omits it preserves the stored value.
    trusted_media_networks: Optional[list[str]] = None
    # bead zbnw7: Database Cleanup age windows, edited from the Database
    # Cleanup task's Retention Settings. Optional so a save that omits them
    # (every other settings form) keeps the stored value; a supplied value
    # outside 1..3650 days is a 422. StrictInt so 2.5 or "ten" is refused
    # rather than coerced.
    m3u_snapshot_days: Optional[StrictInt] = Field(
        default=None, ge=CLEANUP_RETENTION_MIN_DAYS, le=CLEANUP_RETENTION_MAX_DAYS,
    )
    m3u_change_log_days: Optional[StrictInt] = Field(
        default=None, ge=CLEANUP_RETENTION_MIN_DAYS, le=CLEANUP_RETENTION_MAX_DAYS,
    )
    unique_client_connection_days: Optional[StrictInt] = Field(
        default=None, ge=CLEANUP_RETENTION_MIN_DAYS, le=CLEANUP_RETENTION_MAX_DAYS,
    )

    @field_validator("stream_sort_strategy", "stream_sort_point_rules", mode="before")
    @classmethod
    def reject_null_smart_sort_settings(cls, value, info):
        if value is None:
            raise ValueError(
                f"{info.field_name} cannot be null; omit it to preserve the stored value"
            )
        return value


# Bead xb9i7: POST /api/settings applies only the fields a request sends. The
# UI always sends its whole form, but the MCP server and other API clients may
# send only what they mean to change, and every form field they left out used
# to be saved as the request model's default: an api_key install read as a
# switch to password auth, a non-admin saving a preference was refused for
# "changing" admin-only fields back to their defaults, and an omitted log level
# reset the live logger.
#
# The handler fills each omitted field from the stored settings BEFORE the
# admin gate, the auth checks and every change-triggered side effect, so all of
# them see an omitted field as unchanged. Fields whose request default is
# ``None`` are left alone: they already read ``None`` as "keep the stored
# value" (the secrets, where "" also means unchanged, ``public_base_url``, the
# retention windows, ``normalization_settings`` ...), and filling a secret
# would read to the admin gate as a non-admin supplying it.
_FORM_FIELDS_FILLED_WHEN_OMITTED = frozenset(
    name for name, field in SettingsRequest.model_fields.items()
    if field.default is not None
)


def _with_omitted_form_fields_from_storage(
    request: SettingsRequest, current: DispatcharrSettings,
) -> SettingsRequest:
    """``request`` with each omitted ``_FORM_FIELDS_FILLED_WHEN_OMITTED`` field
    set to its stored value. Copies, so the cached settings are never aliased.

    Trap: ``model_copy(update=...)`` adds every filled name to the copy's
    ``model_fields_set``, so on the returned request that set no longer says
    what the client sent. Nothing after the fill needs that today; anything
    that ever does must read ``model_fields_set`` on the original request,
    before this call.
    """
    omitted = {
        name: copy.deepcopy(getattr(current, name))
        for name in _FORM_FIELDS_FILLED_WHEN_OMITTED
        if name not in request.model_fields_set
    }
    return request.model_copy(update=omitted)


class SettingsResponse(BaseModel):
    profile_recovery_destination: str | None = None
    url: str
    auth_method: str
    username: str
    # Non-empty signal that a Dispatcharr REST API key is stored, without
    # returning the secret. bd-jmi1c (GH #273): both field names are
    # surfaced — ``dispatcharr_api_key_configured`` is canonical; the legacy
    # ``api_key_configured`` is kept for one release so older frontend
    # bundles (cached browser tabs) keep showing the indicator correctly.
    dispatcharr_api_key_configured: bool
    api_key_configured: bool  # DEPRECATED — alias for dispatcharr_api_key_configured. Remove in v0.19.0 (bd-jmi1c, bd-ewm4h).
    configured: bool
    auto_rename_channel_number: bool
    include_channel_number_in_name: bool
    channel_number_separator: str
    remove_country_prefix: bool
    include_country_in_name: bool
    country_separator: str
    timezone_preference: str
    show_stream_urls: bool
    hide_auto_sync_groups: bool
    hide_ungrouped_streams: bool
    hide_epg_urls: bool
    hide_m3u_urls: bool
    gracenote_conflict_mode: str
    theme: str
    date_format: str
    default_channel_profile_ids: list[int]
    linked_m3u_accounts: list[list[int]]
    # bd-dgs64 (GH #591): see DispatcharrSettings.allow_multi_provider_auto_sync.
    allow_multi_provider_auto_sync: bool
    epg_auto_match_threshold: int
    dedup_threshold: float
    dedup_m3u_toast_suppressed: bool
    custom_network_prefixes: list[str]
    custom_network_suffixes: list[str]
    stats_poll_interval: int
    user_timezone: str
    backend_log_level: str
    backend_log_file_max_bytes: int
    backend_log_file_backup_count: int
    frontend_log_level: str
    vlc_open_behavior: str
    # Stream probe settings (scheduled probing is controlled by Task Engine)
    stream_probe_timeout: int
    use_resdet_for_resolution: bool
    stream_probe_schedule_time: str  # HH:MM format, 24h
    bitrate_sample_duration: int
    parallel_probing_enabled: bool  # Probe multiple streams from different M3Us simultaneously
    max_concurrent_probes: int  # Max simultaneous probes when parallel probing is enabled (1-16)
    probe_capacity_wait_timeout: int
    profile_distribution_strategy: str  # How to distribute probes across M3U profiles: fill_first, round_robin, least_loaded
    skip_recently_probed_hours: int  # Skip streams successfully probed within last N hours (0 = always probe)
    refresh_m3us_before_probe: bool  # Refresh all M3U accounts before starting probe
    auto_reorder_after_probe: bool  # Automatically reorder streams in channels after probe completes
    push_stream_stats_to_dispatcharr: bool  # Reflect probe stats back to Dispatcharr after each probe
    probe_retry_count: int  # Retries on transient ffprobe failure (0 = no retry, max 5)
    probe_retry_delay: int  # Seconds between retries (1-30)
    stream_fetch_page_limit: int  # Max pages when fetching streams (200 pages * 500 = 100K streams)
    stream_sort_priority: list[str]  # Priority order for Smart Sort
    stream_sort_strategy: StreamSortStrategy
    stream_sort_point_rules: list[StreamSortPointRule]
    stream_sort_tie_order: StreamSortTieOrder = "current_order"  # Bead ghevq: how tied streams are ordered
    stream_sort_enabled: dict[str, bool]  # Which criteria are enabled
    m3u_account_priorities: dict[str, int]  # M3U account priorities (account_id -> priority value)
    black_screen_detection_enabled: bool  # Run ffmpeg blackdetect after successful probe
    black_screen_sample_duration: int  # Seconds to sample for black screen detection (3-30)
    low_fps_threshold: int  # FPS below this value is considered "low FPS"
    low_bitrate_threshold: float = 1.0
    deprioritize_low_bitrate: bool = False
    playback_reconnect_threshold: float = 4.0
    playback_start_failure_threshold: int = 2
    deprioritize_unstable: bool = False
    deprioritize_failed_streams: bool  # When enabled, failed/timeout/pending streams sort to bottom
    deprioritize_black_screen: bool = True  # When disabled, black screen streams sort by quality stats
    deprioritize_low_fps: bool = True  # When disabled, low FPS streams sort by quality stats
    deprioritize_stalled: bool = False  # GH-1056: streams whose bitrate sample stalled
    failed_stream_sort_order: list[str]  # Order of deprioritized categories (first = sorted higher)
    strike_threshold: int  # Consecutive failures before flagging stream (0 = disabled)
    normalization_settings: NormalizationSettings  # User-configurable normalization tags
    normalize_on_channel_create: bool  # Default state for normalization toggle when creating channels
    # Canonical public origin for links ECM emails out ("" = unset, which means
    # those links fall back to caller-supplied headers). Not a credential, so
    # it is returned to every caller that may read settings; writing it is
    # admin-only (bead ...-qsqfv).
    public_base_url: str
    # Shared SMTP settings
    smtp_configured: bool  # Whether shared SMTP is configured
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_from_email: str
    smtp_from_name: str
    smtp_use_tls: bool
    smtp_use_ssl: bool
    # Whether an SMTP password is stored; never the password. The UI reads it
    # to ask for the password again when the SMTP host changes (bead ivxuv).
    smtp_password_configured: bool
    # Whether an enabled Discord / Telegram alert method exists (GH #1026)
    discord_configured: bool
    telegram_configured: bool
    # Whether an enabled generic webhook alert method exists (0m06f.7.2)
    webhook_configured: bool = False
    # Stream preview mode
    stream_preview_mode: str
    stream_user_agent: StreamUserAgent = "dispatcharr"
    # Auto-creation pipeline exclusion settings
    auto_creation_excluded_terms: list[str]
    auto_creation_excluded_groups: list[str]
    auto_creation_exclude_auto_sync_groups: bool
    # GH #473 auto-creation OOM safety-valve caps (skg35). Editable via the
    # Settings > Auto Creation UI (admin-gated on write). <= 0 disables.
    max_auto_created_channels_per_run: int
    max_auto_creation_log_entries: int
    # MCP integration
    mcp_api_key_configured: bool  # Whether an MCP API key has been generated
    # bd-p8fx9 (W4): MCP destructive-bulk batch-size caps. Read by the MCP
    # guardrails; surfaced read-only here so an operator/agent can inspect them.
    mcp_bulk_delete_soft_cap: int
    mcp_bulk_delete_hard_cap: int
    mcp_clear_auto_created_group_soft_cap: int
    mcp_bulk_merge_soft_cap: int
    mcp_bulk_merge_hard_cap: int
    # Frontend error telemetry toggle (ADR-006 §10, bd-i6a1m)
    telemetry_client_errors_enabled: bool
    # Emby integration (bd-8wc6q, epic bd-2cenq). The API key itself is NOT
    # returned — only a boolean indicator that one is stored, mirroring
    # ``dispatcharr_api_key_configured`` and ``mcp_api_key_configured``.
    emby_enabled: bool
    emby_base_url: str
    emby_api_key_configured: bool
    # Plex integration (bd-r5f0c.4, epic bd-r5f0c). The token itself is
    # NOT returned — only a boolean indicator that one is stored, mirroring
    # ``emby_api_key_configured``.
    plex_enabled: bool
    plex_base_url: str
    plex_token_configured: bool
    # Jellyfin integration (bd-r5f0c.4, epic bd-r5f0c). Same posture as
    # Emby + Plex.
    jellyfin_enabled: bool
    jellyfin_base_url: str
    jellyfin_api_key_configured: bool
    # bd-mlcla: trusted media/proxy networks (ranking hint only).
    trusted_media_networks: list[str]
    # nngkg / bead 0i2vt.5: DBAS outbound-policy mode ("lan_friendly" |
    # "public_only"). The single wizard knob the first-run modal + Settings >
    # Security section read/write; consumed by security/ssrf.py. The always-on
    # denylist is enforced unconditionally regardless of this value.
    ssrf_outbound_mode: str
    # bead zbnw7: Database Cleanup age windows (days).
    m3u_snapshot_days: int
    m3u_change_log_days: int
    unique_client_connection_days: int


class SecuritySettingsRequest(BaseModel):
    """Dedicated payload for the DBAS outbound-policy mode (nngkg).

    A focused PATCH so the Settings > Security section (and the first-run
    wizard) can persist the operator's LAN-vs-public choice WITHOUT a full
    settings round-trip — mirroring the dedicated mcp-api-key endpoints. The
    only field is the closed-enum mode; the always-on denylist is never
    operator-togglable (threat model §B6).
    """

    ssrf_outbound_mode: str


class EmbyTestConnectionRequest(BaseModel):
    """Inline credentials for the Emby test-connection endpoint (bd-8wc6q).

    The operator may be testing values BEFORE saving them, so we accept the
    base URL and API key in the request body rather than reading from saved
    settings. Mirrors the Dispatcharr ``TestConnectionRequest`` shape.
    """
    base_url: str
    api_key: str


class PlexTestConnectionRequest(BaseModel):
    """Inline credentials for the Plex test-connection endpoint (bd-r5f0c.4).

    Mirrors :class:`EmbyTestConnectionRequest`. The token field is named
    ``token`` rather than ``api_key`` to match Plex ecosystem nomenclature
    operators are used to (``X-Plex-Token``).
    """
    base_url: str
    token: str


class JellyfinTestConnectionRequest(BaseModel):
    """Inline credentials for the Jellyfin test-connection endpoint (bd-r5f0c.4).

    Mirrors :class:`EmbyTestConnectionRequest` exactly — Jellyfin uses a
    server-issued API key (Dashboard > API Keys), same posture as Emby.
    """
    base_url: str
    api_key: str


class TestConnectionRequest(BaseModel):
    url: str
    auth_method: str = "password"  # "password" or "api_key"
    username: str = ""
    password: str = ""
    # bd-jmi1c (GH #273): canonical field; legacy ``api_key`` accepted below
    # for one release of back-compat. The handler reads
    # ``dispatcharr_api_key or api_key`` so either populates the X-API-Key
    # header on the connection probe.
    dispatcharr_api_key: str = ""
    api_key: str = ""  # DEPRECATED — legacy alias for dispatcharr_api_key. Remove in v0.19.0 (bd-jmi1c, bd-ewm4h).


class SMTPTestRequest(BaseModel):
    """Request model for testing SMTP settings."""
    smtp_host: str
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_email: str
    smtp_from_name: str = "ECM Alerts"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    to_email: str  # Test recipient email


class DiscordTestRequest(BaseModel):
    webhook_url: str


class TelegramTestRequest(BaseModel):
    bot_token: str
    chat_id: str


def _has_enabled_alert_method(method_type: str) -> bool:
    """Check if any enabled alert method of ``method_type`` exists."""
    try:
        from models import AlertMethod
        session = get_session()
        try:
            return session.query(AlertMethod).filter(
                AlertMethod.method_type == method_type,
                AlertMethod.enabled == True,
            ).first() is not None
        finally:
            session.close()
    except Exception:
        return False


def _has_discord_alert_method() -> bool:
    """Check if any enabled Discord alert method exists."""
    return _has_enabled_alert_method("discord")


def _has_telegram_alert_method() -> bool:
    """Check if any enabled Telegram alert method exists."""
    return _has_enabled_alert_method("telegram")


@router.get("")
async def get_current_settings(
    is_settings_admin: bool = Depends(_resolve_settings_admin),
):
    """Get current settings (secrets masked).

    Every secret (password, Dispatcharr / Emby / Jellyfin API keys, the Plex
    token, the SMTP password, the MCP key) is reduced to its ``*_configured``
    boolean for every caller. The Discord and Telegram credentials are not on
    this contract at all since GH #1026 (they are Alert Methods rows);
    ``discord_configured`` / ``telegram_configured`` / ``webhook_configured``
    report whether an enabled method of that type exists.

    ``_resolve_settings_admin`` is kept as a dependency for its authentication
    side: in auth-enabled mode it raises 401 for a missing or invalid token.
    The admin verdict itself no longer changes this response (bead 9ej7f's
    read redaction covered only the retired Discord / Telegram fields).
    """
    logger.debug("[SETTINGS] GET /api/settings")
    settings = get_settings()
    logger.debug("[SETTINGS] Settings retrieved - configured: %s, log level: %s", settings.is_configured(), settings.backend_log_level)
    return SettingsResponse(
        profile_recovery_destination=recovery_destination(settings) if settings.is_configured() else None,
        url=settings.url,
        auth_method=settings.auth_method,
        username=settings.username,
        # bd-jmi1c (GH #273): both indicators reflect the same underlying
        # state — whether ECM has a Dispatcharr REST token configured. The
        # ``or`` covers the migration window where legacy is populated but
        # ``load_settings()`` hasn't yet copied it into the canonical field
        # (won't happen in practice — load always migrates — but defensive).
        # Back-compat: drop ``api_key_configured`` mirror in v0.19.0 (bd-ewm4h).
        dispatcharr_api_key_configured=bool(settings.dispatcharr_api_key or settings.api_key),
        api_key_configured=bool(settings.dispatcharr_api_key or settings.api_key),
        configured=settings.is_configured(),
        auto_rename_channel_number=settings.auto_rename_channel_number,
        include_channel_number_in_name=settings.include_channel_number_in_name,
        channel_number_separator=settings.channel_number_separator,
        remove_country_prefix=settings.remove_country_prefix,
        include_country_in_name=settings.include_country_in_name,
        country_separator=settings.country_separator,
        timezone_preference=settings.timezone_preference,
        show_stream_urls=settings.show_stream_urls,
        hide_auto_sync_groups=settings.hide_auto_sync_groups,
        hide_ungrouped_streams=settings.hide_ungrouped_streams,
        hide_epg_urls=settings.hide_epg_urls,
        hide_m3u_urls=settings.hide_m3u_urls,
        gracenote_conflict_mode=settings.gracenote_conflict_mode,
        theme=settings.theme,
        date_format=settings.date_format,
        default_channel_profile_ids=settings.default_channel_profile_ids,
        linked_m3u_accounts=settings.linked_m3u_accounts,
        allow_multi_provider_auto_sync=settings.allow_multi_provider_auto_sync,
        epg_auto_match_threshold=settings.epg_auto_match_threshold,
        dedup_threshold=settings.dedup_threshold,
        dedup_m3u_toast_suppressed=settings.dedup_m3u_toast_suppressed,
        custom_network_prefixes=settings.custom_network_prefixes,
        custom_network_suffixes=settings.custom_network_suffixes,
        stats_poll_interval=settings.stats_poll_interval,
        user_timezone=settings.user_timezone,
        backend_log_level=settings.backend_log_level,
        backend_log_file_max_bytes=settings.backend_log_file_max_bytes,
        backend_log_file_backup_count=settings.backend_log_file_backup_count,
        frontend_log_level=settings.frontend_log_level,
        vlc_open_behavior=settings.vlc_open_behavior,
        stream_probe_timeout=settings.stream_probe_timeout,
        use_resdet_for_resolution=settings.use_resdet_for_resolution,
        stream_probe_schedule_time=settings.stream_probe_schedule_time,
        bitrate_sample_duration=settings.bitrate_sample_duration,
        parallel_probing_enabled=settings.parallel_probing_enabled,
        max_concurrent_probes=settings.max_concurrent_probes,
        probe_capacity_wait_timeout=settings.probe_capacity_wait_timeout,
        profile_distribution_strategy=settings.profile_distribution_strategy,
        skip_recently_probed_hours=settings.skip_recently_probed_hours,
        refresh_m3us_before_probe=settings.refresh_m3us_before_probe,
        auto_reorder_after_probe=settings.auto_reorder_after_probe,
        push_stream_stats_to_dispatcharr=settings.push_stream_stats_to_dispatcharr,
        probe_retry_count=settings.probe_retry_count,
        probe_retry_delay=settings.probe_retry_delay,
        stream_fetch_page_limit=settings.stream_fetch_page_limit,
        stream_sort_priority=settings.stream_sort_priority,
        stream_sort_strategy=settings.stream_sort_strategy,
        stream_sort_point_rules=settings.stream_sort_point_rules,
        stream_sort_tie_order=settings.stream_sort_tie_order,
        stream_sort_enabled=settings.stream_sort_enabled,
        m3u_account_priorities=settings.m3u_account_priorities,
        black_screen_detection_enabled=settings.black_screen_detection_enabled,
        black_screen_sample_duration=settings.black_screen_sample_duration,
        low_fps_threshold=settings.low_fps_threshold,
        low_bitrate_threshold=settings.low_bitrate_threshold,
        deprioritize_low_bitrate=settings.deprioritize_low_bitrate,
        playback_reconnect_threshold=settings.playback_reconnect_threshold,
        playback_start_failure_threshold=settings.playback_start_failure_threshold,
        deprioritize_unstable=settings.deprioritize_unstable,
        deprioritize_failed_streams=settings.deprioritize_failed_streams,
        deprioritize_black_screen=settings.deprioritize_black_screen,
        deprioritize_low_fps=settings.deprioritize_low_fps,
        deprioritize_stalled=settings.deprioritize_stalled,
        failed_stream_sort_order=settings.failed_stream_sort_order,
        strike_threshold=settings.strike_threshold,
        normalization_settings=NormalizationSettings(
            disabledBuiltinTags=settings.disabled_builtin_tags,
            customTags=[
                NormalizationTag(value=tag["value"], mode=tag.get("mode", "both"))
                for tag in settings.custom_normalization_tags
            ]
        ),
        normalize_on_channel_create=settings.normalize_on_channel_create,
        public_base_url=settings.public_base_url,
        # Shared SMTP settings (password not returned for security)
        smtp_configured=settings.is_smtp_configured(),
        smtp_host=settings.smtp_host,
        smtp_port=settings.smtp_port,
        smtp_user=settings.smtp_user,
        smtp_from_email=settings.smtp_from_email,
        smtp_from_name=settings.smtp_from_name,
        smtp_use_tls=settings.smtp_use_tls,
        smtp_use_ssl=settings.smtp_use_ssl,
        smtp_password_configured=bool(settings.smtp_password),
        # GH #1026: Discord / Telegram destinations are Alert Methods rows.
        discord_configured=_has_discord_alert_method(),
        telegram_configured=_has_telegram_alert_method(),
        webhook_configured=_has_enabled_alert_method("webhook"),
        stream_preview_mode=settings.stream_preview_mode,
        stream_user_agent=settings.stream_user_agent,
        auto_creation_excluded_terms=settings.auto_creation_excluded_terms,
        auto_creation_excluded_groups=settings.auto_creation_excluded_groups,
        auto_creation_exclude_auto_sync_groups=settings.auto_creation_exclude_auto_sync_groups,
        # GH #473 auto-creation safety-valve caps (skg35) — surfaced so the
        # operator can view + (as admin) adjust them from the Auto Creation UI.
        max_auto_created_channels_per_run=settings.max_auto_created_channels_per_run,
        max_auto_creation_log_entries=settings.max_auto_creation_log_entries,
        mcp_api_key_configured=bool(settings.mcp_api_key),
        # bd-p8fx9 (W4): MCP destructive-bulk batch caps (read-only surface).
        mcp_bulk_delete_soft_cap=settings.mcp_bulk_delete_soft_cap,
        mcp_bulk_delete_hard_cap=settings.mcp_bulk_delete_hard_cap,
        mcp_clear_auto_created_group_soft_cap=settings.mcp_clear_auto_created_group_soft_cap,
        mcp_bulk_merge_soft_cap=settings.mcp_bulk_merge_soft_cap,
        mcp_bulk_merge_hard_cap=settings.mcp_bulk_merge_hard_cap,
        telemetry_client_errors_enabled=settings.telemetry_client_errors_enabled,
        # Emby integration (bd-8wc6q). Surface the toggle + base URL so the
        # operator sees what's configured; the API key itself is masked —
        # only a boolean indicator is returned.
        emby_enabled=settings.emby_enabled,
        emby_base_url=settings.emby_base_url,
        emby_api_key_configured=bool(settings.emby_api_key),
        # Plex integration (bd-r5f0c.4). Same mask-secret posture as Emby.
        plex_enabled=settings.plex_enabled,
        plex_base_url=settings.plex_base_url,
        plex_token_configured=bool(settings.plex_token),
        # Jellyfin integration (bd-r5f0c.4). Same mask-secret posture.
        jellyfin_enabled=settings.jellyfin_enabled,
        jellyfin_base_url=settings.jellyfin_base_url,
        jellyfin_api_key_configured=bool(settings.jellyfin_api_key),
        # bd-mlcla: trusted media/proxy networks (ranking hint only).
        trusted_media_networks=settings.trusted_media_networks,
        # nngkg: DBAS outbound-policy mode (LAN-friendly default).
        ssrf_outbound_mode=settings.ssrf_outbound_mode,
        # bead zbnw7: Database Cleanup age windows.
        m3u_snapshot_days=settings.m3u_snapshot_days,
        m3u_change_log_days=settings.m3u_change_log_days,
        unique_client_connection_days=settings.unique_client_connection_days,
    )


# Bead ivxuv: each stored secret and the field naming the host it is sent to,
# with the words the refusal uses. The Dispatcharr URL is checked with its auth
# mode in ``update_settings`` (password mode, and xb9i7 for API key mode). The
# secret labels come from credential_sentinel.SETTINGS_CREDENTIAL_LABELS, which
# a restore's credential re-entry rows also read (bead 5z0l7).
_SECRET_DESTINATIONS: tuple[tuple[str, str, str, str], ...] = tuple(
    # (destination field, secret field, secret label, destination label)
    (destination, secret, SETTINGS_CREDENTIAL_LABELS[secret], destination_label)
    for destination, secret, destination_label in (
        ("smtp_host", "smtp_password", "SMTP host"),
        ("emby_base_url", "emby_api_key", "Emby base URL"),
        ("plex_base_url", "plex_token", "Plex base URL"),
        ("jellyfin_base_url", "jellyfin_api_key", "Jellyfin base URL"),
    )
)

# Bead vbbhy: the pairs a settings restore checks. The four above, and the
# Dispatcharr URL with each secret sent to it. Each secret is a group of fields:
# the Dispatcharr API key is ``dispatcharr_api_key`` plus its legacy mirror
# ``api_key`` (bd-jmi1c), which the settings loader promotes when the canonical
# field is empty, so both must go or neither can be trusted. A restore never
# refuses; it clears a secret whose destination it moves (secrets_a_restore_moves).
_RESTORE_SECRET_DESTINATIONS: tuple[tuple[str, tuple[tuple[str, tuple[str, ...]], ...], str], ...] = tuple(
    (destination, ((secret_label, (secret,)),), destination_label)
    for destination, secret, secret_label, destination_label in _SECRET_DESTINATIONS
) + (
    (
        "url",
        (
            (SETTINGS_CREDENTIAL_LABELS["password"], ("password",)),
            (SETTINGS_CREDENTIAL_LABELS["dispatcharr_api_key"], ("dispatcharr_api_key", "api_key")),
        ),
        "Dispatcharr URL",
    ),
)

# Bead ev1y8: a sync target's base URL, for ``routers.sync_targets``. Unlike
# the settings URLs it is stored as typed, and its path is part of the
# destination (see :func:`sync_target_base_url_key`).
SYNC_TARGET_BASE_URL = "sync_target_base_url"
# Bead ekmum: an M3U account's server URL, for ``routers.m3u``. Dispatcharr
# sends an Xtream Codes password to ``server_url`` plus a path, so it is
# compared as a sync target base URL is.
M3U_ACCOUNT_SERVER_URL = "m3u_account_server_url"
_PATH_KEYED_DESTINATIONS = frozenset({SYNC_TARGET_BASE_URL, M3U_ACCOUNT_SERVER_URL})

# Destinations the save normalizes before it compares them
# (_validate_outbound_base_url_on_save in update_settings).
_BASE_URL_DESTINATIONS = frozenset({"url", "emby_base_url", "plex_base_url", "jellyfin_base_url"})


def sync_target_base_url_key(raw: str) -> Optional[str]:
    """A sync target base URL as :func:`destination_changed` compares it, or ``None``.

    A sync target sends every request to ``base_url + path``, so behind a
    path-routed proxy the path selects the instance and is part of the
    destination (bead ev1y8). The key is the scheme and host in lower case
    (an IPv6 zone after ``%`` kept as typed), the userinfo and port as typed,
    the path without trailing slashes, and any query or fragment. ``None``
    when :func:`_base_url_syntax` refuses the URL, and for a non-ASCII
    authority, which the frontend port cannot compare the way Python does: a
    ``None`` key is always a move, so that only ever asks for the secrets.
    ``frontend/src/utils/outboundBaseUrl.ts`` ports this
    (``syncTargetBaseUrlKey``); both are held to
    ``frontend/src/utils/syncTargetBaseUrlVectors.json``.
    """
    if not isinstance(raw, str):
        return None
    normalized, _ = _base_url_syntax(raw)
    if normalized is None:
        return None
    parts = urlsplit(raw)
    if not parts.netloc.isascii():
        return None
    userinfo, at, hostinfo = parts.netloc.rpartition("@")
    zone = hostinfo.find("%") if hostinfo.startswith("[") else -1
    host = hostinfo.lower() if zone == -1 else hostinfo[:zone].lower() + hostinfo[zone:]
    key = f"{parts.scheme}://{userinfo}{at}{host}{parts.path.rstrip('/')}"
    if parts.query:
        key += f"?{parts.query}"
    if parts.fragment:
        key += f"#{parts.fragment}"
    return key


def destination_changed(destination: str, new: Any, stored: Any) -> bool:
    """Whether ``new`` moves the secret-bearing ``destination`` away from ``stored``.

    The one comparison the save (:func:`_require_secret_for_new_destination`,
    bead ivxuv), every settings restore (bead vbbhy), a sync target update
    (bead ev1y8) and an M3U account update (bead ekmum, compared as a sync
    target base URL) make. An empty new value is no move: the secret then goes
    nowhere. A settings base URL is compared as the save stores it: the text
    as sent, then its normalized form (:func:`_base_url_syntax`, scheme and
    authority only), so a path or an upper-case scheme is not a move but
    different userinfo is. A sync target base URL is compared by
    :func:`sync_target_base_url_key` on both sides, so its path is part of
    the destination and only trailing slashes and the case of the scheme and
    host are not. The SMTP host is compared as typed. A value that does not
    parse is a move.
    """
    if not new or new == stored:
        return False
    if destination in _PATH_KEYED_DESTINATIONS:
        key = sync_target_base_url_key(new)
        return key is None or key != sync_target_base_url_key(stored)
    if destination in _BASE_URL_DESTINATIONS and isinstance(new, str):
        normalized, _ = _base_url_syntax(new)
        if normalized is not None and normalized == stored:
            return False
    return True


# Bead sx6mj: the SMTP security mode decides whether the password travels
# encrypted, so turning encryption off sends it somewhere less safe than it was
# saved for. The mode is two flags, each with the model's default; every sender
# encrypts when either is on (SSL first) and logs in in the clear when both are
# off. The Settings page shows them as one select: TLS (STARTTLS), SSL, None.
_SMTP_SECURITY_FLAGS: tuple[tuple[str, bool], ...] = (("smtp_use_tls", True), ("smtp_use_ssl", False))
SMTP_SECURITY_LABEL = "SMTP security"
# The text values pydantic's lax bool mode reads as True (case ignored). A raw
# restore value is compared before the model coerces it.
_TRUE_TEXT = frozenset({"1", "on", "t", "true", "y", "yes"})


def _smtp_flag_on(value: Any) -> bool:
    """Whether the settings model would read ``value`` as True.

    Anything it would refuse, or read as False, is off: a value that is not
    clearly encryption never counts as it.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_TEXT
    return False


def smtp_encrypted(values: Mapping[str, Any]) -> bool:
    """Whether settings ``values`` send SMTP over TLS (STARTTLS or SSL).

    A flag left out reads as the model default (STARTTLS on, SSL off).
    """
    return any(_smtp_flag_on(values.get(flag, default)) for flag, default in _SMTP_SECURITY_FLAGS)


def smtp_security_downgraded(new: Mapping[str, Any], stored: Mapping[str, Any]) -> bool:
    """Whether ``new`` turns off the SMTP encryption ``stored`` has (bead sx6mj).

    TLS or SSL to None is a downgrade. A change between TLS and SSL, an
    upgrade, and None kept as None are not.
    """
    return smtp_encrypted(stored) and not smtp_encrypted(new)


def _smtp_security_of(model: BaseModel) -> dict[str, Any]:
    return {flag: getattr(model, flag) for flag, _ in _SMTP_SECURITY_FLAGS}


# Policy: the SMTP port is part of where the password goes, as a port is part
# of a URL's destination; another port on the same host can be another service.
# Default: the model's port when the key is missing.
SMTP_PORT_LABEL = "SMTP port"
_SMTP_DEFAULT_PORT = 587


def _smtp_port_value(value: Any) -> Optional[int]:
    """The port the settings model would store for ``value``, or ``None``.

    Whole numbers, and text or floats that are one (pydantic's lax int mode);
    a bool or anything else is ``None``, which never equals a port.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def smtp_port_changed(new: Mapping[str, Any], stored: Mapping[str, Any]) -> bool:
    """Whether ``new`` sends SMTP to another port than ``stored`` (bead sx6mj).

    A key left out reads as the model default (587). A value that is not a
    port counts as a change.
    """
    new_port = _smtp_port_value(new.get("smtp_port", _SMTP_DEFAULT_PORT))
    stored_port = _smtp_port_value(stored.get("smtp_port", _SMTP_DEFAULT_PORT))
    return new_port is None or new_port != stored_port


def _smtp_connection_move(new: Mapping[str, Any], stored: Mapping[str, Any]) -> Optional[str]:
    """What, besides the host, moves the SMTP password: a label, or ``None``.

    A downgrade (:func:`smtp_security_downgraded`) is named first, since that
    is what sends the password unencrypted; then a new port.
    """
    if smtp_security_downgraded(new, stored):
        return SMTP_SECURITY_LABEL
    if smtp_port_changed(new, stored):
        return SMTP_PORT_LABEL
    return None


def _smtp_connection_of(model: BaseModel) -> dict[str, Any]:
    return {**_smtp_security_of(model), "smtp_port": model.smtp_port}


def secrets_a_restore_moves(
    stored: Mapping[str, Any], restored: Mapping[str, Any], archived: Mapping[str, Any],
) -> list[tuple[str, list[str], list[str]]]:
    """The stored secrets a settings restore would keep for a new destination.

    ``stored`` is the live settings, ``restored`` what the restore is about to
    write, and ``archived`` the archive's own settings. For each pair whose
    destination ``restored`` moves (:func:`destination_changed`), a stored,
    non-empty secret field the archive carries no real value for (the key left
    out, or the redaction placeholder) would be kept and sent to the new host.

    Returns ``(destination label, fields to clear, secret labels)`` per moved
    pair with something to clear, in table order. The labels name the secrets
    the operator must enter again: a secret group the archive carries a real
    value for in any field is not one (an archived legacy ``api_key`` becomes
    the key once the stale canonical field is cleared), though its stale
    fields are still cleared. Names only, never values.

    Bead sx6mj: a restore that keeps a non-empty SMTP host but turns SMTP
    encryption off (:func:`smtp_security_downgraded`) or changes the port
    (:func:`smtp_port_changed`) moves the SMTP password too, reported under
    :data:`SMTP_SECURITY_LABEL` or :data:`SMTP_PORT_LABEL` when the host
    itself did not move.
    """
    def carried(field: str) -> bool:
        return field in archived and not is_redaction_sentinel(archived[field])

    def stale_secrets(groups) -> tuple[list[str], list[str]]:
        fields: list[str] = []
        labels: list[str] = []
        for label, members in groups:
            stale = [field for field in members if stored.get(field) and not carried(field)]
            if not stale:
                continue
            fields.extend(stale)
            if not any(carried(field) for field in members):
                labels.append(label)
        return fields, labels

    moved = []
    for destination, groups, destination_label in _RESTORE_SECRET_DESTINATIONS:
        if not destination_changed(destination, restored.get(destination), stored.get(destination)):
            moved_by = (
                _smtp_connection_move(restored, stored)
                if destination == "smtp_host" and restored.get("smtp_host")
                else None
            )
            if moved_by is None:
                continue
            destination_label = moved_by
        fields, labels = stale_secrets(groups)
        if fields:
            moved.append((destination_label, fields, labels))
    return moved


def restore_cleared_secret_note(
    destination_label: str, secret_labels: list[str], *, is_dry_run: bool = False,
) -> str:
    """The operator note for one pair :func:`secrets_a_restore_moves` returned."""
    secrets = " and ".join(secret_labels)
    pronoun = "them" if len(secret_labels) > 1 else "it"
    verb = "would clear" if is_dry_run else "cleared"
    if destination_label == SMTP_SECURITY_LABEL:
        return (
            f"This backup turns off SMTP encryption (Security: None) but does not carry the "
            f"{secrets}, so the restore {verb} the saved {secrets} instead of sending {pronoun} "
            f"unencrypted. Enter the {secrets} again in Settings."
        )
    return (
        f"This backup changes the {destination_label} but does not carry the {secrets}, "
        f"so the restore {verb} the saved {secrets} instead of sending {pronoun} to the new "
        f"address. Enter the {secrets} again in Settings."
    )


# Bead 1pqgo: the outbound URLs a settings restore checks as the save checks
# them (_validate_outbound_base_url_on_save in update_settings), each with its
# service's secret fields and labels from _RESTORE_SECRET_DESTINATIONS.
_RESTORE_OUTBOUND_URLS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], str], ...] = tuple(
    (
        destination,
        tuple(field for _, members in groups for field in members),
        tuple(label for label, _ in groups),
        destination_label,
    )
    for destination, groups, destination_label in _RESTORE_SECRET_DESTINATIONS
    # Bead nnqqz: the SMTP host too, checked as a host rather than a URL.
    if destination in _BASE_URL_DESTINATIONS or destination == "smtp_host"
)

# Bead 38uza: the login that goes with an outbound address. When a restore
# refuses the address it keeps these live values too, so the backup's login is
# never paired with the live host.
_RESTORE_LOGIN_FIELDS: dict[str, tuple[str, ...]] = {
    "url": ("username", "auth_method"),
    "smtp_host": ("smtp_user",),
}


def restore_fields_held_for_refused(destination: str) -> tuple[str, ...]:
    """Every setting a restore keeps live when it refuses ``destination``.

    The address itself, the secrets sent to it and its login
    (:func:`check_restored_outbound_settings`). The DBAS ECM-settings importer
    reports each of these that the archive would have changed as held back.
    """
    for candidate, secret_fields, _, _ in _RESTORE_OUTBOUND_URLS:
        if candidate == destination:
            return (destination, *secret_fields, *_RESTORE_LOGIN_FIELDS.get(destination, ()))
    return (destination,)

# How strict each outbound-policy mode is, and its name on the Settings page.
_OUTBOUND_MODE_STRICTNESS = {"lan_friendly": 0, "public_only": 1}
_OUTBOUND_MODE_LABELS = {
    "lan_friendly": "Allow your home network",
    "public_only": "Public internet only",
}
_OUTBOUND_MODE_PAGE = "Settings > Backup & Restore > Where backups can be sent"


def _known_outbound_mode(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value in _OUTBOUND_MODE_STRICTNESS else None


def _restored_outbound_mode(
    stored: Mapping[str, Any], restored: dict, archived: Mapping[str, Any], is_dry_run: bool,
) -> tuple[str, Optional[str]]:
    """Settle ``ssrf_outbound_mode`` in ``restored``: a restore may tighten it, never loosen it.

    The mode decides which hosts every outbound path may reach, and its only
    field-specific writer is a human-admin endpoint. A backup is a file whose
    content the operator does not see, so moving that fence toward LAN and
    loopback is left to that endpoint. A stricter or equal archived mode is
    restored. A less strict one, or a value ECM does not know (which
    :func:`security.ssrf.get_ssrf_mode` reads as the least strict), keeps the
    live value. Returns the mode in effect after the restore and the operator
    note, if the archived mode was not taken.
    """
    live_raw = stored.get("ssrf_outbound_mode")
    live = _known_outbound_mode(live_raw) or "lan_friendly"
    if (
        "ssrf_outbound_mode" in archived
        and not is_redaction_sentinel(archived["ssrf_outbound_mode"])
        # The live value itself, even one ECM does not know, changes nothing.
        and not ("ssrf_outbound_mode" in stored and archived["ssrf_outbound_mode"] == live_raw)
    ):
        wanted = _known_outbound_mode(archived["ssrf_outbound_mode"])
        if wanted is not None and _OUTBOUND_MODE_STRICTNESS[wanted] >= _OUTBOUND_MODE_STRICTNESS[live]:
            restored["ssrf_outbound_mode"] = wanted
            return wanted, None
        if "ssrf_outbound_mode" in stored:
            restored["ssrf_outbound_mode"] = live_raw
        else:
            restored.pop("ssrf_outbound_mode", None)
        kept = _OUTBOUND_MODE_LABELS[live]
        verb = "would keep" if is_dry_run else "kept"
        if wanted is None:
            why = "carries an outbound policy mode this version of ECM does not recognise"
        else:
            why = (
                f"sets the outbound policy mode to {_OUTBOUND_MODE_LABELS[wanted]}, "
                f"which is less strict than this instance's {kept}"
            )
        return live, (
            f"This backup {why}, so the restore {verb} {kept}. "
            f"To change it, use {_OUTBOUND_MODE_PAGE}."
        )
    return _known_outbound_mode(restored.get("ssrf_outbound_mode")) or "lan_friendly", None


def check_restored_outbound_settings(
    stored: Mapping[str, Any], restored: dict, archived: Mapping[str, Any],
    *, is_dry_run: bool = False,
) -> tuple[list[str], list[str]]:
    """Run the save's outbound checks on what a settings restore is about to write.

    ``stored`` is the live settings, ``restored`` what the restore would write
    (edited in place), and ``archived`` the archive's own settings. Bead 1pqgo:
    every restore stored archived base URLs the save refuses, and the runtime
    clients do not re-check, so a backup could point a poller at a metadata
    address with a key of its own.

    First ``ssrf_outbound_mode`` (:func:`_restored_outbound_mode`). Then each
    Dispatcharr, Emby, Plex and Jellyfin URL the restore changes, non-empty, is
    checked as :func:`update_settings` checks it (:func:`_sanitize_base_url`,
    same DNS lookup and same pass for a host that does not resolve), under the
    mode in effect after the restore. The SMTP host the restore changes is
    checked as the save checks it too (:func:`_smtp_host_save_error`, bead
    nnqqz). An accepted URL is stored as the save
    stores it. A refused one is not: the live URL and the live secrets of that
    service are kept, so a secret the archive brought for the refused address
    is not taken. So is the live login for it (bead 38uza: the Dispatcharr
    username and authentication method, the SMTP username), so the backup's
    login is never paired with the live host, and the note names any login
    setting the backup would have changed. A restore never refuses as a whole.

    A value that is not text (a YAML ``!!binary`` scalar, a number, a list) is
    refused the same way rather than left for the model to convert.

    Returns the refused destination fields and the operator notes. The notes
    name the service and the reason, never the URL (it can carry userinfo).
    """
    notes: list[str] = []
    mode_value, mode_note = _restored_outbound_mode(stored, restored, archived, is_dry_run)
    if mode_note is not None:
        notes.append(mode_note)
    from security.ssrf import SSRFMode

    mode = SSRFMode(mode_value)

    def keep_live(field: str) -> None:
        if field in stored:
            restored[field] = stored[field]
        else:
            restored.pop(field, None)

    refused: list[str] = []
    for destination, secret_fields, _, destination_label in _RESTORE_OUTBOUND_URLS:
        if destination not in restored:
            continue
        value = restored[destination]
        if isinstance(value, str):
            if not value or value == stored.get(destination):
                continue
            if destination == "smtp_host":
                err = _smtp_host_save_error(value, mode)
                if err is None:
                    continue
            else:
                sanitized, err = _sanitize_base_url(value, mode=mode)
                if err is None and sanitized is not None:
                    restored[destination] = sanitized
                    continue
        else:
            # Review B1: anything but text is refused, never left for the model
            # to coerce after this check (pydantic's lax str mode turns YAML
            # ``!!binary`` bytes into the very URL this check never saw). A
            # value the model has already converted (DBAS) arrives as text.
            err = "it is not text"
        brought = [
            label
            for label, members in next(
                groups for d, groups, _ in _RESTORE_SECRET_DESTINATIONS if d == destination
            )
            if any(
                field in archived
                and archived[field]
                and not is_redaction_sentinel(archived[field])
                and archived[field] != stored.get(field)
                for field in members
            )
        ]
        # Bead 38uza: the login the archive would change, named in the note.
        login_fields = _RESTORE_LOGIN_FIELDS.get(destination, ())
        login_changed = [
            settings_field_label(field)
            for field in login_fields
            if field in archived
            and not is_redaction_sentinel(archived[field])
            and archived[field] != stored.get(field)
        ]
        keep_live(destination)
        for field in (*secret_fields, *login_fields):
            keep_live(field)
        refused.append(destination)
        verb, kept = ("would not be", "would keep") if is_dry_run else ("was not", "kept")
        not_taken = ""
        if brought:
            not_taken = " and %s the backup's %s" % (
                "would not take" if is_dry_run else "did not take", " and ".join(brought),
            )
        kept_names = [destination_label, *login_changed]
        kept_items = (
            ", ".join(kept_names[:-1]) + " and " + kept_names[-1]
            if len(kept_names) > 1 else destination_label
        )
        notes.append(
            f"This backup's {destination_label} {verb} restored: {err}. The restore "
            f"{kept} the current {kept_items}{not_taken}. Check the address under Settings."
        )
    return refused, notes


def _require_secret_for_new_destination(
    request: SettingsRequest, current: DispatcharrSettings,
) -> None:
    """400 when a request moves a stored secret's destination without the secret.

    An omitted or empty secret keeps the stored one, so without this check a
    request changing only ``smtp_host`` or a media server base URL sent the
    stored secret to the new host on the next use, a secret no response ever
    returns. A destination resent unchanged, or cleared to "" (the secret goes
    nowhere), needs no secret, and neither does a destination with no stored
    secret. Raises before anything is written, naming every missing field.
    """
    missing = []
    for destination, secret, secret_label, destination_label in _SECRET_DESTINATIONS:
        if (
            destination_changed(destination, getattr(request, destination), getattr(current, destination))
            and getattr(current, secret)
            and not getattr(request, secret)
        ):
            missing.append(
                f"{secret_label} is required when changing the {destination_label}: "
                f"send {secret} with the new {destination}"
            )
    # Bead sx6mj: turning SMTP encryption off sends the stored password in the
    # clear, and a new port can be another service, so each needs the password
    # too. One line when the host moved as well, or both changed.
    moved_by = (
        _smtp_connection_move(_smtp_connection_of(request), _smtp_connection_of(current))
        if (
            request.smtp_host
            and current.smtp_password
            and not request.smtp_password
            and not destination_changed("smtp_host", request.smtp_host, current.smtp_host)
        )
        else None
    )
    if moved_by == SMTP_SECURITY_LABEL:
        missing.append(
            f"SMTP password is required when changing the {SMTP_SECURITY_LABEL} to None: "
            "send smtp_password with smtp_use_tls and smtp_use_ssl both false"
        )
    elif moved_by == SMTP_PORT_LABEL:
        missing.append(
            f"SMTP password is required when changing the {SMTP_PORT_LABEL}: "
            "send smtp_password with the new smtp_port"
        )
    if missing:
        # Field names only, never values.
        logger.warning(
            "[SETTINGS] Settings update failed: %d secret(s) required for a changed destination",
            len(missing),
        )
        raise HTTPException(status_code=400, detail="; ".join(missing))


def _stored_key_for_connection_test(url: str) -> tuple[str, Optional[str]]:
    """The stored Dispatcharr API key a blank-key connection test may use (bead 3if4m).

    The connection dialog keeps the stored key when its field is left blank,
    and Save needs a passed test, so the test uses the stored key where the
    save would keep it: on an install already in API key mode, for a ``url``
    that is no move from the stored one. That is :func:`destination_changed`,
    the comparison behind the save's own rule (bead xb9i7, in
    ``update_settings``), so the stored key is only ever sent to the host it
    was saved for. The key stays server-side: no response carries it.

    Returns ``(key, None)``, or ``("", refusal)`` with operator text.
    """
    stored = get_settings()
    # The loader promotes the legacy ``api_key`` field (bd-jmi1c); read both
    # in case it has not run on this copy.
    stored_key = stored.dispatcharr_api_key or stored.api_key
    if stored.auth_method != "api_key" or not stored_key:
        return "", "API key is required"
    if destination_changed("url", url, stored.url):
        return "", "API key is required when changing the Dispatcharr URL"
    return stored_key, None


@router.post("")
async def update_settings(
    request: SettingsRequest,
    is_settings_admin: bool = Depends(_resolve_settings_admin),
):
    """Update Dispatcharr connection settings.

    kgz3k / 69z37: every field is install-wide, so a field-level admin gate
    (``_assert_admin_for_changed_fields``) refuses a non-admin — including
    the MCP service principal — who attempts to change any of them. A
    non-admin request that changes nothing still passes.
    Every non-empty outbound base URL is SSRF-validated on save. Discord and
    Telegram destinations are Alert Methods since GH #1026; an old client that
    still sends their fields here has them ignored.
    """
    current_settings = get_settings()
    # Bead xb9i7: an omitted form field keeps its stored value. Done first, so
    # nothing below can read an omitted field as a change.
    request = _with_omitted_form_fields_from_storage(request, current_settings)
    # The typed URL can carry userinfo or a token query value, and the
    # Dispatcharr username is a credential half; neither is logged
    # (enhancedchannelmanager-f88y3.21).
    logger.debug(
        "[SETTINGS] POST /api/settings - URL: %s", redact_stored_credentials(request.url)
    )

    # kgz3k field-level admin gate — reject a non-admin (or MCP key) trying to
    # change any admin-only field BEFORE any validation or write side effect.
    _assert_admin_for_changed_fields(request, current_settings, is_settings_admin)

    if request.user_timezone != current_settings.user_timezone:
        _validate_user_timezone_on_save(request.user_timezone)

    # kgz3k SSRF-on-save — validate every CHANGED, NON-EMPTY outbound base URL
    # through the canonical mode-aware chokepoint. Empty = operator disabling an integration
    # (allowed). We validate only on CHANGE: an already-stored value was either
    # validated on a prior save or predates this guard, and an unreachable-but-
    # legitimate LAN host that is already configured must not be un-saveable on
    # an unrelated pref edit. A change to a blocked host is the attack we stop.
    # Sanitized URLs replace the raw request values so storage is normalized.
    if request.url and request.url != current_settings.url:
        request.url = _validate_outbound_base_url_on_save("Dispatcharr URL", request.url)
    if request.emby_base_url and request.emby_base_url != current_settings.emby_base_url:
        request.emby_base_url = _validate_outbound_base_url_on_save("Emby base URL", request.emby_base_url)
    if request.plex_base_url and request.plex_base_url != current_settings.plex_base_url:
        request.plex_base_url = _validate_outbound_base_url_on_save("Plex base URL", request.plex_base_url)
    if request.jellyfin_base_url and request.jellyfin_base_url != current_settings.jellyfin_base_url:
        request.jellyfin_base_url = _validate_outbound_base_url_on_save("Jellyfin base URL", request.jellyfin_base_url)
    # Bead nnqqz: the SMTP host meets the same policy, on change only.
    if request.smtp_host and request.smtp_host != current_settings.smtp_host:
        smtp_error = _smtp_host_save_error(request.smtp_host, subject="The SMTP host")
        if smtp_error is not None:
            raise HTTPException(status_code=400, detail=f"{smtp_error}.")

    # Bead ivxuv: a stored secret never follows its destination to a new host
    # unless the same request sends the secret. After the URL normalization
    # above, so a base URL that lands on the stored one is not a change.
    _require_secret_for_new_destination(request, current_settings)

    # bead ...-qsqfv: resolve public_base_url under preserve-on-omit, then
    # validate. Unlike the outbound URLs above we validate on every supplied
    # value, not only on change: this one is normalized on the way in (case,
    # trailing slash), so re-saving an equal-but-differently-typed value should
    # still land in canonical form, and there is no unreachable-LAN-host
    # concern here because ECM never dials it.
    if request.public_base_url is None:
        public_base_url = current_settings.public_base_url
    else:
        public_base_url = _validate_public_base_url_on_save(request.public_base_url)

    # If password is not provided, keep the existing password (preserve-on-omit
    # lets the UI update non-auth fields without re-asking for the secret).
    password = request.password if request.password else current_settings.password
    # bd-jmi1c (GH #273): accept either ``dispatcharr_api_key`` (canonical)
    # or legacy ``api_key`` in the request body. Canonical wins when both
    # are provided. The preserved value also prefers canonical so an older
    # frontend bundle sending only ``api_key`` doesn't unconditionally clobber
    # a freshly-rotated canonical value with the legacy mirror.
    # Back-compat: drop ``or request.api_key`` and the conflict-WARN block in v0.19.0 (bd-ewm4h).
    request_dispatcharr_key = request.dispatcharr_api_key or request.api_key
    # bd-jmi1c P1-1: warn (per request — POST is rare enough that flag-gating
    # isn't worth it) when both fields are present in the body and differ.
    # The canonical wins silently otherwise; logging only the conflict case
    # avoids spam from clients that double-send for back-compat.
    if (
        request.dispatcharr_api_key
        and request.api_key
        and request.dispatcharr_api_key != request.api_key
    ):
        logger.warning(
            "[SETTINGS] POST body has differing 'dispatcharr_api_key' and "
            "'api_key' values; using canonical 'dispatcharr_api_key' and "
            "ignoring 'api_key'. (bd-jmi1c, GH #273)"
        )
    dispatcharr_api_key = (
        request_dispatcharr_key
        if request_dispatcharr_key
        else (current_settings.dispatcharr_api_key or current_settings.api_key)
    )

    # Same for SMTP password - preserve existing if not provided
    smtp_password = request.smtp_password if request.smtp_password else current_settings.smtp_password

    # Emby API key: preserve-on-omit (bd-8wc6q). A partial POST that doesn't
    # send ``emby_api_key`` must keep the stored value — same contract as
    # ``smtp_password`` and ``mcp_api_key`` so the Settings UI can save
    # non-secret fields (toggle, base URL) without re-asking for the key.
    emby_api_key = request.emby_api_key if request.emby_api_key else current_settings.emby_api_key

    # Plex token + Jellyfin API key: same preserve-on-omit posture
    # (bd-r5f0c.4). A partial POST (e.g. older frontend bundle that doesn't
    # know about Plex / Jellyfin yet) must NOT silently clear stored secrets
    # or flip toggles back to defaults.
    plex_token = request.plex_token if request.plex_token else current_settings.plex_token
    jellyfin_api_key = (
        request.jellyfin_api_key
        if request.jellyfin_api_key
        else current_settings.jellyfin_api_key
    )

    # bd-mlcla: trusted_media_networks preserve-on-omit. An older frontend
    # bundle that doesn't send the field (None) keeps the stored value; an
    # explicit empty list clears it.
    trusted_media_networks = (
        request.trusted_media_networks
        if request.trusted_media_networks is not None
        else current_settings.trusted_media_networks
    )
    backend_log_file_max_bytes = (
        request.backend_log_file_max_bytes
        if request.backend_log_file_max_bytes is not None
        else current_settings.backend_log_file_max_bytes
    )
    backend_log_file_backup_count = (
        request.backend_log_file_backup_count
        if request.backend_log_file_backup_count is not None
        else current_settings.backend_log_file_backup_count
    )
    stream_sort_strategy = (
        request.stream_sort_strategy
        if request.stream_sort_strategy is not None
        else current_settings.stream_sort_strategy
    )
    stream_sort_point_rules = (
        request.stream_sort_point_rules
        if request.stream_sort_point_rules is not None
        else current_settings.stream_sort_point_rules
    )
    use_resdet_for_resolution = (
        request.use_resdet_for_resolution
        if request.use_resdet_for_resolution is not None
        else current_settings.use_resdet_for_resolution
    )

    # MCP API key is never accepted on this endpoint (it has dedicated
    # generate/revoke endpoints) — always preserve the stored value so a
    # partial POST cannot silently revoke it (bd-vj8n9).
    mcp_api_key = current_settings.mcp_api_key

    if request.auth_method not in ("password", "api_key"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid auth_method: {request.auth_method!r} (expected 'password' or 'api_key')",
        )

    mode_changed = request.auth_method != current_settings.auth_method
    # auth_changed tracks whether any credential-relevant field changed,
    # used downstream for the save-success log line. Default False so it's
    # always defined even in api_key mode.
    auth_changed = mode_changed or request.url != current_settings.url
    if request.auth_method == "api_key":
        # api_key mode: url + api_key required; ignore password entirely.
        # Require a new key when switching modes or rotating an empty key.
        # bd-jmi1c: accept either field name on the request body.
        if mode_changed and not request_dispatcharr_key:
            raise HTTPException(
                status_code=400,
                detail="API key is required when switching to API key authentication",
            )
        # Bead xb9i7 (security review F1): a new Dispatcharr URL needs the key
        # sent with it, as password mode needs the password, so the stored key
        # is never sent to a new host the request did not also give a key for.
        # Before partial saves, a URL-only body was refused only by accident
        # (the omitted auth_method defaulted to password, a mode change).
        if request.url != current_settings.url and not request_dispatcharr_key:
            logger.warning("[SETTINGS] Settings update failed: API key required when changing the Dispatcharr URL")
            raise HTTPException(
                status_code=400,
                detail=(
                    "API key is required when changing the Dispatcharr URL: send "
                    "dispatcharr_api_key with the new url"
                ),
            )
        if not dispatcharr_api_key:
            raise HTTPException(
                status_code=400,
                detail="API key is required when auth_method is 'api_key'",
            )
    else:
        # password mode: url + username + password required. Ask for the password
        # again if url/username/mode changed, to avoid silently reusing an old one.
        auth_changed = (
            auth_changed
            or request.username != current_settings.username
        )
        if auth_changed and not request.password:
            logger.warning("[SETTINGS] Settings update failed: password required when changing auth mode, URL or username")
            raise HTTPException(
                status_code=400,
                detail="Password is required when changing auth method, URL or username",
            )

    normalization = request.normalization_settings
    normalization_sent = (
        normalization.model_fields_set if normalization is not None else frozenset()
    )

    form_values = dict(
        url=request.url,
        auth_method=request.auth_method,
        username=request.username,
        password=password,
        # bd-jmi1c (GH #273): canonical field; ``save_settings()`` mirrors
        # this value into the legacy ``api_key`` field on disk for one
        # release of back-compat with external readers.
        dispatcharr_api_key=dispatcharr_api_key,
        auto_rename_channel_number=request.auto_rename_channel_number,
        include_channel_number_in_name=request.include_channel_number_in_name,
        channel_number_separator=request.channel_number_separator,
        remove_country_prefix=request.remove_country_prefix,
        include_country_in_name=request.include_country_in_name,
        country_separator=request.country_separator,
        timezone_preference=request.timezone_preference,
        show_stream_urls=request.show_stream_urls,
        hide_auto_sync_groups=request.hide_auto_sync_groups,
        hide_ungrouped_streams=request.hide_ungrouped_streams,
        hide_epg_urls=request.hide_epg_urls,
        hide_m3u_urls=request.hide_m3u_urls,
        gracenote_conflict_mode=request.gracenote_conflict_mode,
        theme=request.theme,
        date_format=request.date_format,
        default_channel_profile_ids=request.default_channel_profile_ids,
        linked_m3u_accounts=request.linked_m3u_accounts,
        allow_multi_provider_auto_sync=request.allow_multi_provider_auto_sync,
        epg_auto_match_threshold=request.epg_auto_match_threshold,
        dedup_threshold=request.dedup_threshold,
        dedup_m3u_toast_suppressed=request.dedup_m3u_toast_suppressed,
        custom_network_prefixes=request.custom_network_prefixes,
        custom_network_suffixes=request.custom_network_suffixes,
        stats_poll_interval=request.stats_poll_interval,
        user_timezone=request.user_timezone,
        backend_log_level=request.backend_log_level,
        backend_log_file_max_bytes=backend_log_file_max_bytes,
        backend_log_file_backup_count=backend_log_file_backup_count,
        frontend_log_level=request.frontend_log_level,
        vlc_open_behavior=request.vlc_open_behavior,
        stream_probe_timeout=request.stream_probe_timeout,
        use_resdet_for_resolution=use_resdet_for_resolution,
        stream_probe_schedule_time=request.stream_probe_schedule_time,
        bitrate_sample_duration=request.bitrate_sample_duration,
        parallel_probing_enabled=request.parallel_probing_enabled,
        max_concurrent_probes=request.max_concurrent_probes,
        probe_capacity_wait_timeout=request.probe_capacity_wait_timeout,
        profile_distribution_strategy=request.profile_distribution_strategy,
        skip_recently_probed_hours=request.skip_recently_probed_hours,
        refresh_m3us_before_probe=request.refresh_m3us_before_probe,
        auto_reorder_after_probe=request.auto_reorder_after_probe,
        push_stream_stats_to_dispatcharr=request.push_stream_stats_to_dispatcharr,
        probe_retry_count=request.probe_retry_count,
        probe_retry_delay=request.probe_retry_delay,
        stream_fetch_page_limit=request.stream_fetch_page_limit,
        stream_sort_priority=request.stream_sort_priority,
        stream_sort_strategy=stream_sort_strategy,
        stream_sort_point_rules=stream_sort_point_rules,
        stream_sort_tie_order=request.stream_sort_tie_order,
        stream_sort_enabled=request.stream_sort_enabled,
        m3u_account_priorities=request.m3u_account_priorities,
        black_screen_detection_enabled=request.black_screen_detection_enabled,
        black_screen_sample_duration=request.black_screen_sample_duration,
        low_fps_threshold=request.low_fps_threshold,
        low_bitrate_threshold=request.low_bitrate_threshold,
        deprioritize_low_bitrate=request.deprioritize_low_bitrate,
        playback_reconnect_threshold=request.playback_reconnect_threshold,
        playback_start_failure_threshold=request.playback_start_failure_threshold,
        deprioritize_unstable=request.deprioritize_unstable,
        deprioritize_failed_streams=request.deprioritize_failed_streams,
        deprioritize_black_screen=request.deprioritize_black_screen,
        deprioritize_low_fps=request.deprioritize_low_fps,
        deprioritize_stalled=request.deprioritize_stalled,
        failed_stream_sort_order=request.failed_stream_sort_order,
        strike_threshold=request.strike_threshold,
        # Convert normalization_settings from API format to backend format.
        # Omitted or null keeps both stored halves; within the object, each
        # half that is omitted keeps its stored value too (bead xb9i7).
        disabled_builtin_tags=(
            normalization.disabledBuiltinTags
            if "disabledBuiltinTags" in normalization_sent
            else current_settings.disabled_builtin_tags
        ),
        custom_normalization_tags=(
            [{"value": tag.value, "mode": tag.mode} for tag in normalization.customTags]
            if "customTags" in normalization_sent
            else current_settings.custom_normalization_tags
        ),
        normalize_on_channel_create=request.normalize_on_channel_create,
        # Canonical public origin for emailed links, resolved + validated above.
        public_base_url=public_base_url,
        # Shared SMTP settings
        smtp_host=request.smtp_host,
        smtp_port=request.smtp_port,
        smtp_user=request.smtp_user,
        smtp_password=smtp_password,
        smtp_from_email=request.smtp_from_email,
        smtp_from_name=request.smtp_from_name,
        smtp_use_tls=request.smtp_use_tls,
        smtp_use_ssl=request.smtp_use_ssl,
        # GH #1026: not on this contract any more. Carry the stored values so
        # a settings save never discards one notification_migration has not
        # moved yet (e.g. restored while settings.json was read-only).
        discord_webhook_url=current_settings.discord_webhook_url,
        telegram_bot_token=current_settings.telegram_bot_token,
        telegram_chat_id=current_settings.telegram_chat_id,
        stream_preview_mode=request.stream_preview_mode,
        stream_user_agent=request.stream_user_agent,
        auto_creation_excluded_terms=request.auto_creation_excluded_terms,
        auto_creation_excluded_groups=request.auto_creation_excluded_groups,
        auto_creation_exclude_auto_sync_groups=request.auto_creation_exclude_auto_sync_groups,
        # GH #473 safety-valve caps (skg35). Threaded from the request so an
        # admin can adjust them; the config validator normalizes a negative to
        # the 0 = disabled sentinel. Admin-gated on write (see
        # _ADMIN_ONLY_SETTINGS_FIELDS) so a non-admin / MCP key cannot change them.
        max_auto_created_channels_per_run=request.max_auto_created_channels_per_run,
        max_auto_creation_log_entries=request.max_auto_creation_log_entries,
        # MCP API key is preserved from current settings — see comment above
        # where mcp_api_key is captured (bd-vj8n9).
        mcp_api_key=mcp_api_key,
        telemetry_client_errors_enabled=request.telemetry_client_errors_enabled,
        # Emby integration (bd-8wc6q). emby_api_key uses the preserve-on-omit
        # pattern resolved above so a partial POST cannot silently clear the
        # stored key.
        emby_enabled=request.emby_enabled,
        emby_base_url=request.emby_base_url,
        emby_api_key=emby_api_key,
        # Plex integration (bd-r5f0c.4). plex_token preserved above.
        plex_enabled=request.plex_enabled,
        plex_base_url=request.plex_base_url,
        plex_token=plex_token,
        # Jellyfin integration (bd-r5f0c.4). jellyfin_api_key preserved above.
        jellyfin_enabled=request.jellyfin_enabled,
        jellyfin_base_url=request.jellyfin_base_url,
        jellyfin_api_key=jellyfin_api_key,
        # bd-mlcla: trusted media/proxy networks (preserve-on-omit above).
        trusted_media_networks=trusted_media_networks,
        # Internal bookkeeping marker (GH #484): never sent by the UI, so it MUST
        # be preserved from current settings — rebuilding the model here would
        # otherwise reset it to False and re-arm the one-time league-strip heal,
        # re-clobbering the user's require_delimiter choice on the next boot.
        league_delimiter_heal_applied=current_settings.league_delimiter_heal_applied,
        # ADR-013 (bead 312nk.2): WS channel_stats subscriber flags. Not yet
        # surfaced in the UI (operator-driven soak via settings.json), so they
        # MUST be preserved from current settings — rebuilding the model here
        # would otherwise reset an operator's opt-in back to the default OFF on
        # the next UI settings-save.
        use_ws_channel_stats=current_settings.use_ws_channel_stats,
        ws_suppress_poll_when_healthy=current_settings.ws_suppress_poll_when_healthy,
        # ADR-013 §D2 (bead 312nk.3): steady-state session_telemetry write
        # cadence. Like the WS flags above it is operator-driven via
        # settings.json (not surfaced in the UI), so it MUST be preserved from
        # current settings — rebuilding the model here would otherwise reset an
        # operator's tuned value back to the default on the next UI settings-save.
        telemetry_write_interval=current_settings.telemetry_write_interval,
        # ADR-013 §D3/§D4 (bead 312nk.4): stream->provider and user->username
        # cache TTLs. Operator-driven via settings.json (not surfaced in the
        # UI), so they MUST be preserved from current settings — rebuilding the
        # model here would otherwise reset a tuned value back to the default on
        # the next UI settings-save.
        stream_provider_cache_ttl=current_settings.stream_provider_cache_ttl,
        user_username_cache_ttl=current_settings.user_username_cache_ttl,
        # nngkg: DBAS outbound-policy mode is written ONLY through the dedicated
        # PATCH /api/settings/security endpoint (like mcp_api_key), never by the
        # general settings form. It MUST be preserved from current settings here
        # — rebuilding the model would otherwise reset an operator's public-only
        # choice back to the lan_friendly default on the next UI settings-save.
        ssrf_outbound_mode=current_settings.ssrf_outbound_mode,
        # ti939.4.2: the Event Sync team-alias dictionary is written ONLY
        # through the dedicated PUT /api/event-sync/team-aliases endpoint
        # (validated + journaled there), never by the general settings form.
        # It MUST be preserved from current settings here — rebuilding the
        # model would otherwise wipe the operator's dictionary on every
        # ordinary settings save.
        event_sync_team_aliases=current_settings.event_sync_team_aliases,
    )
    # bead zbnw7: the Database Cleanup age windows are preserve-on-omit; only
    # the Database Cleanup task editor sends them.
    for retention_field in (
        "m3u_snapshot_days",
        "m3u_change_log_days",
        "unique_client_connection_days",
    ):
        retention_value = getattr(request, retention_field)
        if retention_value is not None:
            form_values[retention_field] = retention_value
    new_settings = DispatcharrSettings(
        **_merge_onto_stored_settings(current_settings, form_values)
    )
    try:
        save_settings(new_settings)
    except MCPApiKeyStorageError as error:
        _raise_mcp_api_key_storage_503("settings save", error)
    clear_settings_cache()
    reset_client()

    # bd-snryv: does this save change anything get_client() would return
    # differently? Reuse dispatcharr_client._settings_hash() — the exact
    # function get_client() itself uses to decide whether to recreate the
    # client — instead of hand-rolling an equivalent field-by-field
    # comparison. This guarantees connection_changed tracks get_client()'s
    # own cache-invalidation decision exactly. Must run AFTER save_settings()
    # above: save_settings() mirrors a populated dispatcharr_api_key into the
    # legacy api_key field on new_settings in place, and that mirroring is
    # exactly what the next get_client() call will see, so hashing before the
    # mirror would compare against a new_settings.api_key that doesn't match
    # reality yet.
    connection_changed = _settings_hash(current_settings) != _settings_hash(new_settings)

    # reset_client() only swaps the get_client() singleton. The standing
    # BandwidthTracker / StreamProber (and the stream_probe /
    # failed_stream_reprobe / black_screen_scan task instances holding a
    # reference to the old prober) captured the OLD client at construction
    # time and never re-fetch get_client() themselves — so a Dispatcharr
    # credential change here left them permanently stuck on stale credentials
    # until an operator separately discovered and hit "restart services" (or
    # restarted the container). Rebuild + rewire them here, same as the
    # restart-services endpoint, whenever a connection-relevant field changed.
    #
    # This rebuild is fire-and-forget (asyncio.create_task, not awaited): the
    # rebuild does a real paginated Dispatcharr fetch
    # (BandwidthTracker._initialize_channel_maps(), up to 20 pages / 30s
    # httpx timeout each, no aggregate bound) plus an ffprobe availability
    # check (StreamProber.start()). Awaiting it inline would hang the
    # settings-save HTTP response for minutes against a slow/unreachable
    # Dispatcharr host during a credential rotation — the settings save
    # itself already succeeded above, so the caller shouldn't wait on it.
    # ``_rebuild_background_services_after_settings_change()`` wraps the call
    # so a failure (or an outcome the call reports as unsuccessful without
    # raising) is still logged — nothing else awaits this task to observe it.
    if connection_changed:
        asyncio.create_task(_rebuild_background_services_after_settings_change(new_settings))

    # If the Dispatcharr URL changed, invalidate all cached data from the old server
    server_changed = request.url != current_settings.url
    if server_changed:
        cache = get_cache()
        cache.clear()
        logger.info("[SETTINGS] Dispatcharr URL changed - cleared all cache entries")

        # Also clear all data tied to the old server
        from models import (
            ChannelWatchStats,
            HiddenChannelGroup, ChannelBandwidth, ChannelPopularityScore,
            UniqueClientConnection, SessionTelemetry, mark_dispatcharr_server_changed,
        )
        with get_session() as db:
            # M3U change history is kept (bead rcp3k): most URL changes reach
            # the same server. Each account's next capture checks by name
            # that it is the same account before diffing.
            baselines_flagged = mark_dispatcharr_server_changed(db)
            # Legacy aggregate (no longer written post bd-skqln.3 step (d))
            # — kept here so reset semantics still purge any pre-cutover rows.
            watch_stats_deleted = db.query(ChannelWatchStats).delete()
            hidden_groups_deleted = db.query(HiddenChannelGroup).delete()
            bandwidth_deleted = db.query(ChannelBandwidth).delete()
            popularity_deleted = db.query(ChannelPopularityScore).delete()
            connections_deleted = db.query(UniqueClientConnection).delete()
            telemetry_deleted = db.query(SessionTelemetry).delete()
            db.commit()
            logger.info(
                "[SETTINGS] Dispatcharr URL changed - cleared server-specific data: "
                "%s watch stats, %s hidden groups, "
                "%s bandwidth records, %s popularity scores, "
                "%s client connections, %s session_telemetry rows; "
                "kept M3U change history, %s accounts to confirm on their next capture",
                watch_stats_deleted, hidden_groups_deleted,
                bandwidth_deleted, popularity_deleted,
                connections_deleted, telemetry_deleted, baselines_flagged,
            )

    # Apply backend log level immediately
    if new_settings.backend_log_level != current_settings.backend_log_level:
        logger.info("[SETTINGS] Applying new backend log level: %s", new_settings.backend_log_level)
        set_log_level(new_settings.backend_log_level)

    applied_log_policy = get_persistent_log_policy()
    if applied_log_policy is None:
        restart_required = (
            new_settings.backend_log_file_max_bytes
            != current_settings.backend_log_file_max_bytes
            or new_settings.backend_log_file_backup_count
            != current_settings.backend_log_file_backup_count
        )
    else:
        restart_required = (
            new_settings.backend_log_file_max_bytes != applied_log_policy.max_bytes
            or new_settings.backend_log_file_backup_count
            != applied_log_policy.backup_count
        )

    # bd-dgs64 (GH #591): audit trail for the multi-provider auto-sync guard
    # opt-out. This is an install-wide duplicate-channel-risk toggle (see
    # _ADMIN_ONLY_SETTINGS_FIELDS above), so a value change is worth both a
    # log line (mirroring the backend_log_level pattern immediately above)
    # and a journal entry capturing before/after state (mirroring the
    # group-settings PATCH in routers/m3u.py's update_m3u_group_settings,
    # which journals before/after for auto-sync-related field changes). No
    # other field in this handler journals today, so this introduces the
    # "settings" journal category — category is a free-text String(20)
    # column (backend/models.py), not an enum, so a new value is safe.
    settings_journaled: list = []
    if new_settings.allow_multi_provider_auto_sync != current_settings.allow_multi_provider_auto_sync:
        logger.info(
            "[SETTINGS] allow_multi_provider_auto_sync changed: %s -> %s",
            current_settings.allow_multi_provider_auto_sync,
            new_settings.allow_multi_provider_auto_sync,
        )
        settings_journaled.append(journal.log_entry(
            category="settings",
            action_type="update",
            entity_name="allow_multi_provider_auto_sync",
            description=(
                "Multi-provider auto-sync guard opt-out changed: "
                f"{current_settings.allow_multi_provider_auto_sync} -> "
                f"{new_settings.allow_multi_provider_auto_sync}"
            ),
            before_value={"allow_multi_provider_auto_sync": current_settings.allow_multi_provider_auto_sync},
            after_value={"allow_multi_provider_auto_sync": new_settings.allow_multi_provider_auto_sync},
        ))

    # Bead b423d: every other admin-only setting that changed is journaled
    # too, in one entry per save. Credential and identity fields are recorded
    # only as changed; see _admin_settings_journal_values.
    admin_changes = _admin_settings_journal_values(current_settings, new_settings)
    if admin_changes:
        before_values, after_values = admin_changes
        changed_names = ", ".join(sorted(after_values))
        logger.info("[SETTINGS] Admin-only settings changed: %s", changed_names)
        settings_journaled.append(journal.log_entry(
            category="settings",
            action_type="update",
            entity_name="settings",
            description="Admin-only settings changed: " + changed_names,
            before_value=before_values,
            after_value=after_values,
        ))

    # Update prober's parallel probing settings without requiring restart
    if (new_settings.parallel_probing_enabled != current_settings.parallel_probing_enabled or
            new_settings.max_concurrent_probes != current_settings.max_concurrent_probes or
            new_settings.profile_distribution_strategy != current_settings.profile_distribution_strategy or
            new_settings.probe_capacity_wait_timeout != current_settings.probe_capacity_wait_timeout):
        prober = get_prober()
        if prober:
            prober.update_probing_settings(
                new_settings.parallel_probing_enabled,
                new_settings.max_concurrent_probes,
                new_settings.profile_distribution_strategy,
                new_settings.probe_capacity_wait_timeout,
            )
            logger.info("[SETTINGS] Updated prober parallel probing settings from settings")

    # Update prober's sort settings without requiring restart
    if (new_settings.stream_sort_priority != current_settings.stream_sort_priority or
            new_settings.stream_sort_enabled != current_settings.stream_sort_enabled or
            new_settings.stream_sort_strategy != current_settings.stream_sort_strategy or
            new_settings.stream_sort_point_rules != current_settings.stream_sort_point_rules or
            new_settings.stream_sort_tie_order != current_settings.stream_sort_tie_order or
            new_settings.m3u_account_priorities != current_settings.m3u_account_priorities or
            new_settings.failed_stream_sort_order != current_settings.failed_stream_sort_order or
            new_settings.deprioritize_low_bitrate != current_settings.deprioritize_low_bitrate or
            new_settings.deprioritize_unstable != current_settings.deprioritize_unstable or
            new_settings.deprioritize_stalled != current_settings.deprioritize_stalled or
            new_settings.deprioritize_black_screen != current_settings.deprioritize_black_screen or
            new_settings.deprioritize_low_fps != current_settings.deprioritize_low_fps):
        prober = get_prober()
        if prober:
            prober.update_sort_settings(
                new_settings.stream_sort_priority,
                new_settings.stream_sort_enabled,
                new_settings.m3u_account_priorities,
                failed_stream_sort_order=new_settings.failed_stream_sort_order,
                deprioritize_black_screen=new_settings.deprioritize_black_screen,
                deprioritize_low_fps=new_settings.deprioritize_low_fps,
                deprioritize_low_bitrate=new_settings.deprioritize_low_bitrate,
                deprioritize_unstable=new_settings.deprioritize_unstable,
                deprioritize_stalled=new_settings.deprioritize_stalled,
                stream_sort_strategy=new_settings.stream_sort_strategy,
                stream_sort_point_rules=stream_sort_point_rules_for_evaluator(new_settings),
                stream_sort_tie_order=new_settings.stream_sort_tie_order,
            )
            logger.info("[SETTINGS] Updated prober sort settings from settings")

    # Update prober's black screen detection settings without requiring restart
    if (new_settings.black_screen_detection_enabled != current_settings.black_screen_detection_enabled or
            new_settings.black_screen_sample_duration != current_settings.black_screen_sample_duration):
        prober = get_prober()
        if prober:
            prober.black_screen_detection_enabled = new_settings.black_screen_detection_enabled
            prober.black_screen_sample_duration = max(3, min(30, new_settings.black_screen_sample_duration))
            logger.info("[SETTINGS] Updated prober black screen settings: enabled=%s, duration=%ss",
                        new_settings.black_screen_detection_enabled, new_settings.black_screen_sample_duration)

    # Update prober's low FPS threshold without requiring restart
    if new_settings.low_fps_threshold != current_settings.low_fps_threshold:
        prober = get_prober()
        if prober:
            prober.low_fps_threshold = max(1, min(60, new_settings.low_fps_threshold))
            logger.info("[SETTINGS] Updated prober low FPS threshold: %s", prober.low_fps_threshold)

    # Update remaining prober settings without requiring restart
    if new_settings.low_bitrate_threshold != current_settings.low_bitrate_threshold:
        prober = get_prober()
        if prober:
            prober.low_bitrate_threshold = new_settings.low_bitrate_threshold

    playback_thresholds_changed = (
        new_settings.playback_reconnect_threshold != current_settings.playback_reconnect_threshold
        or new_settings.playback_start_failure_threshold != current_settings.playback_start_failure_threshold
    )
    if playback_thresholds_changed:
        prober = get_prober()
        if prober:
            prober.playback_reconnect_threshold = new_settings.playback_reconnect_threshold
            prober.playback_start_failure_threshold = new_settings.playback_start_failure_threshold

    prober = get_prober()
    if prober:
        changed = []
        if new_settings.auto_reorder_after_probe != current_settings.auto_reorder_after_probe:
            prober.auto_reorder_after_probe = new_settings.auto_reorder_after_probe
            changed.append(f"auto_reorder_after_probe={new_settings.auto_reorder_after_probe}")
        if new_settings.stream_probe_timeout != current_settings.stream_probe_timeout:
            prober.probe_timeout = new_settings.stream_probe_timeout
            changed.append(f"probe_timeout={new_settings.stream_probe_timeout}")
        if new_settings.use_resdet_for_resolution != current_settings.use_resdet_for_resolution:
            prober.use_resdet_for_resolution = new_settings.use_resdet_for_resolution
            changed.append(
                f"use_resdet_for_resolution={new_settings.use_resdet_for_resolution}"
            )
        if new_settings.bitrate_sample_duration != current_settings.bitrate_sample_duration:
            prober.bitrate_sample_duration = new_settings.bitrate_sample_duration
            changed.append(f"bitrate_sample_duration={new_settings.bitrate_sample_duration}")
        if new_settings.skip_recently_probed_hours != current_settings.skip_recently_probed_hours:
            prober.skip_recently_probed_hours = new_settings.skip_recently_probed_hours
            changed.append(f"skip_recently_probed_hours={new_settings.skip_recently_probed_hours}")
        if new_settings.refresh_m3us_before_probe != current_settings.refresh_m3us_before_probe:
            prober.refresh_m3us_before_probe = new_settings.refresh_m3us_before_probe
            changed.append(f"refresh_m3us_before_probe={new_settings.refresh_m3us_before_probe}")
        if new_settings.probe_retry_count != current_settings.probe_retry_count:
            prober.probe_retry_count = max(0, min(5, new_settings.probe_retry_count))
            changed.append(f"probe_retry_count={prober.probe_retry_count}")
        if new_settings.probe_retry_delay != current_settings.probe_retry_delay:
            prober.probe_retry_delay = max(1, min(30, new_settings.probe_retry_delay))
            changed.append(f"probe_retry_delay={prober.probe_retry_delay}")
        if new_settings.deprioritize_failed_streams != current_settings.deprioritize_failed_streams:
            prober.deprioritize_failed_streams = new_settings.deprioritize_failed_streams
            changed.append(f"deprioritize_failed_streams={new_settings.deprioritize_failed_streams}")
        if new_settings.deprioritize_black_screen != current_settings.deprioritize_black_screen:
            prober.deprioritize_black_screen = new_settings.deprioritize_black_screen
            changed.append(f"deprioritize_black_screen={new_settings.deprioritize_black_screen}")
        if new_settings.deprioritize_low_fps != current_settings.deprioritize_low_fps:
            prober.deprioritize_low_fps = new_settings.deprioritize_low_fps
            changed.append(f"deprioritize_low_fps={new_settings.deprioritize_low_fps}")
        if new_settings.stream_fetch_page_limit != current_settings.stream_fetch_page_limit:
            prober.stream_fetch_page_limit = new_settings.stream_fetch_page_limit
            changed.append(f"stream_fetch_page_limit={new_settings.stream_fetch_page_limit}")
        if changed:
            logger.info("[SETTINGS] Updated prober settings: %s", ", ".join(changed))
        if playback_thresholds_changed:
            # Last, and best-effort: the settings are already saved and the
            # live updates above applied. A failed pass is logged and repairs
            # itself the next time a prober starts or is created.
            prober.reclassify_unstable_best_effort()

    logger.info("[SETTINGS] Settings saved successfully - configured: %s, auth_changed: %s, server_changed: %s", new_settings.is_configured(), auth_changed, server_changed)
    return journal_residue.respond({
        "status": "saved",
        "configured": new_settings.is_configured(),
        "server_changed": server_changed,
        "restart_required": restart_required,
    }, settings_journaled, context="update settings", log_tag="SETTINGS")


@router.post("/test")
async def test_connection(
    request: TestConnectionRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connection to Dispatcharr with provided credentials.

    bead i4qrp: admin-gated, and the MCP service principal is refused. This
    endpoint carried NO route dependency while the sibling Emby / Plex /
    Jellyfin test endpoints carried ``RequireAdminIfEnabled``, so it was
    reachable by any authenticated caller including the static MCP key. The
    gate no-ops when ``require_auth`` is False or setup is incomplete, so the
    first-run configuration path is untouched (the only frontend callers are
    ``SettingsModal`` and the Settings tab, both post-authentication;
    ``SetupPage`` calls only ``completeSetup``).

    GH #754 / bead ``0yh70``: this endpoint used to carry its own inline
    scheme + netloc check and NO host policy at all, while POST /api/settings
    ran the full validator. Two consequences, both fixed by routing through
    the shared :func:`_sanitize_base_url`:

    * the reporter could prove ``http://localhost:9191`` worked here and then
      be refused permission to save it — a connection you can test but not
      store is its own defect, independent of the policy question;
    * it was an unguarded credential-carrying SSRF sink. It POSTs the
      operator-supplied username/password (or GETs with ``X-API-Key``) to any
      host the caller names, and echoes the upstream status back — a working
      internal port scanner that reached ``169.254.169.254`` while the
      equivalent Emby / Plex / Jellyfin endpoints were guarded.
    """
    import httpx

    from security.ssrf import SSRFError
    from security.stream_outbound import SSRFPinnedTransport

    logger.debug("[SETTINGS-TEST] POST /api/settings/test")
    # Scheme allowlist + netloc-only reconstruction + mode-aware host policy —
    # the SAME chokepoint the save path uses, so test and save agree.
    base_url, err = _sanitize_base_url(request.url)
    if err is not None or base_url is None:
        logger.info("[SETTINGS-TEST] Dispatcharr test rejected by SSRF guard: %s", err)
        return {"success": False, "message": err}
    parsed = urlparse(base_url)
    # bd-jmi1c (GH #273): accept either field name; canonical wins.
    api_key = request.dispatcharr_api_key or request.api_key
    if request.auth_method == "api_key" and not api_key:
        api_key, refusal = _stored_key_for_connection_test(request.url)
        if refusal is not None:
            return {"success": False, "message": refusal}

    async def _probe_version(access_token: Optional[str] = None) -> Any:
        """Best-effort read of Dispatcharr's version (ADR-014, bead ax0kf).

        Returns the reported ``version`` value, or ``None`` when it cannot be
        read. It feeds the untested-version notice and, since bead lkckr, the
        non-admin notice, which names what is missing for that version.

        Runs ONLY after the connection itself has been verified, against the
        same already-SSRF-sanitized ``base_url`` and with the credential the
        test just proved. It is advisory in the strongest sense: any failure —
        an older Dispatcharr with no ``/api/core/version/`` route, a timeout, an
        unparseable body — returns ``None`` and the connection test's own
        verdict is untouched. It must never be able to turn a working
        connection into a reported failure.

        The probe goes through :meth:`DispatcharrClient.get_version` rather than
        a hand-written URL literal (PR #773 review, W1): a URL written out here
        is a URL the ADR-014 contract sweep cannot see, which is precisely the
        class of bug this bead exists to close. The client is built from the
        CANDIDATE credentials on the request — the connection test runs before
        anything is saved, so the ``get_client()`` singleton would be
        authenticating as the *previous* configuration, or as nothing at all.

        **Password mode reuses the access token the login just issued and
        cannot issue a second one.** Dispatcharr rate-limits login at 3/min per
        IP (this endpoint has a dedicated 429 branch because that budget is
        tight), so an advisory able to re-authenticate could burn it and make
        the operator's NEXT real test fail. Two things enforce that, because
        pre-seeding alone did not: seeding ``access_token`` short-circuits
        ``_ensure_authenticated`` on the way in, and ``retry_on_401=False``
        forbids ``_request``'s 401 branch, which — with no refresh token
        seeded — would otherwise fall through to a full ``_login()``. With no
        token to reuse the probe is skipped entirely.

        EVERYTHING the probe does, construction included, happens inside the
        ``try``: a ``DispatcharrClient``/``DispatcharrSettings`` built in front
        of the guard could raise and turn a verified-successful connection into
        a reported failure (PR #773 review, N1).
        """
        if request.auth_method != "api_key" and not access_token:
            return None

        probe_client = None
        try:
            probe_client = DispatcharrClient(
                DispatcharrSettings(
                    url=base_url,
                    auth_method=request.auth_method,
                    username=request.username or "",
                    password=request.password or "",
                    dispatcharr_api_key=api_key or "",
                )
            )
            if access_token:
                probe_client.access_token = access_token
            payload = await probe_client.get_version(timeout=5.0, retry_on_401=False)
        except Exception as e:  # noqa: BLE001 — advisory must never propagate
            logger.debug(
                "[SETTINGS-TEST] Version probe skipped - %s - %s",
                parsed.hostname,
                type(e).__name__,
            )
            return None
        finally:
            if probe_client is not None:
                try:
                    await probe_client.close()
                except Exception:  # noqa: BLE001 — teardown must not fail the test
                    pass

        return payload.get("version") if isinstance(payload, dict) else None

    async def _current_user(access_token: Optional[str] = None) -> Any:
        """Best-effort read of ``/api/accounts/users/me/`` in password mode.

        Bead lkckr. API key mode already holds this body from the request that
        verified the key, so only password mode calls this. Same guarantees as
        ``_probe_version``: the issued token is reused, ``retry_on_401=False``
        means no second login, and any failure returns ``None``, which is
        silence. The body carries the user's ``api_key``: it is never logged.
        """
        if not access_token:
            return None

        probe_client = None
        try:
            probe_client = DispatcharrClient(
                DispatcharrSettings(
                    url=base_url,
                    auth_method=request.auth_method,
                    username=request.username or "",
                    password=request.password or "",
                    dispatcharr_api_key=api_key or "",
                )
            )
            probe_client.access_token = access_token
            return await probe_client.get_current_user(timeout=5.0, retry_on_401=False)
        except Exception as e:  # noqa: BLE001 - a check that cannot conclude stays silent
            logger.debug(
                "[SETTINGS-TEST] User level check skipped - %s - %s",
                parsed.hostname,
                type(e).__name__,
            )
            return None
        finally:
            if probe_client is not None:
                try:
                    await probe_client.close()
                except Exception:  # noqa: BLE001 - teardown must not fail the test
                    pass

    async def _live_status_warning(access_token: Optional[str] = None) -> Optional[str]:
        """Operator text when Dispatcharr's live status page is blocked, else None.

        Bead nz3y8: an authentication proxy can pass /api/* and still redirect
        /proxy/ts/status to a login page, which stops live stats and stream
        probing while every /api check passes. Same guarantees as
        ``_version_advisory``: it runs only after the connection is verified,
        with the candidate credentials, reuses the issued access token and
        never logs in again (``retry_on_401=False``), and only a permanent
        refusal (see ``classify_live_status_failure``) produces a notice. Any
        other failure, construction included, leaves the verdict untouched.
        """
        if request.auth_method != "api_key" and not access_token:
            return None

        probe_client = None
        try:
            probe_client = DispatcharrClient(
                DispatcharrSettings(
                    url=base_url,
                    auth_method=request.auth_method,
                    username=request.username or "",
                    password=request.password or "",
                    dispatcharr_api_key=api_key or "",
                )
            )
            if access_token:
                probe_client.access_token = access_token
            await probe_client.get_channel_stats(timeout=5.0, retry_on_401=False)
        except Exception as e:  # noqa: BLE001 - a check that cannot conclude stays silent
            blocked = classify_live_status_failure(e)
            if blocked is None:
                logger.debug(
                    "[SETTINGS-TEST] Live status check inconclusive - %s - %s",
                    parsed.hostname,
                    type(e).__name__,
                )
                return None
            logger.warning(
                "[SETTINGS-TEST] Live status page blocked - %s - HTTP %s (%s)",
                parsed.hostname,
                blocked.status_code,
                blocked.kind,
            )
            return blocked.detail
        finally:
            if probe_client is not None:
                try:
                    await probe_client.close()
                except Exception:  # noqa: BLE001 - teardown must not fail the test
                    pass
        return None

    async def _verified(access_token: Optional[str] = None, me: Any = None) -> dict:
        """The success verdict plus its non-blocking notices.

        ``me`` is the ``/api/accounts/users/me/`` body when API key mode
        already has it; password mode reads it with the issued token.
        """
        # Live status first: the version probe's request stays the last one.
        live_status = await _live_status_warning(access_token)
        if request.auth_method != "api_key":
            me = await _current_user(access_token)
        version = await _probe_version(access_token)
        result = {"success": True, "message": "Connection successful"}
        advisory = dispatcharr_version_advisory(version)
        if advisory:
            # Clamped: the value is upstream-controlled and must not be able to
            # forge a second log record or emit a multi-kilobyte line.
            logger.warning(
                "[SETTINGS-TEST] Untested Dispatcharr version - %s - reported: %s",
                parsed.hostname,
                clamp_dispatcharr_version(version),
            )
            result["warning"] = advisory
        if live_status:
            result["live_status_warning"] = live_status
        level_warning = dispatcharr_login_level_warning(me, version)
        if level_warning:
            # Host and level only: the username is part of the login and the
            # body also carries the user's API key.
            logger.warning(
                "[SETTINGS-TEST] Dispatcharr login is not an admin - %s - user_level %s",
                parsed.hostname,
                non_admin_user_level(me),
            )
            result["user_level_warning"] = level_warning
        return result

    try:
        # Bead 8mpbh: the check above lets a name that does not resolve
        # through, and the name is looked up again to connect, so this
        # connection is pinned to an address checked under the live mode.
        async with httpx.AsyncClient(
            timeout=10.0, transport=SSRFPinnedTransport(),
        ) as client:
            if request.auth_method == "api_key":
                # API key auth: probe /api/accounts/users/me/ with X-API-Key.
                # A 2xx means the key authenticates to an active user.
                # ``api_key`` is the typed key, or the stored one (bead 3if4m).
                target_url = f"{base_url}/api/accounts/users/me/"
                response = await client.get(
                    target_url,
                    headers={"X-API-Key": api_key},
                )
                if 200 <= response.status_code < 300:
                    logger.info("[SETTINGS-TEST] API key connection test successful - %s", parsed.hostname)
                    # The same body names the user and its level (bead lkckr).
                    try:
                        me = response.json()
                    except Exception:  # noqa: BLE001 - the level check is advisory only
                        me = None
                    return await _verified(me=me)
                if response.status_code == 401:
                    logger.warning("[SETTINGS-TEST] API key rejected - %s", parsed.hostname)
                    return {"success": False, "message": "Invalid API key"}
                if response.status_code == 403:
                    logger.warning("[SETTINGS-TEST] API key denied by network policy - %s", parsed.hostname)
                    return {"success": False, "message": "Dispatcharr rejected this server by network policy"}
                logger.warning("[SETTINGS-TEST] API key test failed - %s - status: %s", parsed.hostname, response.status_code)
                return {"success": False, "message": f"Authentication failed: {response.status_code}"}

            target_url = f"{base_url}/api/accounts/token/"
            response = await client.post(
                target_url,
                json={
                    "username": request.username,
                    "password": request.password,
                },
            )
            if response.status_code == 200:
                logger.info("[SETTINGS-TEST] Connection test successful - %s", parsed.hostname)
                # Reuse the access token the login just issued rather than
                # re-authenticating; Dispatcharr rate-limits login 3/min per IP.
                try:
                    access_token = response.json().get("access")
                except Exception:  # noqa: BLE001 — token body is advisory-only here
                    access_token = None
                if not isinstance(access_token, str) or not access_token:
                    access_token = None
                return await _verified(access_token)
            if response.status_code == 429:
                logger.warning("[SETTINGS-TEST] Login throttled by Dispatcharr - %s", parsed.hostname)
                return {
                    "success": False,
                    "message": "Dispatcharr is rate-limiting login (3/min per IP). Wait a minute or switch to API key auth.",
                }
            if response.status_code == 403:
                logger.warning("[SETTINGS-TEST] Login denied by network policy - %s", parsed.hostname)
                return {"success": False, "message": "Dispatcharr rejected this server by network policy"}
            logger.warning("[SETTINGS-TEST] Connection test failed - %s - status: %s", parsed.hostname, response.status_code)
            return {
                "success": False,
                "message": f"Authentication failed: {response.status_code}",
            }
    except SSRFError as e:
        logger.warning(
            "[SETTINGS-TEST] Connection test refused before connecting to %s: %s",
            parsed.hostname, redact_exception_text(e),
        )
        return {"success": False, "message": outbound_refusal_message("Dispatcharr", e)}
    except httpx.ConnectError as e:
        logger.error(
            "[SETTINGS-TEST] Connection test failed - could not connect to %s: %s",
            parsed.hostname, redact_exception_text(e),
        )
        return {"success": False, "message": "Could not connect to server"}
    except httpx.TimeoutException as e:
        logger.error(
            "[SETTINGS-TEST] Connection test failed - timeout connecting to %s: %s",
            parsed.hostname, redact_exception_text(e),
        )
        return {"success": False, "message": "Connection timed out"}
    except Exception as e:
        logger.error(
            "[SETTINGS-TEST] Connection test failed - unexpected error: %s", redact_exception(e)
        )
        return {"success": False, "message": "Unexpected error during connection test"}


@router.post("/test-smtp")
async def test_smtp_connection(
    request: SMTPTestRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test SMTP connection by sending a test email.

    bead i4qrp: admin-gated, MCP principal refused. This one falls back to the
    STORED SMTP user + password when the request omits them (bd-air4z), so an
    ungated caller could drive an authenticated send with credentials it never
    had to know.
    """
    import smtplib
    import ssl
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    from security.smtp_outbound import (
        SMTP_HOST_SUBJECT,
        SMTPCancelScope,
        close_smtp,
        open_smtp,
        run_smtp_in_thread,
        smtp_failure_log_text,
    )
    from security.smtp_outbound import log_refusal as log_smtp_refusal
    from security.ssrf import SSRFError, refusal_operator_text
    from security.stream_outbound import validate_outbound_host_target

    logger.debug("[SETTINGS-TEST] POST /api/settings/test-smtp - host=%s:%s", request.smtp_host, request.smtp_port)

    if not request.smtp_host:
        return {"success": False, "message": "SMTP host is required"}
    if not request.smtp_from_email:
        return {"success": False, "message": "From email is required"}
    if not request.to_email:
        return {"success": False, "message": "Test recipient email is required"}

    try:
        # Build test email
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "ECM SMTP Test - Connection Successful"
        msg["From"] = f"{request.smtp_from_name} <{request.smtp_from_email}>"
        msg["To"] = request.to_email

        plain_text = """This is a test email from Enhanced Channel Manager.

If you're reading this, your SMTP settings are configured correctly!

You can now use email features like M3U Digest reports.

- Enhanced Channel Manager"""

        html_text = """
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; padding: 20px;">
            <div style="max-width: 500px; margin: 0 auto; background: #f8f9fa; border-radius: 8px; padding: 20px;">
                <h2 style="color: #22C55E; margin-top: 0;">✅ SMTP Test Successful</h2>
                <p>This is a test email from Enhanced Channel Manager.</p>
                <p>If you're reading this, your SMTP settings are configured correctly!</p>
                <p>You can now use email features like M3U Digest reports.</p>
                <hr style="border: none; border-top: 1px solid #e9ecef; margin: 20px 0;">
                <p style="color: #666; font-size: 12px;">- Enhanced Channel Manager</p>
            </div>
        </body>
        </html>
        """

        msg.attach(MIMEText(plain_text, "plain"))
        msg.attach(MIMEText(html_text, "html"))

        # Resolve auth credentials with the same preserve-on-omit contract as
        # update_settings (see smtp_password handling above). The Settings UI
        # never re-sends the stored password — it's masked and cleared on load
        # ("Never load password from server" in SettingsTab) — so an empty
        # smtp_password in a test request means "use the saved one". Without
        # this fallback the test sends with no auth and Gmail rejects it with
        # 530 Authentication Required even though scheduled notifications, which
        # read the stored password directly, succeed (gh-380).
        #
        # Bead ivxuv: only for the stored host. A test of any other host with
        # the stored password would hand it to a host it was never entered for.
        stored_settings = get_settings()
        smtp_user = request.smtp_user or stored_settings.smtp_user
        if request.smtp_password:
            smtp_password = request.smtp_password
        elif not stored_settings.smtp_password:
            smtp_password = ""
        elif request.smtp_host == stored_settings.smtp_host and smtp_security_downgraded(
            _smtp_security_of(request), _smtp_security_of(stored_settings),
        ):
            # Bead sx6mj: the saved password was saved for an encrypted login.
            logger.info("[SETTINGS-TEST] SMTP test refused: password required to test with encryption off")
            return {
                "success": False,
                "message": (
                    "Enter the SMTP password to test with Security set to None. "
                    "The saved password is only sent over an encrypted connection."
                ),
            }
        elif request.smtp_host == stored_settings.smtp_host and smtp_port_changed(
            {"smtp_port": request.smtp_port}, {"smtp_port": stored_settings.smtp_port},
        ):
            # Bead sx6mj: another port on the saved host can be another service.
            logger.info("[SETTINGS-TEST] SMTP test refused: password required for a port other than the saved one")
            return {
                "success": False,
                "message": (
                    "Enter the SMTP password to test a port other than the saved one. "
                    "The saved password is only sent to the saved host and port."
                ),
            }
        elif request.smtp_host == stored_settings.smtp_host:
            smtp_password = stored_settings.smtp_password
        else:
            logger.info("[SETTINGS-TEST] SMTP test refused: password required for a host other than the saved one")
            return {
                "success": False,
                "message": (
                    "Enter the SMTP password to test a host other than the saved one. "
                    "The saved password is only sent to the saved host."
                ),
            }

        # Bead nnqqz: the outbound address policy, off the event loop, and the
        # connection goes to the address it checked. The refusal names no
        # host or address; the log has the detail.
        try:
            target = await validate_outbound_host_target(request.smtp_host, request.smtp_port)
        except SSRFError as exc:
            log_smtp_refusal("SMTP test host", exc)
            return {"success": False, "message": f"{refusal_operator_text(SMTP_HOST_SUBJECT, exc)}."}

        def deliver(scope: SMTPCancelScope) -> None:
            server = scope.attach(open_smtp(
                request.smtp_host, request.smtp_port,
                use_ssl=request.smtp_use_ssl, timeout=10, target=target,
            ))

            try:
                if request.smtp_use_tls and not request.smtp_use_ssl:
                    scope.checkpoint()
                    server.starttls(context=ssl.create_default_context())

                if smtp_user and smtp_password:
                    scope.checkpoint()
                    server.login(smtp_user, smtp_password)

                scope.checkpoint()
                server.sendmail(request.smtp_from_email, [request.to_email], msg.as_string())
            finally:
                close_smtp(server)

        # smtplib blocks for up to the timeout on a slow server; a worker
        # thread keeps the event loop serving requests (bead iuq84), and stops
        # if this request is cancelled (bead t68y7).
        await run_smtp_in_thread(deliver)
        # Bead v6i92: the recipient's address stays out of the log.
        logger.info("[SETTINGS-TEST] SMTP test email sent successfully")
        return {"success": True, "message": f"Test email sent to {request.to_email}"}

    # Bead v6i92: a server refusal is logged by its reply code only; its reply
    # text and the recipient address stay out of the log.
    except smtplib.SMTPAuthenticationError as e:
        logger.error(
            "[SETTINGS-TEST] SMTP test failed - authentication error: %s", smtp_failure_log_text(e)
        )
        return {"success": False, "message": "Authentication failed - check username and password"}
    except smtplib.SMTPConnectError as e:
        logger.error(
            "[SETTINGS-TEST] SMTP test failed - connection error: %s", smtp_failure_log_text(e)
        )
        return {"success": False, "message": f"Could not connect to {request.smtp_host}:{request.smtp_port}"}
    except smtplib.SMTPRecipientsRefused as e:
        logger.error(
            "[SETTINGS-TEST] SMTP test failed - recipient refused: %s", smtp_failure_log_text(e)
        )
        return {"success": False, "message": "Recipient email was refused by the server"}
    except TimeoutError:
        logger.error("[SETTINGS-TEST] SMTP test failed - timeout connecting to %s", request.smtp_host)
        return {"success": False, "message": f"Connection timed out to {request.smtp_host}:{request.smtp_port}"}
    except Exception as e:
        logger.error(
            "[SETTINGS-TEST] SMTP test failed - unexpected error: %s",
            smtp_failure_log_text(e) or redact_exception(e),
        )
        return {"success": False, "message": "Unexpected error during SMTP test"}


@router.post("/test-discord")
async def test_discord_webhook(
    request: DiscordTestRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test a Discord webhook URL by sending a test message.

    bead i4qrp: admin-gated, MCP principal refused. Since GH #1026 this tests
    the URL typed into the Alert Methods dialog before it is saved; a saved
    destination is tested by POST /api/alert-methods/{id}/test.
    """
    import aiohttp

    webhook_url = request.webhook_url
    logger.debug("[SETTINGS-TEST] POST /api/settings/test-discord")

    if not webhook_url:
        return {"success": False, "message": "Webhook URL is required"}

    # Validate URL format - accept discord.com, discordapp.com, and variants (canary, ptb)
    if not is_valid_discord_webhook(webhook_url):
        return {"success": False, "message": "Invalid Discord webhook URL format"}

    try:
        payload = {
            "content": (
                "**\u2713 ECM Discord Test**\n\n"
                "Your Discord webhook is configured correctly.\n"
                "You will receive notifications from Enhanced Channel Manager here."
            ),
            "username": "ECM Test",
            "allowed_mentions": no_mentions(),
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as response:
                if response.status == 204:
                    logger.info("[SETTINGS-TEST] Discord webhook test successful")
                    return {"success": True, "message": "Test message sent successfully"}
                if is_redirect_status(response.status):
                    refusal = redirect_refusal_message("Discord", response.status)
                    logger.warning("[SETTINGS-TEST] Discord test failed: %s", refusal)
                    return {"success": False, "message": refusal}
                elif response.status == 401:
                    return {"success": False, "message": "Invalid webhook - unauthorized"}
                elif response.status == 404:
                    return {"success": False, "message": "Webhook not found - may have been deleted"}
                elif response.status == 429:
                    return {"success": False, "message": "Rate limited - try again later"}
                else:
                    text = await response.text()
                    logger.error(
                        "[SETTINGS-TEST] Discord test failed: %s - %s",
                        response.status, discord_body_for_log(text, webhook_url),
                    )
                    return {"success": False, "message": f"Discord returned error: {response.status}"}

    except aiohttp.ClientError as e:
        logger.error(
            "[SETTINGS-TEST] Discord test failed - connection error: %s", redact_exception_text(e)
        )
        return {"success": False, "message": "Connection error during Discord test"}
    except Exception as e:
        logger.error(
            "[SETTINGS-TEST] Discord test failed - unexpected error: %s", redact_exception(e)
        )
        return {"success": False, "message": "Unexpected error during Discord test"}


@router.post("/test-telegram")
async def test_telegram_bot(
    request: TelegramTestRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test a Telegram bot token and chat id by sending a test message.

    bead i4qrp: admin-gated, MCP principal refused. Like
    ``test_discord_webhook``, this tests credentials typed into the Alert
    Methods dialog before they are saved (GH #1026).
    """
    import aiohttp

    bot_token = request.bot_token
    chat_id = request.chat_id
    logger.debug("[SETTINGS-TEST] POST /api/settings/test-telegram")

    # Validate bot token format to prevent SSRF via URL manipulation
    if not is_valid_telegram_bot_token(bot_token):
        return {"success": False, "message": TELEGRAM_BOT_TOKEN_ERROR}
    if not chat_id:
        return {"success": False, "message": "Chat ID is required"}

    try:
        # Telegram Bot API endpoint
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": (
                "✓ *ECM Telegram Test*\n\n"
                "Your Telegram bot is configured correctly\\.\n"
                "You will receive notifications from Enhanced Channel Manager here\\."
            ),
            "parse_mode": "MarkdownV2",
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as response:
                # Before the body is parsed: a decode error names the token URL.
                if is_redirect_status(response.status):
                    refusal = redirect_refusal_message("Telegram", response.status)
                    logger.warning("[SETTINGS-TEST] Telegram test failed: %s", refusal)
                    return {"success": False, "message": refusal}
                data = await response.json()

                if response.status == 200 and data.get("ok"):
                    logger.info("[SETTINGS-TEST] Telegram bot test successful")
                    return {"success": True, "message": "Test message sent successfully"}
                elif response.status == 401:
                    return {"success": False, "message": "Invalid bot token - unauthorized"}
                elif response.status == 400:
                    error_desc = data.get("description", "Unknown error")
                    if "chat not found" in error_desc.lower():
                        return {"success": False, "message": "Chat not found - check your chat ID"}
                    return {"success": False, "message": f"Bad request: {error_desc}"}
                elif response.status == 429:
                    return {"success": False, "message": "Rate limited - try again later"}
                else:
                    error_desc = data.get("description", f"Status {response.status}")
                    logger.error("[SETTINGS-TEST] Telegram test failed: %s", error_desc)
                    return {"success": False, "message": f"Telegram returned error: {error_desc}"}

    except aiohttp.ClientError as e:
        logger.error(
            "[SETTINGS-TEST] Telegram test failed - connection error: %s", redact_exception_text(e)
        )
        return {"success": False, "message": "Connection error during Telegram test"}
    except Exception as e:
        logger.error(
            "[SETTINGS-TEST] Telegram test failed - unexpected error: %s", redact_exception(e)
        )
        return {"success": False, "message": "Unexpected error during Telegram test"}


def _host_denied_by_outbound_policy(
    url: str, credential: str = "", mode: Any = None,
) -> Optional[str]:
    """Mode-aware host policy for an operator-supplied base URL.

    GH #754 / bead ``0yh70``. This replaces the hardcoded, non-mode-aware
    loopback + link-local denylist that ``_sanitize_base_url`` used to carry
    (bd-fbc50). That denylist pre-empted the canonical validator: it rejected
    loopback unconditionally, so ``ssrf_outbound_mode`` — which ships as
    ``lan_friendly`` and explicitly permits loopback + RFC1918 + RFC 6598 per ADR-012 D4 —
    could never be honoured. A user running Dispatcharr behind a shared gluetun
    network (``http://localhost:9191`` is the only address that reaches it) had
    a working, testable connection that the save path refused to store.

    Policy now comes from ONE place, ``security.ssrf.validate_outbound_url``
    under the persisted mode:

    * always-on denylist (link-local / IMDS, IPv6 metadata included / multicast /
      ``0.0.0.0/8``) — rejected in BOTH modes, no opt-out;
    * wizard-toggled band (RFC1918 + RFC 6598 shared space + loopback + IPv6
      ULA, bead m1s9w) — allowed under
      ``lan_friendly``, rejected under ``public_only``;
    * every A/AAAA record is checked and ANY denied record rejects the whole
      URL (the DNS-rebinding mitigation, threat model §9.4 item 3).

    One deliberate adaptation for the settings surface: the chokepoint fails
    CLOSED on DNS resolution failure, which is right for the connect path but
    wrong here. A legitimate LAN media server that is simply powered off right
    now would become both un-testable and un-saveable, and an unrelated
    preference edit could be blocked by it. So a host that cannot be RESOLVED
    is NOT a policy denial here. A host that positively resolves to (or
    literally is) a denied address still fails here.

    This check is not the last gate, and a pass here is no promise about
    later answers. The Emby, Plex and Jellyfin clients connect through
    ``security.stream_outbound.SSRFPinnedTransport`` (bead cl8z5): every
    request resolves the name once under the live mode, checks every record,
    connects to the checked address and fails closed on a lookup error. That
    covers a name that did not resolve here and a name that resolves to a
    denied address later (DNS rebinding). The Dispatcharr client, its Test
    Connection, the Dispatcharr login provider and the ``channel_stats``
    WebSocket re-check the same way (bead 8mpbh).

    Args:
        url: an already scheme-checked base URL (scheme + netloc).
        credential: a secret to scrub from the diagnostic log line.
        mode: the :class:`security.ssrf.SSRFMode` to apply; ``None`` means the
            persisted one. A settings restore passes the mode it leaves in
            place (bead 1pqgo), which the settings store does not hold yet.

    Returns:
        ``None`` when the host is permitted, else a fixed public explanation.
        Detailed diagnostics stay in redacted server logs (m8dvz route tests).
    """
    from security.ssrf import DNSResolutionError, SSRFError, get_ssrf_mode, validate_outbound_url

    try:
        validate_outbound_url(url, get_ssrf_mode() if mode is None else mode)
    except SSRFError as exc:
        message = str(exc)
        if isinstance(exc, DNSResolutionError):
            logger.info(
                "[SETTINGS] Outbound host did not resolve; not treating as a "
                "policy denial (the clients re-check before each connect): %s",
                redact_media_diagnostic(message, credential),
            )
            return None
        logger.info(
            "[SETTINGS] Outbound host denied: %s",
            redact_media_diagnostic(message, credential),
        )
        return "destination is not permitted by the outbound policy"
    return None


def _base_url_syntax(raw_url: str) -> tuple[Optional[str], Optional[str]]:
    """Steps 1-3 of :func:`_sanitize_base_url`: the syntax checks and the
    netloc-only reconstruction, with no host policy and no DNS.

    ``frontend/src/utils/outboundBaseUrl.ts`` ports this so the Settings page
    asks for a media server's key only when the save would see a new base URL
    (bead ivxuv). Both are held to ``frontend/src/utils/outboundBaseUrlVectors.json``.
    """
    if not raw_url:
        return None, "Base URL is required"
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return None, "Invalid base URL — could not parse"
    if parsed.scheme.lower() not in ("http", "https"):
        return None, "Invalid URL scheme — must be http or https"
    if not parsed.hostname:
        return None, "Invalid base URL — no hostname provided"
    try:
        # Access validates numeric/range constraints without returning parser
        # exception text, which can contain caller-supplied port contents.
        parsed.port
    except ValueError:
        return None, "Invalid base URL — invalid port"
    # Reconstruct from (scheme, netloc, path='', params='', query='',
    # fragment=''). netloc carries hostname + optional port + optional
    # userinfo — the operator's port stays attached, but everything past
    # the authority is dropped. The policy check runs on the RECONSTRUCTED
    # URL so it never sees an attacker-embedded path.
    return urlunparse((parsed.scheme, parsed.netloc, "", "", "", "")), None


def _sanitize_base_url(
    raw_url: str, credential: str = "", mode: Any = None,
) -> tuple[Optional[str], Optional[str]]:
    """Sanitize + policy-check an operator-supplied outbound base URL.

    SSRF mitigation (security finding SEC-2 — bd-r5f0c.4 backfill, host policy
    added in bd-fbc50, re-pointed at the canonical mode-aware chokepoint by
    GH #754 / bead ``0yh70``). This is the single entry edge for every
    operator-typed base URL: the Dispatcharr / Emby / Plex / Jellyfin
    test-connection endpoints AND :func:`_validate_outbound_base_url_on_save`
    all route through it, so what an operator can prove works is exactly what
    they are allowed to store.

    1. Reject any scheme outside {http, https}. ``file://`` /
       ``gopher://`` / ``ftp://`` / etc. let an attacker pivot the
       proxy-server request through unintended protocols (file
       exfiltration, internal protocol smuggling).
    2. Reject when no hostname is present — without a hostname the
       client would either bind to a default loopback or raise late;
       fail-closed at the entry edge instead.
    3. Reconstruct the URL from scheme + netloc ONLY, stripping any
       path / params / query / fragment the operator typed (or an
       attacker tried to embed). The downstream client builds its own
       paths off the base URL — preserving the operator's path would
       let a crafted ``http://attacker.com/legit/path?bypass`` survive
       to the HTTP probe.
    4. Apply the mode-aware host policy via
       :func:`_host_denied_by_outbound_policy`. Loopback, RFC1918, RFC 6598
       shared space and IPv6 ULA follow ``ssrf_outbound_mode``; link-local /
       IMDS (the IPv6 metadata addresses inside ULA included) are denied in
       both modes.

    Returns:
        ``(sanitized_url, None)`` on success; ``(None, error_message)``
        on rejection. Callers route the error message into the
        ``{ok: False, error: <msg>}`` envelope so the UI surfaces an
        inline banner rather than a 500.
    """
    sanitized, err = _base_url_syntax(raw_url)
    if err is not None or sanitized is None:
        return None, err
    denial = _host_denied_by_outbound_policy(sanitized, credential, mode)
    if denial is not None:
        return None, f"Invalid host — {denial}"
    return sanitized, None


@router.post("/emby/test-connection")
async def test_emby_connection(
    request: EmbyTestConnectionRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connectivity to an Emby server using operator-supplied credentials.

    bead 9kwzp.7: the gate was ``RequireAdminIfEnabled``, which closes the
    non-admin half but NOT the MCP half — ``_build_mcp_service_principal``
    sets ``is_admin=True``, so the static MCP key reached this endpoint and
    could POST a caller-supplied api key to a caller-named host and read the
    verdict. Swapped to the human-admin outbound-test gate i4qrp introduced
    for the sibling ``/api/settings/test*`` endpoints.

    Wired into the Settings UI 'Test Connection' button (bd-8wc6q). The
    operator may be testing values BEFORE saving them, so this endpoint
    reads ``base_url`` + ``api_key`` from the request body — it does NOT
    read from saved settings. Admin-only because the operator is providing
    a secret on the wire (same posture as MCP key generation /
    backup-restore writes).

    Returns ``{ok: True}`` on success and ``{ok: False, error: <msg>}`` on
    any auth / network / non-2xx failure. The endpoint deliberately does
    NOT raise HTTPException on connection failure — the operator wants to
    SEE the error message inline in the UI, not get a generic 500.

    bd-r5f0c.4: SSRF mitigation via :func:`_sanitize_base_url`. Backfilled
    on this previously-unsafe endpoint at the same time the new Plex +
    Jellyfin endpoints landed with the helper from day one (security
    finding SEC-2).
    """
    logger.debug(
        "[SETTINGS-TEST] POST /api/settings/emby/test-connection - base_url=%s",
        media_server_origin(request.base_url),
    )
    base_url, err = _sanitize_base_url(request.base_url, request.api_key)
    if err is not None:
        logger.info("[SETTINGS-TEST] Emby test rejected by SSRF guard: %s", err)
        return {"ok": False, "error": err}
    client = EmbyClient(base_url, request.api_key)
    try:
        # Keep causes available for safe categories rather than a bare bool.
        await client.get_sessions()
    except Exception as exc:  # pylint: disable=broad-except
        return {"ok": False, "error": media_connection_error(exc, request.api_key, "Emby")}
    finally:
        # Release the underlying httpx connection pool so the per-request
        # client doesn't leak sockets.
        await client.close()
    # ``_sanitize_base_url`` keeps ``user:pass@``; the log drops it (f88y3.21).
    logger.info(
        "[SETTINGS-TEST] Emby connection test successful - base_url=%s",
        redact_url_credentials(base_url),
    )
    return {"ok": True}


@router.post("/plex/test-connection")
async def test_plex_connection(
    request: PlexTestConnectionRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connectivity to a Plex server using operator-supplied credentials.

    bead 9kwzp.7: same gate swap as :func:`test_emby_connection`, for the same
    reason — ``RequireAdminIfEnabled`` admitted the static MCP key.

    Wired into the Settings UI 'Test Connection' button (bd-r5f0c.4). Mirrors
    :func:`test_emby_connection` exactly — operator may be testing values
    BEFORE saving so request body credentials win over saved settings;
    admin-only; inline ``{ok: False, error: <msg>}`` on failure (never a 500).

    SSRF mitigation (security finding SEC-2): scheme allowlist
    (``http`` / ``https`` only) + netloc-only URL reconstruction via
    :func:`_sanitize_base_url`. ``file://`` / ``gopher://`` / paths /
    queries / fragments are rejected or stripped before the HTTP probe.
    """
    logger.debug(
        "[SETTINGS-TEST] POST /api/settings/plex/test-connection - base_url=%s",
        media_server_origin(request.base_url),
    )
    base_url, err = _sanitize_base_url(request.base_url, request.token)
    if err is not None:
        logger.info("[SETTINGS-TEST] Plex test rejected by SSRF guard: %s", err)
        return {"ok": False, "error": err}
    client = PlexClient(base_url, request.token)
    try:
        await client.get_sessions()
    except Exception as exc:  # pylint: disable=broad-except
        return {"ok": False, "error": media_connection_error(exc, request.token, "Plex")}
    finally:
        await client.close()
    logger.info(
        "[SETTINGS-TEST] Plex connection test successful - base_url=%s",
        redact_url_credentials(base_url),
    )
    return {"ok": True}


@router.post("/jellyfin/test-connection")
async def test_jellyfin_connection(
    request: JellyfinTestConnectionRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connectivity to a Jellyfin server using operator-supplied credentials.

    bead 9kwzp.7: same gate swap as :func:`test_emby_connection`, for the same
    reason — ``RequireAdminIfEnabled`` admitted the static MCP key.

    Wired into the Settings UI 'Test Connection' button (bd-r5f0c.4). Mirrors
    :func:`test_emby_connection` exactly — operator may be testing values
    BEFORE saving so request body credentials win over saved settings;
    admin-only; inline ``{ok: False, error: <msg>}`` on failure (never a 500).

    SSRF mitigation (security finding SEC-2): scheme allowlist
    (``http`` / ``https`` only) + netloc-only URL reconstruction via
    :func:`_sanitize_base_url`.
    """
    logger.debug(
        "[SETTINGS-TEST] POST /api/settings/jellyfin/test-connection - base_url=%s",
        media_server_origin(request.base_url),
    )
    base_url, err = _sanitize_base_url(request.base_url, request.api_key)
    if err is not None:
        logger.info("[SETTINGS-TEST] Jellyfin test rejected by SSRF guard: %s", err)
        return {"ok": False, "error": err}
    client = JellyfinClient(base_url, request.api_key)
    try:
        await client.get_sessions()
    except Exception as exc:  # pylint: disable=broad-except
        return {"ok": False, "error": media_connection_error(exc, request.api_key, "Jellyfin")}
    finally:
        await client.close()
    logger.info(
        "[SETTINGS-TEST] Jellyfin connection test successful - base_url=%s",
        redact_url_credentials(base_url),
    )
    return {"ok": True}


async def _rebuild_background_services_after_settings_change(settings: DispatcharrSettings) -> None:
    """Fire-and-forget wrapper around ``_restart_background_services()`` for
    ``update_settings()`` (bd-snryv).

    ``update_settings()`` schedules this via ``asyncio.create_task()`` rather
    than awaiting it, so nothing else observes an exception raised here or a
    ``{"success": False, ...}`` result returned without raising — both are
    logged here at WARNING so a failed rebuild is never silently mistaken for
    routine background-service maintenance.
    """
    try:
        restart_result = await _restart_background_services(settings)
        if restart_result.get("success"):
            logger.info(
                "[SETTINGS] Rebuilt background services after Dispatcharr connection change: %s",
                restart_result,
            )
        else:
            logger.warning(
                "[SETTINGS] Background service rebuild did not succeed after Dispatcharr connection change: %s",
                restart_result,
            )
    except Exception as e:
        logger.warning(
            "[SETTINGS] Failed to rebuild background services after Dispatcharr connection change: %s",
            redact_exception_text(e),
        )


async def _restart_background_services(settings: DispatcharrSettings) -> dict:
    """Stop and rebuild the BandwidthTracker / StreamProber singletons from the
    CURRENT ``get_client()``, rewire their notification callbacks, and
    reconnect the prober-dependent task instances (``stream_probe``,
    ``failed_stream_reprobe``, ``black_screen_scan``, ``playback_probe``) to
    the fresh prober.

    Extracted from ``restart_services()`` (bd-snryv) so ``update_settings()``
    can call the same rebuild-and-rewire logic automatically when a
    Dispatcharr connection-relevant field changes, instead of leaving the
    standing tracker/prober stuck on a stale client until an operator
    separately discovers and hits POST /api/settings/restart-services.

    Guarded by ``_rebuild_lock`` for the whole stop/construct/set/start
    sequence: two overlapping calls (the manual restart-services endpoint
    racing the automatic rebuild ``update_settings()`` now schedules, or two
    rapid settings saves) must not interleave, or whichever ``set_tracker()``/
    ``set_prober()`` call lands last wins and orphans the other call's live,
    running tracker/prober with no remaining reference able to stop it.
    """
    async with _rebuild_lock:
        # Stop existing tracker
        tracker = get_tracker()
        if tracker:
            await tracker.stop()
            logger.info("[SETTINGS] Stopped existing bandwidth tracker")

        # Stop existing stream prober. A rebuild used to only fire from a
        # deliberate manual "restart services" click; it now also fires
        # automatically from update_settings() on any connection-relevant
        # save, so a probe that happens to be running gets hard-cancelled
        # (StreamProber.stop() retires admission and cancels/joins all probe
        # owners, including single/pipeline work and admission waiters — pending
        # streams abandoned, not a graceful completion) without the operator
        # having asked for that. Make the interruption loud in the logs
        # since deferring the rebuild until the probe finishes would add
        # real complexity for a rare timing window.
        prober = get_prober()
        if prober:
            # ``is True`` (not a bare truthiness check) is deliberate: real
            # StreamProber always sets this to an actual Python bool, so the
            # stricter check is exactly as correct for production while not
            # spuriously firing against a bare Mock/AsyncMock test double in
            # unrelated tests, whose auto-vivified attribute access would
            # otherwise be truthy.
            if getattr(prober, "_probing_in_progress", False) is True:
                logger.warning(
                    "[SETTINGS] Rebuilding stream prober while a probe is actively "
                    "running - the in-progress probe is being hard-cancelled and its "
                    "pending results discarded."
                )
            await prober.stop()
            logger.info("[SETTINGS] Stopped existing stream prober")

        # bd-snryv: ChannelPipelineEngine has the identical stale-client bug —
        # it captures ``self.client`` once at construction and never re-fetches
        # get_client(). routers/channel_pipeline.py's _ensure_engine() only builds
        # a fresh engine when get_channel_pipeline_engine() returns None, so
        # clearing the singleton here is sufficient: the next _ensure_engine()
        # call naturally rebuilds it against the current (fresh) get_client().
        from channel_pipeline_engine import reset_channel_pipeline_engine
        reset_channel_pipeline_engine()

        # Start new tracker and prober with current settings
        if not settings.is_configured():
            # Retired probers refuse admission, but callers should see an
            # unavailable service rather than a truthy retired/stale singleton.
            set_tracker(None)
            set_prober(None)
            return {"success": False, "message": "Settings not configured"}

        try:
            # Restart bandwidth tracker
            new_tracker = BandwidthTracker(get_client(), poll_interval=settings.stats_poll_interval)
            set_tracker(new_tracker)
            await new_tracker.start()
            logger.info("[SETTINGS] Restarted bandwidth tracker with %ss poll interval, timezone: %s", settings.stats_poll_interval, settings.user_timezone or 'UTC')

            # Restart stream prober (scheduled probing is controlled by Task Engine)
            new_prober = StreamProber(
                get_client(),
                probe_timeout=settings.stream_probe_timeout,
                use_resdet_for_resolution=settings.use_resdet_for_resolution,
                user_timezone=settings.user_timezone,
                bitrate_sample_duration=settings.bitrate_sample_duration,
                parallel_probing_enabled=settings.parallel_probing_enabled,
                max_concurrent_probes=settings.max_concurrent_probes,
                probe_capacity_wait_timeout=settings.probe_capacity_wait_timeout,
                profile_distribution_strategy=settings.profile_distribution_strategy,
                skip_recently_probed_hours=settings.skip_recently_probed_hours,
                refresh_m3us_before_probe=settings.refresh_m3us_before_probe,
                auto_reorder_after_probe=settings.auto_reorder_after_probe,
                probe_retry_count=settings.probe_retry_count,
                probe_retry_delay=settings.probe_retry_delay,
                deprioritize_failed_streams=settings.deprioritize_failed_streams,
                deprioritize_black_screen=settings.deprioritize_black_screen,
                deprioritize_low_fps=settings.deprioritize_low_fps,
                deprioritize_low_bitrate=settings.deprioritize_low_bitrate,
                low_bitrate_threshold=settings.low_bitrate_threshold,
                deprioritize_unstable=settings.deprioritize_unstable,
                deprioritize_stalled=settings.deprioritize_stalled,
                playback_reconnect_threshold=settings.playback_reconnect_threshold,
                playback_start_failure_threshold=settings.playback_start_failure_threshold,
                black_screen_detection_enabled=settings.black_screen_detection_enabled,
                black_screen_sample_duration=settings.black_screen_sample_duration,
                low_fps_threshold=settings.low_fps_threshold,
                stream_sort_priority=settings.stream_sort_priority,
                stream_sort_enabled=settings.stream_sort_enabled,
                stream_fetch_page_limit=settings.stream_fetch_page_limit,
                m3u_account_priorities=settings.m3u_account_priorities,
                failed_stream_sort_order=settings.failed_stream_sort_order,
                stream_sort_strategy=settings.stream_sort_strategy,
                stream_sort_point_rules=stream_sort_point_rules_for_evaluator(settings),
                stream_sort_tie_order=settings.stream_sort_tie_order,
            )
            new_prober.set_notification_callbacks(
                create_callback=create_notification_internal,
                update_callback=update_notification_internal,
                delete_by_source_callback=delete_notifications_by_source_internal
            )
            logger.info("[SETTINGS] Notification callbacks configured for stream prober")
            set_prober(new_prober)

            # Connect the new prober to all prober-dependent tasks
            try:
                from task_registry import get_registry
                registry = get_registry()
                for tid in (
                    "stream_probe",
                    "epg_event_probe",
                    "failed_stream_reprobe",
                    "black_screen_scan",
                    "playback_probe",
                ):
                    task_instance = registry.get_task_instance(tid)
                    if task_instance:
                        task_instance.set_prober(new_prober)
                        logger.info("[SETTINGS] Connected new StreamProber to %s", tid)
            except Exception as e:
                logger.warning(
                    "[SETTINGS] Failed to connect prober to task: %s", redact_exception_text(e)
                )

            await new_prober.start()
            logger.info("[SETTINGS] Restarted stream prober with updated settings")

            return {"success": True, "message": "Services restarted with new settings"}
        except Exception as e:
            logger.error("[SETTINGS] Failed to restart services: %s", redact_exception(e))
            return {"success": False, "message": "Failed to restart services"}


@router.post("/restart-services")
async def restart_services(_admin=RequireAdminIfEnabled):
    """Restart background services (bandwidth tracker and stream prober) to apply new settings.

    bead 9kwzp.6: this carried no dependency at all, so any authenticated
    caller could churn the background services. It takes the PLAIN admin gate,
    not the outbound-test one, and the difference is deliberate.

    It is not a credential sink: it names no host, sends no secret and echoes
    no upstream status. It is also not destructive — it rebuilds the tracker
    and prober from ALREADY-SAVED settings, which is precisely the work
    :func:`update_settings` schedules for itself via
    ``_rebuild_background_services_after_settings_change`` on any
    connection-relevant change. So the MCP service principal, a legitimate
    admin automation surface for ordinary operational work, stays admitted;
    denying it here would also mean denying the same restart it can already
    trigger indirectly through a settings write. What was missing is the
    ordinary admin tier, and that is what this adds.
    """
    logger.debug("[SETTINGS] POST /api/settings/restart-services")
    settings = get_settings()
    return await _restart_background_services(settings)


@router.post("/reset-stats")
async def reset_stats(_admin=RequireHumanAdminForStatisticsReset):
    """Reset all channel/stream statistics. Human-admin only.

    bead 9kwzp.12: this carried NO dependency at all, so any authenticated
    non-admin could delete every row of seven statistics tables. The admin
    tier closes that half. ``RequireHumanAdminForStatisticsReset`` closes the
    other one, and does so DELIBERATELY differently from its sibling
    ``restart-services``: that endpoint kept admitting the MCP service
    principal because it rebuilds background services from already-saved
    settings, which is work a settings write schedules for itself. This one
    destroys the operator's watch, bandwidth, popularity, telemetry and
    client-connection history irreversibly — no compensating write, no
    rollback ledger, and no other route re-derives it. The MCP sidecar exposes
    no tool for it either. Note the gate no-ops while ``require_auth`` is
    false or setup is incomplete, so a first-run instance is unaffected.
    """
    logger.debug("[SETTINGS] POST /api/settings/reset-stats")
    from models import (
        HiddenChannelGroup,
        ChannelWatchStats,
        ChannelBandwidth,
        StreamStats,
        ChannelPopularityScore,
        SessionTelemetry,
        UniqueClientConnection,
    )

    try:
        with get_session() as db:
            hidden = db.query(HiddenChannelGroup).delete()
            # Legacy aggregate (no longer written post bd-skqln.3 step (d))
            # — still purged so any pre-cutover rows leave with the reset.
            watch = db.query(ChannelWatchStats).delete()
            bandwidth = db.query(ChannelBandwidth).delete()
            streams = db.query(StreamStats).delete()
            popularity = db.query(ChannelPopularityScore).delete()
            connections = db.query(UniqueClientConnection).delete()
            telemetry = db.query(SessionTelemetry).delete()
            db.commit()

            total = hidden + watch + bandwidth + streams + popularity + connections + telemetry
            logger.info(
                "[SETTINGS] Reset stats: %s hidden groups, %s watch stats, "
                "%s bandwidth, %s stream stats, %s popularity, "
                "%s client connections, %s session_telemetry rows",
                hidden, watch, bandwidth, streams, popularity,
                connections, telemetry,
            )

            return {
                "success": True,
                "message": f"Cleared {total} records",
                "details": {
                    "hidden_groups": hidden,
                    "watch_stats": watch,
                    "bandwidth_records": bandwidth,
                    "stream_stats": streams,
                    "popularity_scores": popularity,
                    "client_connections": connections,
                    "session_telemetry": telemetry,
                }
            }
    except Exception as e:
        logger.error("[SETTINGS] Failed to reset stats: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# ============================================================================
# MCP API Key Management
# ============================================================================

def _rotate_private_projection_or_503() -> None:
    """Rotate the private sidecar projection, or refuse with a named 503.

    …-04c0u.8: an unusable projection must not raise out of a request path.
    Unlike the liveness callers it must NOT degrade to a no-op — a rotation
    that silently did not rotate would leave the operator believing a
    superseded credential was dead — so this stays fail-loud, but as a
    diagnosable 503 naming the projection and the repair rather than an
    anonymous 500 with a stack trace. This fallible private step deliberately
    runs before the public authority transition: reversing them could disclose
    a new public key and then report failure while the private sidecar identity
    remained stale.

    Neither the log line nor the 503 body interpolates the resolved directory.
    It is derived from the ``MCP_SECRETS_DIR`` environment read, which makes it
    a CodeQL clear-text-logging finding (alert 1923,
    ``py/clear-text-logging-sensitive-data``), and the operator who configured
    that variable can act on its name and the filename just as well — which is
    what the message and the 503 detail both give them. ``str(OSError)`` ends
    with the path it failed on, so the exception is rendered by class and
    ``strerror`` rather than interpolated whole. Enforced by
    ``backend/tests/test_04c0u8_projection_paths_are_not_logged.py``.
    """
    try:
        rotate_mcp_service_credentials(MCP_SERVICE_FILE)
    except OSError as exc:
        logger.error(
            "[SETTINGS] MCP credential rotation failed: the directory named by "
            "MCP_SECRETS_DIR is not writable, so %s was not replaced (%s: %s)",
            MCP_SERVICE_FILENAME,
            type(exc).__name__,
            exc.strerror or "no error detail",
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "The MCP credential projection directory named by MCP_SECRETS_DIR "
                f"is not writable, so {MCP_SERVICE_FILENAME} — the private sidecar "
                "credentials — was not rotated. Repair the mount (chown it to the "
                "container's PUID/PGID) and retry."
            ),
        ) from exc


def _raise_mcp_api_key_storage_503(operation: str, error: Exception) -> None:
    logger.error(
        "[SETTINGS] MCP API key %s refused because authority storage is "
        "unavailable or untrusted (%s)",
        operation,
        type(error).__name__,
    )
    raise HTTPException(
        status_code=503,
        detail=mcp_api_key_storage_error_detail(operation),
    ) from error


@router.post("/mcp-api-key")
async def generate_mcp_api_key(_admin=RequireHumanAdminForServiceCredential):
    """Generate a new MCP API key (replaces any existing key).

    bead 9kwzp.8: this carried NO dependency at all. The key it mints is
    admin-equivalent — ``auth.dependencies._build_mcp_service_principal`` sets
    ``is_admin=True`` and the global ``auth_middleware`` accepts the static key
    instead of a JWT across the whole ``/api/`` surface — so any authenticated
    non-admin could mint itself admin. That is privilege escalation, and the
    admin tier is what closes it.

    The gate is the human-admin family, not the plain one, because the MCP
    principal reaching this route would be the bearer rotating its own
    credential: the minted key is disclosed only in this response body, so a
    holder of a leaked key could mint a successor that survives the operator's
    rotation. See ``RequireHumanAdminForServiceCredential`` for the full
    reasoning and why it is a sibling of the outbound-test gate rather than a
    reuse of it.

    bead jy006: this gate is one of the three that ENFORCE EVEN WHEN
    ``require_auth`` IS FALSE, once the instance has an operator identity.
    Minting a persistent admin-equivalent bearer credential is not something an
    anonymous LAN caller may do on an auth-disabled instance, because the key
    outlives the mode: it keeps working after the operator turns authentication
    back on. An instance with no operator identity at all still reaches this
    handler anonymously, so a headless auth-disabled deployment can still
    configure its own sidecar.
    """
    _rotate_private_projection_or_503()
    try:
        key = rotate_public_mcp_api_key()
    except MCPApiKeyDurabilityIndeterminate as error:
        logger.error(
            "[SETTINGS] MCP API key rotation is active but crash durability "
            "is indeterminate"
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "mcp_api_key_durability_indeterminate",
                "message": (
                    "The new MCP API key is active now, but crash durability is "
                    "indeterminate. Repair storage and retry rotation."
                ),
                "operation": "rotation",
                "authority_active": True,
                "crash_durability": "indeterminate",
                "retry_after_storage_repair": True,
                "mcp_api_key": error.active_key,
            },
        ) from error
    except MCPApiKeyStorageError as error:
        _raise_mcp_api_key_storage_503("rotation", error)
    logger.info("[SETTINGS] MCP API key generated")
    return {"mcp_api_key": key}


class MCPApiKeyRevokeRequest(BaseModel):
    """Body of ``DELETE /api/settings/mcp-api-key`` (bead 04c0u.12.1).

    ``confirm`` must equal ``REVOKE MCP KEY``. The body itself is optional at
    the schema level so a missing one reaches the handler and gets the same
    operator-facing 400 as a wrong phrase, rather than a bare 422.
    """

    confirm: Optional[str] = None


@router.delete("/mcp-api-key")
async def revoke_mcp_api_key(
    request: Optional[MCPApiKeyRevokeRequest] = None,
    _admin=RequireHumanAdminForServiceCredential,
):
    """Revoke the current MCP API key.

    bead 9kwzp.8, the mirror image of the generate half above: this carried no
    dependency either, so any authenticated non-admin could break every
    sidecar integration on the instance with one call. The MCP principal is
    refused for the same credential-lifecycle reason — revoking the key it
    authenticates with is a self-inflicted outage with no operator in the loop.

    bead jy006 applies to this half too, for the destructive rather than the
    escalation reason: an anonymous caller on an auth-disabled instance that
    has an operator identity may not end every sidecar integration on it. See
    the generate half above for the identity carve-out that keeps a headless
    deployment reachable.

    bead 04c0u.12.1: the request body must carry ``confirm`` equal to
    ``REVOKE MCP KEY``, the phrase the Settings dialog asks the operator to
    type. It is checked after the admin gate and before anything is touched,
    the private projection included. Policy: rotation (POST above) needs no
    confirmation.
    """
    require_typed_confirmation(
        request.confirm if request is not None else None,
        REVOKE_MCP_KEY_CONFIRMATION,
        "revoke the MCP API key",
    )
    _rotate_private_projection_or_503()
    try:
        revoke_public_mcp_api_key()
    except MCPApiKeyDurabilityIndeterminate as error:
        logger.error(
            "[SETTINGS] MCP API key revocation is active but crash durability "
            "is indeterminate"
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "mcp_api_key_durability_indeterminate",
                "message": (
                    "MCP API key revocation is active now, but a host crash may "
                    "restore the previous key. Repair storage and retry revocation."
                ),
                "operation": "revocation",
                "authority_active": True,
                "revoked": True,
                "crash_durability": "indeterminate",
                "retry_after_storage_repair": True,
            },
        ) from error
    except MCPApiKeyStorageError as error:
        _raise_mcp_api_key_storage_503("revocation", error)
    logger.info("[SETTINGS] MCP API key revoked")
    return {"status": "revoked"}


def _join_names(names: list[str]) -> str:
    """``A``, ``A and B``, ``A, B and C``."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


async def _servers_cut_off_by_mode(settings, current, wanted) -> list[str]:
    """The configured servers ``wanted`` would refuse and ``current`` allows (bead 8mpbh).

    Every Dispatcharr connection (REST, login, live stats) and every Emby,
    Plex and Jellyfin request is checked against the live mode, so tightening
    it can cut ECM off from a server it uses, Dispatcharr login included. The
    Dispatcharr login provider uses the same saved Dispatcharr URL, so it has
    no address of its own to check. A disabled integration makes no
    connections and is not checked. The SMTP host counts too while email is
    configured (bead nnqqz): every send checks it against the live mode, and
    password reset needs it.

    A name that does not resolve now (in either mode) does not count: ECM
    cannot know what it will answer later, and the per-connection check
    refuses it then if it must. A server the current mode already refuses is
    not cut off by the change either.

    Returns:
        Display names, in a fixed order, of the servers that would be cut off.
    """
    from security.ssrf import DNSResolutionError, SSRFError
    from security.stream_outbound import validate_outbound_host_target, validate_outbound_target

    candidates = [("Dispatcharr", settings.url)]
    for name, enabled, url in (
        ("Emby", settings.emby_enabled, settings.emby_base_url),
        ("Plex", settings.plex_enabled, settings.plex_base_url),
        ("Jellyfin", settings.jellyfin_enabled, settings.jellyfin_base_url),
    ):
        if enabled and url:
            candidates.append((name, url))
    candidates = [(name, url) for name, url in candidates if url]
    # Bead nnqqz: the SMTP server, when email is configured. It carries
    # password reset, so cutting it off can leave a user with no way back in.
    smtp_configured = settings.is_smtp_configured()

    async def refused(url: str, mode) -> Optional[bool]:
        """True if ``mode`` refuses ``url``, False if it allows it, None if unknown.

        ``url`` is ``None`` for the SMTP host, checked as a host. The lookup
        is bounded (bead 2of26); one that times out is unknown.
        """
        try:
            if url is None:
                await validate_outbound_host_target(settings.smtp_host, 25, mode)
            else:
                await validate_outbound_target(url, mode)
        except DNSResolutionError:
            return None
        except SSRFError:
            return True
        return False

    async def is_cut_off(url: Optional[str]) -> bool:
        return await refused(url, wanted) is True and await refused(url, current) is False

    if smtp_configured:
        candidates.append(("the SMTP server", None))
    # Concurrently, so a slow resolver costs one lookup budget, not one per server.
    results = await asyncio.gather(*(is_cut_off(url) for _, url in candidates))
    cut_off = [name for (name, _), hit in zip(candidates, results) if hit]
    return cut_off


@router.patch("/security")
async def update_security_settings(
    request: SecuritySettingsRequest,
    _admin=RequireHumanAdminForOutboundPolicy,
):
    """Set the DBAS outbound-policy mode (LAN-friendly vs public-only).

    nngkg / bead 0i2vt.5. A focused, admin-gated write so the first-run wizard
    and the Settings > Security section persist the operator's choice without a
    full settings round-trip (mirrors the dedicated mcp-api-key endpoints). The
    mode is a closed enum; the always-on denylist enforced in
    ``security/ssrf.py`` is never operator-togglable (threat model §B6).

    bead 9kwzp.10 item 1: moved off the PLAIN admin tier, which ADMITS the MCP
    service principal (``_build_mcp_service_principal`` sets ``is_admin=True``).
    This is the only field-specific writer of ``ssrf_outbound_mode`` — the
    wholesale-config restore paths can persist the same field without any
    source-level assignment, and they are human-admin for that reason — and
    the mode decides which hosts every outbound path in ECM may reach. Leaving
    it writable by the principal that beads i4qrp / 9kwzp.6 / 9kwzp.7 refused
    on the outbound sinks made that control partial: the principal could not
    drive the probe but could move the fence it was measured against. The
    always-on half (link-local / IMDS / multicast) is
    unaffected either way. The gate no-ops while ``require_auth`` is false or
    setup is incomplete, so the first-run wizard still persists the choice.
    """
    from security.ssrf import SSRFMode

    try:
        mode = SSRFMode(request.ssrf_outbound_mode)
    except ValueError:
        valid = ", ".join(m.value for m in SSRFMode)
        raise HTTPException(
            status_code=400,
            detail=f"Invalid ssrf_outbound_mode {request.ssrf_outbound_mode!r} (expected one of: {valid})",
        )

    settings = get_settings()
    try:
        current = SSRFMode(settings.ssrf_outbound_mode)
    except ValueError:
        current = SSRFMode.LAN_FRIENDLY
    if mode is SSRFMode.PUBLIC_ONLY and current is not SSRFMode.PUBLIC_ONLY:
        # Bead 8mpbh: refuse a change that would cut ECM off from a server it
        # uses. A lookup failure does not block it (see the helper); it is not
        # mentioned in the answer either, because the connection that later
        # fails reports it, naming the server.
        cut_off = await _servers_cut_off_by_mode(settings, current, mode)
        if cut_off:
            plural = len(cut_off) > 1
            detail = (
                f"Public internet only would block ECM from reaching {_join_names(cut_off)}: "
                + ("their saved addresses are" if plural else "its saved address is")
                + " on your local network. Change "
                + ("those addresses" if plural else "that address")
                + " first."
            )
            logger.warning(
                "[SETTINGS] Outbound-policy change to %s refused: it would cut off %s",
                mode.value, ", ".join(cut_off),
            )
            raise HTTPException(status_code=400, detail=detail)
    settings.ssrf_outbound_mode = mode.value
    save_settings(settings)
    clear_settings_cache()
    logger.info("[SETTINGS] Outbound-policy mode set to %s", mode.value)
    return {"ssrf_outbound_mode": mode.value}


@router.get("/mcp-status")
async def get_mcp_status():
    """Check MCP server health by calling its /health endpoint.

    Resolves the MCP host from MCP_HOST (default 'ecm-mcp'), matching the
    canonical docker-compose.mcp.yml service name. Operators running both
    ECM and MCP under network_mode: host should set MCP_HOST=localhost.
    (bd-d2171)
    """
    import os
    import httpx

    mcp_host = os.environ.get("MCP_HOST", "ecm-mcp")
    mcp_port = os.environ.get("MCP_PORT", "6101")
    mcp_url = f"http://{mcp_host}:{mcp_port}/health"

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(mcp_url)
            r.raise_for_status()
            return {"reachable": True, **r.json()}
    except Exception as e:
        # CodeQL py/stack-trace-exposure (#1415, bd-m8i9q): log the full
        # exception (scrubbed, f88y3.15) for operator diagnosis but only
        # return the exception class to the client. ADR-005 disallows "won't
        # fix" dismissal. Trailing "return {'status': 'revoked'}" was
        # unreachable and removed (bd-kdsn3 py/unreachable-statement at
        # original L1058).
        logger.error("[SETTINGS] MCP health check failed: %s", redact_exception(e))
        return {"reachable": False, "error": type(e).__name__}
