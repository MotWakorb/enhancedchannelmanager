"""The ECM-settings restore importer — ECM's OWN ``settings.json``.

Bead ``enhancedchannelmanager-dfkbn`` item 4.

----------------------------------------------------------------------------
WHAT WENT MISSING AND WHY
----------------------------------------------------------------------------

The drill (run 2026-08-04-run1) set two non-default ECM settings through the
Settings UI, backed up, wiped, and restored::

    user_timezone:        'America/Chicago'  ->  ''   (default)
    stats_poll_interval:  37                 ->  10   (default)

The restore report showed ``settings updated=7`` — which is why this reads as a
paradox until you know that category is
:data:`~dbas.restore_contracts.EntityType.SETTINGS`, DISPATCHARR's core-settings
namespace (``dbas.importers.settings_agents``). ECM's own settings are a
different thing entirely: the artifact builder DOES emit them
(``categories/settings.yaml``, via ``routers.backup._gather_settings``), but
``dbas.restore_artifact._SECTION_TO_ENTITY`` had no row for the section, so the
decoder dropped the whole blob on the floor and no importer ever existed. The
settings were not mis-applied; they were never read.

This module is the missing importer, and
:data:`~dbas.restore_contracts.EntityType.ECM_SETTINGS` is the category that
distinguishes it from Dispatcharr's.

----------------------------------------------------------------------------
WHAT IT WILL NOT WRITE (and why each exclusion is not optional)
----------------------------------------------------------------------------

1. **The live Dispatcharr connection** (:data:`CONNECTION_KEYS`). The restore is
   RUNNING against that connection: the orchestrator holds an authenticated
   client, the deferred phase is about to trigger an M3U refresh through it, and
   the placeholder rebind after that reads streams back over it. Repointing
   ``url`` / ``auth_method`` / ``username`` / ``password`` /
   ``dispatcharr_api_key`` mid-run would break the run that is applying them, and
   on a migrate-to-a-new-install restore it would overwrite the connection the
   operator just configured with the dead one from the old host. The operator
   sets this during setup; the archive does not get to move it.

2. **A redaction sentinel.** A STANDARD (redact-by-default) artifact carries
   ``***REDACTED***`` in place of every credential-class value. Writing that
   through would replace a WORKING secret with a placeholder that authenticates
   nowhere — strictly worse than leaving the value alone. Sentinel-valued keys
   are skipped and reported as a credential-re-entry action item, reusing the
   ``…-6pilh`` machinery (:func:`credential_sentinel.strip_redaction_sentinels`).

3. **Keys this build does not have.** An archive from a newer ECM can carry a
   setting this version's model does not define. It is dropped with a note
   rather than failing the category — an unknown key is a version difference,
   not a corrupt archive.

4. **Internal bookkeeping** (:data:`INTERNAL_KEYS`) — one-time heal markers that
   describe what has run on THIS install, not operator intent.

5. **A timezone ECM would refuse on save** (bead hmdmc). An archived
   ``user_timezone`` that fails :func:`operator_time.is_accepted_timezone_name`
   is written as empty (UTC) with a report note, rather than shown in Settings
   as if set while rule windows read UTC days. The rest of the category still
   restores.

6. **A kept secret for a moved destination** (bead vbbhy). Exclusion 2 keeps
   the live secret when the archive redacts it, and a crafted archive can also
   leave the key out. When the same archive changes where that secret is sent
   (``smtp_host``, or the Emby, Plex or Jellyfin base URL), keeping it would
   hand it to the new host, so it is cleared instead. The comparison is the
   one ``POST /api/settings`` makes (``routers.settings.destination_changed``).
   The report carries a note naming the service and a credential re-entry row.
   An archived real secret is used as usual, and an unchanged destination
   keeps the live secret.

7. **An outbound URL the save would refuse** (bead 1pqgo). Each changed,
   non-empty Emby, Plex or Jellyfin base URL is checked as
   ``POST /api/settings`` checks it (``routers.settings._sanitize_base_url``:
   scheme, host policy, one DNS lookup), under the outbound mode in effect
   after the restore. A refused URL keeps the live URL and the live secret of
   that service, with a report note naming the service and the reason; an
   accepted one is written as the save writes it. ``ssrf_outbound_mode`` may
   be tightened by the archive, never loosened. Bead 38uza: the SMTP host is
   held back the same way, a refused address keeps its live login too (the
   SMTP username), and each setting held back that the archive would have
   changed is skipped with ``SkipReason.SERVER_ADDRESS_REFUSED`` rather than
   as identical.

----------------------------------------------------------------------------
NOT LEDGERED, NOT ROLLED BACK
----------------------------------------------------------------------------

A setting is config, not a created entity: there is nothing to compensate-delete,
so nothing is written to the :class:`~dbas.restore_contracts.RollbackLedger` and
results land as ``updated`` / ``skipped``, never ``created``. This mirrors
``dbas.importers.settings_agents`` exactly — including the consequence, which the
orchestrator already surfaces: applied settings are NOT undone by a rollback.

Conventions (``docs/style_guide.md`` / ``backend/CLAUDE.md``): ``snake_case``;
Google-style docstrings; lazy ``%`` logging with a ``[DBAS-ECM-SETTINGS]``
prefix; a setting VALUE is never logged (several are credentials).
"""

from __future__ import annotations

import logging

from config import get_settings, save_settings
from credential_sentinel import is_redaction_sentinel, settings_field_label
from notification_migration import LEGACY_NOTIFICATION_FIELDS
from operator_time import restored_timezone_note
from dbas.restore_contracts import (
    EntityType,
    RestoreReport,
    SkipDetail,
    SkipReason,
)

logger = logging.getLogger(__name__)

# The LIVE Dispatcharr connection — never restored from an archive. See the
# module docstring, exclusion 1: the restore is running THROUGH this connection.
# ``api_key`` is the legacy alias of ``dispatcharr_api_key`` (bd-jmi1c) and is
# excluded with it so a stale legacy value cannot be mirrored back in on save.
CONNECTION_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "auth_method",
        "username",
        "password",
        "dispatcharr_api_key",
        "api_key",
        "mcp_api_key",
    }
)

# Install-local bookkeeping — records what has already run on THIS install, not
# operator intent. Restoring one would re-arm or suppress a one-time heal.
INTERNAL_KEYS: frozenset[str] = frozenset({"league_delimiter_heal_applied"})

# Every key this importer refuses to write, for one reason or another.
EXCLUDED_KEYS: frozenset[str] = CONNECTION_KEYS | INTERNAL_KEYS

# Keys whose written value is the one the outbound check settles (bead 1pqgo):
# the media server base URLs, their secrets and the outbound-policy mode.
OUTBOUND_CHECKED_KEYS: frozenset[str] = frozenset(
    {
        "ssrf_outbound_mode",
        "emby_base_url", "emby_api_key",
        "plex_base_url", "plex_token",
        "jellyfin_base_url", "jellyfin_api_key",
    }
)


async def import_ecm_settings(
    *,
    archive_settings: dict,
    selected: bool,
    report: RestoreReport,
    is_dry_run: bool = False,
    archive_has_alert_methods: bool = True,
) -> int:
    """Restore ECM's own settings from the archive's ``settings`` blob.

    ``archive_has_alert_methods`` is False for an artifact produced before
    the alert-methods category existed (GH #1026). In such an artifact a
    redacted shared Discord / Telegram field is the backup's only trace of
    that destination, so when this instance has no destination of that type
    a note asks the operator to add it again (security review F6, the same
    notice the legacy ZIP restore gives).

    Applies every archived key that (a) exists on this build's settings model,
    (b) is not excluded (:data:`EXCLUDED_KEYS`), (c) is not a redaction sentinel,
    and (d) actually DIFFERS from the current value, once a refused
    ``user_timezone`` is replaced by empty (:func:`_restorable_user_timezone`).
    An identical value is a skip, so the ``updated`` count means "settings this
    restore changed", not "settings this restore looked at".

    The whole blob is written in ONE ``save_settings`` call at the end: a
    partially-written ``settings.json`` is the one state that would be worse than
    not restoring at all.

    Args:
        archive_settings: The ``settings`` mapping decoded from the artifact.
        selected: The per-category opt-in flag. ``False`` -> nothing is written.
        report: The shared :class:`RestoreReport`; results land in the
            ``EntityType.ECM_SETTINGS`` category, and any sentinel-valued
            credential is recorded as a re-entry action item.
        is_dry_run: ``True`` -> nothing is written; the importer only reports
            ``would_update`` / ``would_skip``.

    Returns:
        The number of settings applied (0 on a dry-run).
    """
    cat = report.category(EntityType.ECM_SETTINGS)

    if not isinstance(archive_settings, dict) or not archive_settings:
        logger.info("[DBAS-ECM-SETTINGS] Archive carries no ECM settings; nothing to do.")
        return 0

    # OPT-IN. Off unless the operator selected the ECM-settings category.
    if not selected:
        logger.info("[DBAS-ECM-SETTINGS] Category not selected; skipping ECM settings.")
        for key in archive_settings:
            _skip(cat, SkipReason.EXCLUDED_BY_OPERATOR, str(key), is_dry_run)
        return 0

    settings = get_settings()
    known_keys = set(type(settings).model_fields)

    to_apply: dict = {}
    redacted_fields: list[str] = []

    # Bead 1pqgo: the save's outbound checks, before anything else reads the
    # restored values (exclusion 7 in the module docstring).
    stored, restored, accepted = _restorable_values(settings, archive_settings, known_keys)
    outbound_refused, outbound_notes = _check_outbound(stored, restored, archive_settings, is_dry_run)
    report.notes.extend(outbound_notes)
    # Bead 38uza: every setting kept live for a refused address (the address,
    # its secrets and its login), never written from the archive.
    from routers.settings import restore_fields_held_for_refused

    held = {
        field for destination in outbound_refused
        for field in restore_fields_held_for_refused(destination)
    }
    # Bead vbbhy: a stored secret this restore would keep for a destination it
    # moves is cleared instead (exclusion 6 in the module docstring).
    from routers.settings import secrets_a_restore_moves

    moved_secrets = secrets_a_restore_moves(stored, restored, archive_settings)
    cleared = {field for _, fields, _ in moved_secrets for field in fields}

    for key, value in archive_settings.items():
        key = str(key)
        if key in EXCLUDED_KEYS:
            _skip(cat, SkipReason.EXCLUDED_BY_OPERATOR, key, is_dry_run)
            continue
        if key not in known_keys:
            _skip(cat, SkipReason.UNSUPPORTED_IN_THIS_VERSION, key, is_dry_run)
            continue
        if key in cleared:
            # Applied below as an empty value, with its own action item.
            continue
        if is_redaction_sentinel(value):
            # Never overwrite a working secret with the placeholder — leave the
            # current value and make it an operator action item instead. The
            # retired shared Discord / Telegram fields are not one: since
            # GH #1026 they have no input anywhere (the destinations are alert
            # methods, restored by their own category), so an item asking to
            # re-enter them could never be cleared (bead posm1's rule).
            if key not in LEGACY_NOTIFICATION_FIELDS:
                redacted_fields.append(key)
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, key, is_dry_run)
            continue
        if key in held:
            # The live value stays. The row says why when the archive's value
            # differed; an unchanged one is still an identical skip.
            unchanged = key in accepted and _validated_value(settings, key, value) == stored.get(key)
            _skip(
                cat,
                SkipReason.ALREADY_EXISTS_IDENTICAL if unchanged else SkipReason.SERVER_ADDRESS_REFUSED,
                key,
                is_dry_run,
            )
            continue
        if key == "user_timezone":
            value = _restorable_user_timezone(value, report)
        if key in OUTBOUND_CHECKED_KEYS and key in accepted:
            # As the outbound check left it: normalized, or the live value. A
            # value the model refused is left to the per-key skip below.
            value = restored[key]
        if getattr(settings, key, None) == value:
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, key, is_dry_run)
            continue
        to_apply[key] = value

    if moved_secrets:
        from routers.settings import restore_cleared_secret_note

        for destination_label, fields, labels in moved_secrets:
            for field in fields:
                to_apply[field] = ""
            if labels:
                report.notes.append(
                    restore_cleared_secret_note(destination_label, labels, is_dry_run=is_dry_run)
                )
                report.record_credential_reentry(
                    EntityType.ECM_SETTINGS,
                    "ECM settings: %s changed by this backup" % destination_label,
                    list(fields),
                )
        # Counts only. Every name here comes from the secret pair table, so no
        # label or field name is logged (CodeQL py/clear-text-logging-sensitive-data);
        # the report note names the service.
        logger.warning(
            "[DBAS-ECM-SETTINGS] Archive changes %d secret destination(s); %s %d saved "
            "secret(s) instead of keeping them.",
            len(moved_secrets), "would clear" if is_dry_run else "clearing", len(cleared),
        )

    if not archive_has_alert_methods:
        _note_pre_change_shared_destinations(archive_settings, report)

    if redacted_fields:
        # The archive could not carry these; the current values are untouched but
        # they no longer match what was backed up. Same shape as the M3U/EPG
        # credential action item (…-6pilh) — field NAMES only, never values.
        report.record_credential_reentry(
            EntityType.ECM_SETTINGS,
            "ECM settings",
            sorted(redacted_fields),
        )

    if is_dry_run:
        cat.would_update += len(to_apply)
        logger.info(
            "[DBAS-ECM-SETTINGS] Dry-run: would update %d ECM setting(s).",
            len(to_apply),
        )
        return 0

    if not to_apply:
        logger.info("[DBAS-ECM-SETTINGS] Every archived ECM setting already matches.")
        return 0

    # Bead vbbhy: every change goes onto a private copy, saved in one call. The
    # object get_settings() returned is the shared cache other threads read; set
    # in place, a reader between the new destination and the cleared secret saw
    # the new host with the stored secret. Cleared secrets go first anyway, so
    # not even the copy pairs them.
    working = settings.model_copy(deep=True)
    ordered = sorted(to_apply.items(), key=lambda item: item[0] not in cleared)
    applied = 0
    for key, value in ordered:
        try:
            value = _validated_value(working, key, value)
        except Exception as exc:  # noqa: BLE001 - a bad value is a per-key skip
            # Pydantic validation rejected the archived value (a type/enum drift
            # across versions). Log the KEY only — several values are credentials.
            logger.warning(
                "[DBAS-ECM-SETTINGS] Archived value for '%s' was rejected by this "
                "build's settings model (%s); left unchanged.",
                key, type(exc).__name__,
            )
            _skip(cat, SkipReason.UNSUPPORTED_IN_THIS_VERSION, key, is_dry_run)
            continue
        setattr(working, key, value)
        applied += 1

    if applied:
        # ONE write for the whole blob — never a half-applied settings.json.
        save_settings(working)
        cat.updated += applied
        logger.info("[DBAS-ECM-SETTINGS] Applied %d ECM setting(s).", applied)
        # GH #1026: an archive from before Discord / Telegram moved to Alert
        # Methods carries the legacy shared fields; move them now rather than
        # leave them unused until the next restart.
        from notification_migration import migrate_after_settings_restore
        migrate_after_settings_restore()
    return applied


_SHARED_DESTINATION_FIELDS = {
    "discord": ("discord_webhook_url",),
    "telegram": ("telegram_bot_token", "telegram_chat_id"),
}
_SHARED_DESTINATION_LABELS = {"discord": "shared Discord webhook", "telegram": "shared Telegram bot"}


def _restorable_values(settings, archive_settings: dict, known_keys: set) -> tuple[dict, dict, set]:
    """The live settings, the values this importer would write over them, and
    the keys whose archived value the model accepted.

    An archived value that is known, not excluded, not the placeholder and
    accepted by the model replaces the live one. The outbound check
    (:func:`_check_outbound`, bead 1pqgo) and the moved-secret rule
    (``routers.settings.secrets_a_restore_moves``, bead vbbhy) both read these.
    The Dispatcharr URL is excluded, so it never moves here.
    """
    stored = settings.model_dump()
    restored = dict(stored)
    accepted: set = set()
    for key, value in archive_settings.items():
        key = str(key)
        if key in EXCLUDED_KEYS or key not in known_keys or is_redaction_sentinel(value):
            continue
        try:
            # A value the model refuses is never applied (a per-key skip), so it
            # moves nothing.
            restored[key] = _validated_value(settings, key, value)
        except Exception:  # noqa: BLE001 - the apply step reports the refusal
            continue
        accepted.add(key)
    return stored, restored, accepted


def _check_outbound(stored: dict, restored: dict, archive_settings: dict, is_dry_run: bool):
    """The save's outbound checks on ``restored`` (``routers.settings.check_restored_outbound_settings``).

    Logs counts only: no service label, field name or URL.
    """
    from routers.settings import check_restored_outbound_settings

    refused, notes = check_restored_outbound_settings(
        stored, restored, archive_settings, is_dry_run=is_dry_run,
    )
    if notes:
        logger.warning(
            "[DBAS-ECM-SETTINGS] %s %d current outbound URL(s) the outbound policy "
            "refuses; %d outbound note(s).",
            "Would keep" if is_dry_run else "Keeping", len(refused), len(notes),
        )
    return refused, notes


def _validated_value(settings, key: str, value):
    """``value`` as the settings model accepts it for ``key``; raises if refused.

    ``DispatcharrSettings`` does not validate assignment, so a plain ``setattr``
    took any archived type (a number for a base URL) and wrote it to disk. The
    check runs on a scratch copy; ``settings`` is not changed.
    """
    scratch = settings.model_copy()
    type(settings).__pydantic_validator__.validate_assignment(scratch, key, value)
    return getattr(scratch, key)


def _note_pre_change_shared_destinations(archive_settings: dict, report: RestoreReport) -> None:
    """Note shared destinations a pre-#1026 artifact redacted and this instance lacks."""
    redacted_types = [
        method_type
        for method_type, fields in _SHARED_DESTINATION_FIELDS.items()
        if any(is_redaction_sentinel(archive_settings.get(field)) for field in fields)
    ]
    if not redacted_types:
        return
    try:
        from database import get_session
        from models import AlertMethod

        session = get_session()
        try:
            present = {
                row.method_type
                for row in session.query(AlertMethod).filter(
                    AlertMethod.method_type.in_(redacted_types)
                ).all()
            }
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001 - a note must never fail the category
        logger.warning("[DBAS-ECM-SETTINGS] Could not read alert methods for the restore note: %s", type(exc).__name__)
        present = set()
    missing = [t for t in redacted_types if t not in present]
    if not missing:
        return
    labels = " or ".join(_SHARED_DESTINATION_LABELS[t] for t in missing)
    report.notes.append(
        "This backup was taken before Discord and Telegram moved to Alert Methods. "
        "A standard backup does not carry the %s's secret, and this instance has no "
        "destination of that type to keep. If the backed-up instance used one, add it "
        "again under Settings > Notification Settings > Alert Methods." % labels
    )


def _restorable_user_timezone(value, report: RestoreReport) -> str:
    """The ``user_timezone`` to restore: the archived name, or empty (UTC).

    Bead hmdmc: a name ``POST /api/settings`` would refuse
    (:func:`operator_time.is_accepted_timezone_name`) would show in Settings as
    if set while rule windows read UTC days, so it is restored as empty and the
    report says so. Degraded, not failed, and reported on the preview and the
    apply alike, the same idiom as the M3U account's dropped user agent.
    """
    note = restored_timezone_note(value)
    if note is None:
        return value
    logger.warning(
        "[DBAS-ECM-SETTINGS] Archived 'user_timezone' is not an accepted "
        "timezone name; restoring it as empty (UTC)."
    )
    report.notes.append(note)
    return ""


def _skip(cat, reason: SkipReason, key: str, is_dry_run: bool) -> None:
    """Record a skip in both the count and the reasoned detail list.

    The row names the setting as the Settings page does (bead 9bspb), not by
    its key; a key this version does not know keeps its name.
    """
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(SkipDetail(reason=reason, label=settings_field_label(key)))
