"""The alert-methods restore importer: ECM's OWN Discord, Telegram, email and ntfy destinations.

#1027 review finding 3 (bead ``enhancedchannelmanager-8hatb``).

----------------------------------------------------------------------------
WHY THIS CATEGORY EXISTS
----------------------------------------------------------------------------
Since GH #1026 the shared Discord webhook and Telegram bot are ``alert_methods``
rows rather than ``settings.json`` fields. A DBAS artifact carried ECM's
settings (``ecm_settings``) but not this table (its ``journal.db`` copy is never
read by a DBAS restore), so a DBAS restore, or a migration to a new install
through an encrypted artifact, silently left every destination behind. The
builder now emits ``categories/alert_methods.yaml``
(``routers.backup._gather_alert_method_rows``) and this module applies it.

----------------------------------------------------------------------------
WHAT IT DOES
----------------------------------------------------------------------------
* **Matches by (method_type, name).** An archived destination with the same
  type and name as a local one UPDATES it (its config, enabled state, severity
  toggles and category filters); otherwise it is CREATED. Identical rows are a
  skip. Local destinations the archive does not name are LEFT ALONE: a DBAS
  restore merges into the destination, it does not wipe it (a trade-off;
  the legacy ZIP restore, which swaps the whole journal.db, is the
  replace-everything path).
* **Redaction, same policy as the ECM-settings category.** A STANDARD artifact
  carries ``***REDACTED***`` for every secret and identity key (and an ntfy
  topic); an encrypted credential-carrying artifact carries the values. A
  sentinel never overwrites a working value:

  - non-ntfy: a sentinel key is filled from the matched local row when it holds
    a real value there (exactly what the legacy ZIP restore's
    ``_merge_alert_method_creds_after_restore`` does by row id);
  - ntfy: the topic and token are reused only when the local row has the same
    server and either the same topic, or no token (the legacy rule: an ntfy
    destination's identity is never inferred from a name alone);
  - a config that is the sentinel AS A WHOLE (the producer could not parse it)
    keeps the matched non-ntfy local config.

  Whatever is still a sentinel is dropped and recorded as a credential
  re-entry action item (field NAMES only). If that leaves a required field
  empty, the destination is restored DISABLED so it never sends with half a
  config (a trade-off), except that a matched local destination
  which is itself complete is LEFT UNTOUCHED: a restore never makes a working
  destination worse (a trade-off).
* **Validated like an API write.** A complete config goes through the method
  class's ``validate_config`` (the Discord host allowlist, the Telegram token
  shape, the ntfy URL rules); a destination that fails it is not written and is
  reported as a failure. The exception is a webhook or ntfy destination the
  outbound address policy refuses, or whose host does not resolve (bead
  lbkez): that answer depends on this install's mode and network, not on the
  row, so the row is skipped (``SkipReason.DESTINATION_REFUSED``) with a note
  naming the method, and the rest of the restore goes ahead.
* After a real apply the alert manager reloads, which also registers the
  restored secrets with the log scrubber.

Not ledgered, not rolled back: the same contract as ``ecm_settings``.
Conventions: lazy ``%`` logging with a ``[DBAS-ALERT-METHODS]`` prefix; a
config VALUE is never logged.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from credential_sentinel import (
    credential_is_present,
    is_redaction_sentinel,
    merge_redacted_webhook_config,
)
from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    RestoreReport,
    SkipDetail,
    SkipReason,
)

logger = logging.getLogger(__name__)

_SEVERITY_FIELDS = ("notify_info", "notify_success", "notify_warning", "notify_error")
# Model defaults, used when an archived row omits a field.
_FIELD_DEFAULTS = {
    "enabled": True,
    "notify_info": False,
    "notify_success": True,
    "notify_warning": True,
    "notify_error": True,
}


def _method_classes() -> dict:
    """The shipped method classes by type (registered on import)."""
    import alert_methods
    import alert_methods_discord  # noqa: F401 -- registers the type
    import alert_methods_ntfy  # noqa: F401
    import alert_methods_smtp  # noqa: F401
    import alert_methods_telegram  # noqa: F401
    import alert_methods_webhook  # noqa: F401

    return dict(alert_methods._method_registry)


def _local_config(row) -> dict:
    try:
        config = json.loads(row.config) if row.config else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _merge_ntfy(archived: dict, local: dict) -> dict:
    """Reuse the local ntfy topic / token only on proven destination identity."""
    server = archived.get("server_url")
    local_server = local.get("server_url")
    same_server = (
        isinstance(server, str) and isinstance(local_server, str)
        and server.rstrip("/") == local_server.rstrip("/")
    )
    topic = archived.get("topic")
    local_topic = local.get("topic")
    local_token = local.get("access_token")
    if same_server and isinstance(local_topic, str) and local_topic:
        if not is_redaction_sentinel(topic) and topic == local_topic:
            if is_redaction_sentinel(archived.get("access_token")) and credential_is_present(local_token):
                archived["access_token"] = local_token
        elif is_redaction_sentinel(topic) and not credential_is_present(local_token):
            archived["topic"] = local_topic
    return archived


def _merge_config(method_type: str, archived: Any, local_row) -> dict:
    """Archived config with sentinels filled from the matched local row where allowed."""
    local = _local_config(local_row) if local_row is not None else {}
    same_type = local_row is not None and local_row.method_type == method_type
    if is_redaction_sentinel(archived):
        return dict(local) if same_type and method_type != "ntfy" else {}
    config = dict(archived) if isinstance(archived, dict) else {}
    if method_type == "webhook":
        # URL and header values only for the same destination; see
        # credential_sentinel.merge_redacted_webhook_config.
        merged, _unresolved = merge_redacted_webhook_config(config, local if same_type else None)
        return merged
    if not same_type:
        return config
    if method_type == "ntfy":
        return _merge_ntfy(config, local)
    for key, value in list(config.items()):
        if not (is_redaction_sentinel(value) and credential_is_present(local.get(key))):
            continue
        # Security review F2: a secret is half of a destination. Fill it from
        # the local row only when the other half the archive names is that
        # same destination (redacted too, or equal), so a crafted artifact
        # cannot pair this instance's bot token with another chat, or this
        # instance's chat with another bot.
        partners = _PAIRED_KEYS.get(method_type, {}).get(key, ())
        if all(
            is_redaction_sentinel(config.get(partner))
            or _same_value(config.get(partner), local.get(partner))
            for partner in partners
        ):
            config[key] = local[key]
    return config


# Config keys that only mean something together, per type: a key's sentinel is
# filled from the local row only when each partner in the archive is redacted
# or equal to the local one. Both directions, so neither half can be re-aimed.
_PAIRED_KEYS: dict[str, dict[str, tuple[str, ...]]] = {
    "telegram": {"bot_token": ("chat_id",), "chat_id": ("bot_token",)},
    "smtp": {"password": ("username",), "username": ("password",)},
}


def _same_value(archived: Any, local: Any) -> bool:
    """Equal as text: a chat id may be stored as a number on one side."""
    return archived is not None and local is not None and str(archived) == str(local)


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _validate_alert_sources(sources: Optional[dict]) -> Optional[str]:
    """The API's own alert_sources validator (routers.alert_methods)."""
    from routers.alert_methods import validate_alert_sources

    return validate_alert_sources(sources)


def _parsed_sources(text: Optional[str]) -> Any:
    try:
        return json.loads(text) if text else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return text


def _alert_sources_text(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        return json.dumps(value)
    return None


async def import_alert_methods(
    *,
    archive_rows: list,
    selected: bool,
    report: RestoreReport,
    is_dry_run: bool = False,
) -> int:
    """Restore ECM's alert methods from the artifact's ``alert_methods`` rows.

    Args:
        archive_rows: The decoded ``alert_methods`` records.
        selected: The per-category opt-in flag. ``False`` -> nothing is written.
        report: The shared :class:`RestoreReport`; results land in
            ``EntityType.ALERT_METHOD``.
        is_dry_run: ``True`` -> nothing is written; only ``would_*`` counts.

    Returns:
        The number of alert methods created or updated (0 on a dry-run).
    """
    cat = report.category(EntityType.ALERT_METHOD)
    rows = [row for row in (archive_rows or []) if isinstance(row, dict)]
    if not rows:
        logger.info("[DBAS-ALERT-METHODS] Archive carries no alert methods; nothing to do.")
        return 0
    if not selected:
        for row in rows:
            _skip(cat, SkipReason.EXCLUDED_BY_OPERATOR, str(row.get("name") or "alert method"), is_dry_run)
        return 0

    from database import get_session
    from models import AlertMethod

    classes = _method_classes()
    session = get_session()
    applied = 0
    try:
        local_rows: dict[tuple, Any] = {}
        for local in session.query(AlertMethod).order_by(AlertMethod.id).all():
            local_rows.setdefault((local.method_type, local.name), local)

        for record in rows:
            method_type = record.get("method_type")
            name = record.get("name")
            label = "%s alert method '%s'" % (method_type, name)
            method_class = classes.get(method_type) if isinstance(method_type, str) else None
            if method_class is None or not isinstance(name, str) or not name.strip():
                _skip(cat, SkipReason.UNSUPPORTED_IN_THIS_VERSION, label, is_dry_run)
                continue

            # Security review F1: the same alert_sources check an API write
            # gets. A malformed filter section made the dispatcher's category
            # check raise for every alert.
            sources = record.get("alert_sources")
            sources_error = (
                "alert_sources must be an object"
                if sources is not None and not isinstance(sources, dict)
                else _validate_alert_sources(sources)
            )
            if sources_error:
                cat.failure_details.append(FailureDetail(
                    reason=FailureReason.VALIDATION_ERROR,
                    label=label,
                    message="The archived alert categories failed this build's validation: %s" % sources_error,
                ))
                if not is_dry_run:
                    cat.failed += 1
                continue

            local = local_rows.get((method_type, name))
            config = _merge_config(method_type, record.get("config"), local)
            unresolved = sorted(key for key, value in config.items() if is_redaction_sentinel(value))
            for key in unresolved:
                config.pop(key)
            # A webhook header the archive could not resolve is dropped and
            # reported by name; the destination is restored switched off, since
            # posting without the operator's auth header is half a config.
            header_gaps: list[str] = []
            if method_type == "webhook" and isinstance(config.get("headers"), dict):
                header_gaps = [
                    "headers.%s" % name for name, value in config["headers"].items()
                    if is_redaction_sentinel(value)
                ]
                config["headers"] = {
                    name: value for name, value in config["headers"].items()
                    if not is_redaction_sentinel(value)
                }
                unresolved = sorted(unresolved + header_gaps)
            if is_redaction_sentinel(record.get("config")) and not config:
                unresolved = list(method_class.required_config_fields)

            missing_required = [
                field for field in method_class.required_config_fields
                if not credential_is_present(config.get(field))
            ]
            if missing_required and local is not None and local.method_type == method_type and all(
                credential_is_present(_local_config(local).get(field))
                for field in method_class.required_config_fields
            ):
                # The archive cannot complete this destination (e.g. an
                # authenticated ntfy topic, whose identity a redacted archive
                # cannot prove), but the local row is complete. Never make a
                # working destination worse: leave it exactly as it is.
                _skip(cat, SkipReason.ALREADY_EXISTS_NAME_MATCH, label, is_dry_run)
                continue
            report.record_credential_reentry(
                EntityType.ALERT_METHOD, label, unresolved, method_type=method_type,
            )
            enabled = _as_bool(record.get("enabled"), _FIELD_DEFAULTS["enabled"])
            if missing_required:
                # A destination that cannot send is restored switched off, with
                # its filters intact, for the operator to complete.
                enabled = False
            else:
                refusal = _destination_refusal(method_class, config)
                if refusal is not None:
                    _skip(cat, SkipReason.DESTINATION_REFUSED, label, is_dry_run)
                    report.notes.append(_refused_note(method_class, name, refusal, is_dry_run))
                    logger.warning(
                        "[DBAS-ALERT-METHODS] %s not restored: its destination is refused (%s).",
                        label, type(refusal).__name__,
                    )
                    continue
                is_valid, error = method_class.validate_config(config)
                if not is_valid:
                    cat.failure_details.append(FailureDetail(
                        reason=FailureReason.VALIDATION_ERROR,
                        label=label,
                        message="The archived destination failed this build's validation: %s" % error,
                    ))
                    if not is_dry_run:
                        cat.failed += 1
                    continue
            if header_gaps:
                enabled = False

            values = {
                "enabled": enabled,
                "config": json.dumps(config),
                "alert_sources": _alert_sources_text(record.get("alert_sources")),
            }
            for field in _SEVERITY_FIELDS:
                values[field] = _as_bool(record.get(field), _FIELD_DEFAULTS[field])

            if local is not None:
                identical = (
                    _local_config(local) == config
                    and local.enabled == values["enabled"]
                    and _parsed_sources(local.alert_sources) == _parsed_sources(values["alert_sources"])
                    and all(getattr(local, field) == values[field] for field in _SEVERITY_FIELDS)
                )
                if identical:
                    _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, label, is_dry_run)
                    continue
                if is_dry_run:
                    cat.would_update += 1
                    continue
                for field, value in values.items():
                    setattr(local, field, value)
                cat.updated += 1
            else:
                if is_dry_run:
                    cat.would_create += 1
                    continue
                created = AlertMethod(name=name, method_type=method_type, **values)
                session.add(created)
                local_rows[(method_type, name)] = created
                cat.created += 1
            applied += 1

        if is_dry_run or not applied:
            return 0
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    logger.info("[DBAS-ALERT-METHODS] Restored %d alert method(s).", applied)
    try:
        import alert_methods

        alert_methods.get_alert_manager().load_methods()
    except Exception as e:  # noqa: BLE001 - the rows are written; the next start loads them
        logger.warning("[DBAS-ALERT-METHODS] Could not reload alert methods after restore: %s", type(e).__name__)
    return applied


def _destination_refusal(method_class, config: dict):
    """The outbound policy's refusal of a well-formed row's destination, or None.

    Bead lbkez. Only the webhook and ntfy methods check a destination against
    the outbound address policy (``destination_refusal``). That answer depends
    on this install's mode and network, not on the row, so a refused row is
    skipped. A row that fails ``check_shape`` is malformed on any install: it
    returns None here, and ``validate_config`` reports it as a failure.
    """
    destination_refusal = getattr(method_class, "destination_refusal", None)
    if destination_refusal is None:
        return None
    shape_ok, _ = method_class.check_shape(config)
    if not shape_ok:
        return None
    return destination_refusal(config)


def _refused_note(method_class, name: str, refusal, is_dry_run: bool) -> str:
    """The operator note for a skipped alert method; never the host or address."""
    from security.ssrf import DNSResolutionError

    method_type = method_class.method_type
    noun = getattr(method_class, "destination_noun", "destination")
    reason = (
        "its %s host could not be resolved" % noun
        if isinstance(refusal, DNSResolutionError)
        else "its %s URL is refused by the outbound address policy" % noun
    )
    return (
        "The %s alert method '%s' %s restored: %s. Add it again under Settings > "
        "Notification Settings > Alert Methods once that address is allowed."
        % (method_type, name, "would not be" if is_dry_run else "was not", reason)
    )


def _skip(cat, reason: SkipReason, label: str, is_dry_run: bool) -> None:
    """Record a skip in both the count and the reasoned detail list."""
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(SkipDetail(reason=reason, label=label))
