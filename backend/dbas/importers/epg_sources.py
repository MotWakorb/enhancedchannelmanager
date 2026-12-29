"""The EPG sources restore importer — Phase-2, after M3U, before Channels.

Bead ``enhancedchannelmanager-0i2vt.11``. EPG sources sit second in the hard
Phase-2 ordering (``M3U → EPG → Channels → Logos``; ADR-012 D-table): they are
restored AFTER M3U accounts (so an EPG source that references an M3U account can
remap that FK) and BEFORE Channels (so a channel's ``epg_data`` linkage — handled
by the channels/logos importers, NOT here — has its source rows to match
against). This module restores the EPG_SOURCE entity category from a Dispatcharr
export archive: the SOURCE rows only. EPG-to-channel linkage (``set_logo`` /
``epg_data`` on channels) is explicitly out of scope here.

It mirrors the established Phase-2 importer pattern (``importers/m3u_accounts.py``
/ ``importers/channels.py`` / ``importers/users.py``): opt-in, consumes the
shared restore contracts (:class:`~dbas.restore_contracts.IdRemapTable`,
:class:`~dbas.restore_contracts.RollbackLedger`,
:class:`~dbas.restore_contracts.RestoreReport`, the Skip/Failure taxonomy),
per-entity results, and dry-run support.

----------------------------------------------------------------------------
CREDENTIAL HYGIENE (the bead .8 clear-text-logging lesson — read FIRST)
----------------------------------------------------------------------------

An EPG source can carry CREDENTIALS. An XMLTV source's ``url`` often embeds an
authenticated token; a Schedules-Direct source carries ``username`` /
``password`` (the password write-only, per ``docs/dispatcharr_api.md``). These
NEVER surface in a log line, a :class:`RestoreReport` label/note, a
:class:`RollbackLedger` entry, or a sanitized failure message. The ONLY fields we
log or report are SAFE: the source ``name``, the source ``source_type``, the
destination ``id``, counts, and status codes. We never log/echo a url, username,
password, or an upstream SDK exception body verbatim (an error body can echo the
url). The failure-message sanitizer below scrubs known credential markers
defensively and falls back to a generic message.

----------------------------------------------------------------------------
IDENTITY / MATCH KEY
----------------------------------------------------------------------------

An archived EPG source is matched against the destination instance's existing
sources by a STABLE identity: ``(source_type, normalized name)`` — the
source_type discriminator plus the case-insensitive, whitespace-trimmed name.
Rationale: the name is the operator-facing identity Dispatcharr displays, and
including ``source_type`` prevents an ``xmltv`` "Sports" colliding with a
``schedules_direct`` "Sports". We deliberately do NOT key on ``url``: an XMLTV
url can embed a credential token, so matching on it would mean comparing (and
risking logging) credential-bearing strings. A match → skip
``ALREADY_EXISTS_IDENTICAL`` (and the source id is still remapped to the existing
destination id so a later FK reference resolves). No match → create.

----------------------------------------------------------------------------
FK REMAP (m3u_account)
----------------------------------------------------------------------------

An EPG source may reference an M3U account (``m3u_account``) — e.g. a provider
that serves both the playlist and its EPG. That FK points at a SOURCE id and is
rewritten to the DESTINATION id through the :class:`IdRemapTable`
``M3U_ACCOUNT`` namespace (populated by the M3U importer ``.10``, which runs
first). An m3u_account reference that cannot be resolved is treated per the
contract as ``DEPENDENCY_UNRESOLVED`` — the source is skipped and never sent
upstream with a dangling source id. A null/absent m3u_account is NOT a dependency
(a free-standing XMLTV/SD source) and is created normally.

Integration with the restore contracts (bead ``kxuj2``): results land in the
shared :class:`RestoreReport` (``EntityType.EPG_SOURCE`` category), created
sources register source→dest in the :class:`IdRemapTable`, and every created
source is recorded in the :class:`RollbackLedger` for compensating deletes. This
importer imports the contracts module READ-ONLY.
"""

from __future__ import annotations

import logging

from config import url_scheme_refusal
from credential_sentinel import (
    credential_is_present,
    strip_redaction_sentinels,
    value_at_path,
)
from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
    SkipDetail,
    SkipReason,
)
from dispatcharr_client import DispatcharrClient
from log_utils import redact_exception_text, stored_exception_text

logger = logging.getLogger(__name__)

# Archive-source identifiers the destination assigns itself, never forwarded.
_SOURCE_ID_KEYS = frozenset({"id", "pk"})

# Read-only / derived keys a GET echoes back that are NOT part of a create
# payload. Timestamps, status, and counts are server-maintained.
_NON_CREATE_KEYS = frozenset(
    {
        "created_at",
        "updated_at",
        "last_refresh",
        "status",
        "epg_count",
        "channel_count",
        "sd_changes_remaining",
        "sd_changes_reset_at",
        "locked",
    }
)

# All keys dropped before issuing the create. (The FK ``m3u_account`` is NOT
# dropped here — it is remapped in place; see ``_build_create_payload``.)
_DROPPED_CREATE_KEYS = _SOURCE_ID_KEYS | _NON_CREATE_KEYS

# The FK reference an EPG source may carry into an M3U account.
_M3U_ACCOUNT_FK = "m3u_account"

# The address fields an existing destination source may hold BLANK while the
# archive carries them (bead ``…-v7d37``): every XC guide source a sync made
# before ADR-013 amendment (b) was left with ``url=""``, because the
# credential-bearing address was stripped whole. Only fields the destination
# RETURNS are listed, so "blank on B" is a reading, not a guess; ``password``
# is write-only on Dispatcharr (never returned) and is deliberately absent; the
# Schedules Direct password reaches an existing source by its own rule below.
_READABLE_ADDRESS_FIELDS = ("url", "username")

# The one EPG credential sync writes to an EXISTING destination source without
# reading it first. Dispatcharr never returns a Schedules Direct password, from
# A or from B, so the sync engine puts the operator-supplied value on the plan
# (``dbas_sync_engine._inject_schedules_direct_password``) and this importer
# sends it on every apply, with no comparison possible in either direction.
# Scoped to that source type: an XMLTV row that happens to carry a password is
# not written blind.
_SCHEDULES_DIRECT_SOURCE_TYPE = "schedules_direct"
_WRITE_ONLY_PASSWORD_FIELD = "password"

# Credential markers scrubbed from any operator-facing failure message. An
# upstream error body can echo a url / username / password; we never let it
# through. ``http`` is included because any url leak starts with the scheme.
_CREDENTIAL_MESSAGE_KEYS = frozenset({"url", "username", "password", "http"})


def _source_label(archive_source: dict) -> str:
    """Operator-facing identifier for an EPG source — its name, never a secret."""
    name = archive_source.get("name")
    return str(name) if name else "<unknown>"


def _norm_name(value) -> str | None:
    """Case-insensitive, trimmed key for a name; None when absent/blank."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip().lower()
    return trimmed or None


def epg_source_identity(source: dict) -> tuple[str | None, str | None]:
    """The stable identity for an EPG source: (source_type, normalized name).

    ``source_type`` is compared verbatim (a small enum: xmltv /
    schedules_direct / dummy); the name is normalized case-insensitively and
    trimmed. Neither field is a credential, so this key is safe to build, compare,
    and (for the name) log. The channel EPG relink
    (``dbas/channel_reattach.py``) finds a channel's guide source on the
    destination with this same key, so the two always agree on which source is
    which.

    Args:
        source: An EPG source row, archived or live.

    Returns:
        ``(source_type, normalized name)``; the name is ``None`` when blank.
    """
    return (source.get("source_type"), _norm_name(source.get("name")))


_identity_key = epg_source_identity


def _existing_by_identity(existing_sources: list[dict]) -> dict[tuple, dict]:
    """Index existing destination sources by their (source_type, name) identity."""
    index: dict[tuple, dict] = {}
    for src in existing_sources or []:
        if isinstance(src, dict):
            key = _identity_key(src)
            if key[1] is not None and key not in index:
                index[key] = src
    return index


def _build_create_payload(
    archive_source: dict, m3u_dest_id: int | None
) -> tuple[dict, list[str]]:
    """Build the create_epg_source payload from an archive source record.

    Drops the archive source id and read-only / derived fields. Keeps the
    credential fields (url / username / password) — they MUST be recreated for the
    source to function — but they are NEVER logged or reported. The
    ``m3u_account`` FK, if present, is rewritten in place to the remapped
    destination id (``m3u_dest_id``).

    Any ``***REDACTED***``-valued key is STRIPPED rather than written through
    (bead ``…-6pilh``), so a redacted artifact leaves the credential visibly
    unset instead of populating it with ECM's own placeholder.

    Dispatcharr 0.28.2's ``EPGSourceSerializer`` marks ``password`` ``write_only``
    with NO admin re-add in ``to_representation`` (unlike ``M3UAccountSerializer``,
    which re-adds it for ``user_level >= 10``), so a live gather does not normally
    carry an EPG password at all and there is usually nothing here to strip. The
    guard is by VALUE and does not depend on that upstream behaviour holding.

    Returns:
        ``(payload, redacted_fields)`` — the create payload, and the credential
        field NAMES that were stripped (never their values).
    """
    payload = {
        k: v for k, v in archive_source.items() if k not in _DROPPED_CREATE_KEYS
    }
    if _M3U_ACCOUNT_FK in payload:
        # Rewrite the FK to the destination id (None when the source had no
        # association — preserved as-is so a free-standing source stays
        # free-standing).
        payload[_M3U_ACCOUNT_FK] = m3u_dest_id
    return strip_redaction_sentinels(payload)


def _url_refusal(payload: dict) -> str | None:
    """Why Save would refuse the payload's URL, or ``None`` (bead nnvl1).

    The EPG source Save checks a non-empty ``url`` with
    ``config.validate_url_scheme`` (http and https only); the same predicate
    runs here, because Dispatcharr fetches the URL a restore sends it.
    """
    url = payload.get("url")
    if not url:
        return None
    return url_scheme_refusal(url)


def _blank_on_destination(payload: dict, existing_src: dict) -> list[str]:
    """Address fields the archive carries that the destination holds blank.

    A field the destination did not return at all is UNREADABLE, not blank,
    and is never listed (the same rule as the M3U convergence). Names only.
    """
    return [
        field
        for field in _READABLE_ADDRESS_FIELDS
        if field in existing_src
        and not credential_is_present(existing_src.get(field))
        and credential_is_present(payload.get(field))
    ]


def _carries_supplied_password(archive_source: dict, payload: dict) -> bool:
    """True when the plan carries a Schedules Direct password for this source.

    Only the sync engine puts one there, and only when the operator supplied
    it on the sync target; an empty value never counts, so nothing is ever
    cleared on the destination.
    """
    return archive_source.get(
        "source_type"
    ) == _SCHEDULES_DIRECT_SOURCE_TYPE and credential_is_present(
        payload.get(_WRITE_ONLY_PASSWORD_FIELD)
    )


async def _write_existing_source_fields(
    *,
    client: DispatcharrClient,
    report,
    cat,
    payload: dict,
    blank: list[str],
    send_password: bool,
    existing_src: dict,
    label: str,
    source_id,
    is_dry_run: bool,
) -> None:
    """Write sync's fields onto a matched destination source, in one PATCH.

    Sync only. Two kinds of field, each with its own rule:

    * ``blank`` (``repair_blank_addresses``): ONLY the address fields the
      destination holds blank, so a present value on B is never overwritten.
      This recovers the addressless rows an older sync left; it is not
      source-wins convergence for EPG sources.
    * ``send_password`` (``write_supplied_password``): the Schedules Direct
      password the operator supplied on the sync target, sent on every apply.
      It is never read back or compared, because neither instance returns it,
      so a successful write proves B accepted the value, not that it works.

    A refused write is not ``cat.failed``: nothing downstream resolves through
    it, and failing the category would roll a whole cycle back over one field.
    It is reported as the action item the operator can perform instead: the
    "need their URL re-entered" line for an address, the credentials line for
    the password.
    """
    if is_dry_run:
        # The password write is blind, not a detected difference, so only an
        # address repair is predicted as an update.
        if blank:
            cat.would_update += 1
        return
    fields = list(blank)
    if send_password:
        fields.append(_WRITE_ONLY_PASSWORD_FIELD)
    existing_id = existing_src.get("id")
    if not isinstance(existing_id, int):
        report.record_credential_reentry(
            EntityType.EPG_SOURCE, label, fields, source_export_id=source_id,
        )
        return
    try:
        await client.update_epg_source(existing_id, {f: payload[f] for f in fields})
    except Exception as exc:  # noqa: BLE001 - reported, never fatal (see docstring)
        # Only the exception TYPE: an upstream error body can echo the url.
        # What was refused is described from the two flags, never from
        # ``fields``: it carries the write-only field's name, and the log line
        # stays free of anything derived from it.
        if blank and send_password:
            what = "the address and the Schedules Direct credential"
        elif send_password:
            what = "the Schedules Direct credential"
        else:
            what = "the address"
        logger.warning(
            "[DBAS-EPG] Could not write %s on existing source '%s' (id=%s): %s",
            what, label, existing_id, type(exc).__name__,
        )
        report.record_credential_reentry(
            EntityType.EPG_SOURCE,
            label,
            fields,
            source_export_id=source_id,
            destination_id=existing_id,
        )
        if send_password:
            report.notes.append(
                "The destination refused the Schedules Direct password for EPG "
                "source '%s'. Check the sync target's password, or enter it on "
                "the destination's source by hand." % label
            )
        return
    if blank:
        cat.updated += 1
        logger.info(
            "[DBAS-EPG] Filled in %s on existing source '%s' (id=%s), which the "
            "destination held blank.",
            ", ".join(blank), label, existing_id,
        )
        report.notes.append(
            "EPG source '%s' on the destination had no %s; it was filled in from "
            "this instance. Its guide data and channel links follow once the "
            "destination next refreshes that source." % (label, " or ".join(blank))
        )
    if send_password:
        logger.info(
            "[DBAS-EPG] Sent the sync target's Schedules Direct password to "
            "existing source '%s' (id=%s).",
            label, existing_id,
        )
        report.notes.append(
            "The Schedules Direct password from the sync target was written to "
            "EPG source '%s' on the destination. The destination never returns "
            "it, so whether it works shows in that source's next fetch there."
            % label
        )


def _report_credentials_still_missing(
    *,
    report,
    archive_source: dict,
    m3u_dest_id: int | None,
    existing_src: dict,
    label: str,
    source_id,
    also_missing: list[str] | None = None,
) -> None:
    """Report the credentials the DESTINATION source is still missing (…-ukjx5).

    The EPG twin of ``dbas.importers.m3u_accounts._report_credentials_still_missing``,
    and written the same way for the same reason: what the artifact could not
    carry comes from the SAME :func:`_build_create_payload` the create path uses,
    and what the destination still lacks is read off the row its own list
    endpoint returned, through
    :func:`credential_sentinel.credential_is_present` so ECM's own placeholder
    reads as ABSENT.

    A source whose redacted fields have all since been filled in reports nothing
    — :meth:`RestoreReport.record_credential_reentry` is a no-op on an empty
    list — and a source the artifact carried whole was never an action item.

    Measured on Dispatcharr 0.29.0: ``/api/epg/sources/`` returns ``url`` and
    ``username``. It does NOT return ``password`` (the serializer marks it
    write-only), which is also why a live gather does not normally carry one, so
    there is usually nothing at that path to strip OR to re-check.
    """
    _, redacted_fields = _build_create_payload(archive_source, m3u_dest_id)
    still_missing = [
        field
        for field in redacted_fields
        if not credential_is_present(value_at_path(existing_src, field))
    ]
    # Fields the archive DID carry but the destination holds blank and this
    # run did not fill in (…-v7d37). Without them a carried address that never
    # reached an existing row was reported as nothing at all.
    for field in also_missing or ():
        if field not in still_missing:
            still_missing.append(field)
    if not still_missing:
        return
    logger.warning(
        "[DBAS-EPG] Source '%s' (id=%s) already exists on the destination but "
        "still has %s unset; it will not refresh until they are re-entered.",
        label, existing_src.get("id"), ", ".join(still_missing),
    )
    dest_id = existing_src.get("id")
    report.record_credential_reentry(
        EntityType.EPG_SOURCE,
        label,
        still_missing,
        source_export_id=source_id,
        destination_id=int(dest_id) if isinstance(dest_id, int) else None,
    )


def _resolve_m3u_fk(
    archive_source: dict, remap: IdRemapTable
) -> tuple[bool, int | None]:
    """Resolve the source's optional ``m3u_account`` FK through the remap table.

    Returns ``(resolved, dest_id)``:

    - No FK (None / absent): ``(True, None)`` — a free-standing source, not a
      dependency.
    - FK present and remapped: ``(True, dest_id)``.
    - FK present but unmapped: ``(False, None)`` — caller skips the source
      ``DEPENDENCY_UNRESOLVED``; we never send a dangling source id upstream.
    """
    source_m3u = archive_source.get(_M3U_ACCOUNT_FK)
    if source_m3u is None:
        return (True, None)
    dest_id = remap.resolve(EntityType.M3U_ACCOUNT, int(source_m3u))
    if dest_id is None:
        return (False, None)
    return (True, dest_id)


def _failure_reason_for(exc: Exception) -> FailureReason:
    """Classify a create_epg_source failure into a restore-contract FailureReason.

    A name/uniqueness conflict maps to ``CONFLICT``; everything else is an
    upstream API error. (We inspect the exception's short text, never echo a
    credential.)
    """
    text = str(exc).lower()  # local-exception-text: classification only; the text is never stored
    if "already exists" in text or "unique" in text or "conflict" in text:
        return FailureReason.CONFLICT
    return FailureReason.UPSTREAM_API_ERROR


def _sanitize_failure(exc: Exception) -> str:
    """Produce a sanitized, operator-facing failure message — NO credentials.

    The upstream status and scrubbed body fields, or fixed text, never the raw
    exception text (enhancedchannelmanager-f88y3.14). An upstream error body can
    echo the source url / username / password, so a message that still names a
    credential marker falls back to the generic message too.
    """
    generic = "Upstream rejected the EPG source creation request."
    text = stored_exception_text(exc, fallback=generic)
    if any(marker in text.lower() for marker in _CREDENTIAL_MESSAGE_KEYS):
        return generic
    return text


async def import_epg_sources(
    *,
    archive_sources: list[dict],
    client: DispatcharrClient,
    selected: bool,
    report: RestoreReport,
    ledger: RollbackLedger,
    remap: IdRemapTable,
    is_dry_run: bool = False,
    repair_blank_addresses: bool = False,
    write_supplied_password: bool = False,
) -> None:
    """Restore the EPG_SOURCE category: create sources; remap the m3u_account FK.

    Args:
        archive_sources: The EPG source records from the export archive.
        client: The Dispatcharr API client.
        selected: The per-category opt-in flag. When ``False`` the entire
            category is skipped (no creates) — every source recorded
            EXCLUDED_BY_OPERATOR.
        report: The shared :class:`RestoreReport`; results land in the
            ``EntityType.EPG_SOURCE`` category.
        ledger: The shared :class:`RollbackLedger`; each created source is
            recorded for compensating deletes.
        remap: The shared :class:`IdRemapTable`. READ for the ``M3U_ACCOUNT`` FK;
            WRITTEN with each created (or collision-resolved) source's
            source->dest id under ``EntityType.EPG_SOURCE`` so later importers
            resolve FK references.
        is_dry_run: When ``True``, nothing is created — the importer only reports
            ``would_create`` / ``would_skip``.
        repair_blank_addresses: When ``True`` (the sync path, bead
            ``…-v7d37``), a matched destination source that holds an address
            field blank while the archive carries it has that field written
            (see :func:`_write_existing_source_fields`). ``False`` (archive
            restore) writes nothing to an existing source and reports the blank
            field as an action item instead.
        write_supplied_password: When ``True`` (the sync path), a matched
            Schedules Direct source is sent the password the plan carries, on
            every apply. Only the sync engine puts one on the plan, from the
            sync target. ``False`` (archive restore) never writes it to an
            existing source.
    """
    cat = report.category(EntityType.EPG_SOURCE)

    # OPT-IN. Off unless the operator selected the EPG sources category.
    if not selected:
        logger.info("[DBAS-EPG] Category not selected; skipping EPG sources.")
        for archive_source in archive_sources:
            _skip(
                cat,
                SkipReason.EXCLUDED_BY_OPERATOR,
                _source_label(archive_source),
                archive_source.get("id"),
                is_dry_run,
            )
        return

    logger.info(
        "[DBAS-EPG] Restoring EPG sources (dry_run=%s); %d archived source(s).",
        is_dry_run,
        len(archive_sources),
    )

    # Pre-fetch existing sources to detect identity collisions (safe fields only).
    try:
        existing = await client.get_epg_sources()
    except Exception as exc:
        logger.warning(
            "[DBAS-EPG] Could not list existing EPG sources: %s", redact_exception_text(exc)
        )
        existing = []
    existing_by_identity = _existing_by_identity(existing)

    for archive_source in archive_sources:
        label = _source_label(archive_source)
        source_id = archive_source.get("id")

        # FK resolution first — an unresolved m3u_account is a hard skip, no create.
        resolved, m3u_dest_id = _resolve_m3u_fk(archive_source, remap)
        if not resolved:
            # An EPG SOURCE is a first-class entity the operator selected, so its
            # absence is a loss whether or not the M3U category was deselected
            # (bead …-4mkoe); ``record_dependency_unresolved`` reaches that from
            # ``recorded_under != dependency``, with no special case here.
            reason = report.record_dependency_unresolved(
                recorded_under=EntityType.EPG_SOURCE,
                dependency=EntityType.M3U_ACCOUNT,
                label=label,
                remap=remap,
                is_dry_run=is_dry_run,
                source_export_id=source_id,
            )
            logger.info(
                "[DBAS-EPG] Source '%s' (type=%s) skipped (%s): its m3u_account "
                "is not on the destination.",
                label,
                archive_source.get("source_type"),
                reason.value,
            )
            continue

        # Collision: a source with the same (source_type, name) already on dest.
        identity = _identity_key(archive_source)
        existing_src = (
            existing_by_identity.get(identity) if identity[1] is not None else None
        )
        if existing_src is not None:
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, label, source_id, is_dry_run)
            existing_id = existing_src.get("id")
            if source_id is not None and existing_id is not None:
                remap.add(EntityType.EPG_SOURCE, int(source_id), int(existing_id))
            # THE ACTION ITEM SURVIVES THE SKIP (bead …-ukjx5) — see the M3U
            # sibling for the full reasoning. It matters more here than there: an
            # Xtream Codes guide URL authenticates by query string, so redaction
            # takes the WHOLE address and the destination source has nothing to
            # point at. That is what left 53 of 59 replica channels with no EPG
            # link (bead …-v7d37), and on cycle two it was reported as nothing at
            # all.
            payload, _ = _build_create_payload(archive_source, m3u_dest_id)
            refusal = _url_refusal(payload)
            if refusal is not None:
                # Never written onto the matched source by the sync repair.
                payload.pop("url")
                report.notes.append(
                    "The archived URL of EPG source '%s' was not used: it is "
                    "refused (%s). The existing source was left as it is."
                    % (label, refusal)
                )
            blank = _blank_on_destination(payload, existing_src)
            repair = blank if repair_blank_addresses else []
            send_password = write_supplied_password and _carries_supplied_password(
                archive_source, payload
            )
            if repair or send_password:
                await _write_existing_source_fields(
                    client=client,
                    report=report,
                    cat=cat,
                    payload=payload,
                    blank=repair,
                    send_password=send_password,
                    existing_src=existing_src,
                    label=label,
                    source_id=source_id,
                    is_dry_run=is_dry_run,
                )
                blank = [field for field in blank if field not in repair]
            _report_credentials_still_missing(
                report=report,
                archive_source=archive_source,
                m3u_dest_id=m3u_dest_id,
                existing_src=existing_src,
                label=label,
                source_id=source_id,
                also_missing=blank,
            )
            logger.info(
                "[DBAS-EPG] Source '%s' (type=%s) already exists (dest id=%s); skipped.",
                label,
                archive_source.get("source_type"),
                existing_id,
            )
            continue

        payload, redacted_fields = _build_create_payload(archive_source, m3u_dest_id)

        refusal = _url_refusal(payload)
        if refusal is not None:
            # Save's scheme check (bead nnvl1): the row is skipped, not failed
            # (a failure rolls the whole restore back), with a note naming the
            # source, never the URL.
            _skip(cat, SkipReason.URL_REFUSED, label, source_id, is_dry_run)
            report.notes.append(
                "EPG source '%s' %s restored: its URL is refused (%s). Add it "
                "again in the EPG Manager."
                % (label, "would not be" if is_dry_run else "was not", refusal)
            )
            logger.warning(
                "[DBAS-EPG] Source '%s' (type=%s) not restored: its URL scheme is refused.",
                label,
                archive_source.get("source_type"),
            )
            continue

        if is_dry_run:
            cat.would_create += 1
            # Same action item on the PREVIEW, so the operator can tell a redacted
            # artifact from a credential-bearing one before applying (…-6pilh).
            report.record_credential_reentry(
                EntityType.EPG_SOURCE,
                label,
                redacted_fields,
                source_export_id=source_id,
            )
            # Provisional remap so a downstream FK to this would-be-created source
            # resolves on the dry-run as it would on apply (anti-drift). Source id
            # used as a stable provisional destination id — never sent upstream.
            if source_id is not None:
                remap.add(EntityType.EPG_SOURCE, int(source_id), int(source_id))
            continue

        try:
            created = await client.create_epg_source(payload)
        except Exception as exc:
            reason = _failure_reason_for(exc)
            cat.failed += 1
            cat.failure_details.append(
                FailureDetail(
                    reason=reason,
                    label=label,
                    message=_sanitize_failure(exc),
                    source_export_id=source_id,
                )
            )
            logger.warning(
                "[DBAS-EPG] Failed to restore EPG source '%s' (type=%s): %s",
                label,
                archive_source.get("source_type"),
                reason.value,
            )
            continue

        dest_id = created.get("id") if isinstance(created, dict) else None
        cat.created += 1
        if dest_id is not None:
            dest_id = int(dest_id)
            if source_id is not None:
                remap.add(EntityType.EPG_SOURCE, int(source_id), dest_id)
            ledger.record_created(EntityType.EPG_SOURCE, dest_id, label)
            report.record_credential_reentry(
                EntityType.EPG_SOURCE,
                label,
                redacted_fields,
                source_export_id=source_id,
                destination_id=dest_id,
            )
        logger.info(
            "[DBAS-EPG] Restored EPG source '%s' (type=%s, id=%s).",
            label,
            archive_source.get("source_type"),
            dest_id,
        )
        if redacted_fields:
            # WARN, never silent — field NAMES only (…-6pilh).
            logger.warning(
                "[DBAS-EPG] Source '%s' (id=%s) was restored from a REDACTED "
                "artifact; %s left unset and must be re-entered before it will "
                "refresh.",
                label, dest_id, ", ".join(redacted_fields),
            )


def _skip(
    cat,
    reason: SkipReason,
    label: str,
    source_export_id,
    is_dry_run: bool,
) -> None:
    """Record a skip in both the count and the reasoned detail list."""
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(
        SkipDetail(reason=reason, label=label, source_export_id=source_export_id)
    )


# ---------------------------------------------------------------------------
# EPG-download wait (bead kxcjf — the unmet 0i2vt.11 acceptance item)
# ---------------------------------------------------------------------------

# Dispatcharr EPGSource.status values that mean the fetch/parse cycle is over.
# ``error`` is terminal too: waiting longer will not produce data, and the
# bounded wait must never hang on a broken source.
_EPG_TERMINAL_STATUSES = frozenset({"success", "error"})


def _epg_download_done(source: object) -> bool:
    """True when an EPG source row shows its data download has finished.

    Terminal when the source's ``status`` is a known terminal value
    (success/error) OR its ``epg_count`` is already positive (data landed even
    if the status vocabulary drifts in a future Dispatcharr). An unreadable /
    non-dict row is NOT terminal — the bounded poll (not this predicate) ends
    the wait.
    """
    if not isinstance(source, dict):
        return False
    status = source.get("status")
    if isinstance(status, str) and status.lower() in _EPG_TERMINAL_STATUSES:
        return True
    epg_count = source.get("epg_count")
    return isinstance(epg_count, int) and epg_count > 0


async def wait_for_epg_downloads(
    *,
    source_ids: list[int],
    client: DispatcharrClient,
    get_source_fn=None,
    refresh_fn=None,
    sleep_fn=None,
    poll_interval_seconds: float = 5.0,
    max_polls: int = 60,
) -> list[dict]:
    """Bounded 2-stage wait for Dispatcharr's EPG data download (restore apply).

    Bead ``kxcjf`` folds in the unmet ``0i2vt.11`` acceptance item: after the
    restore creates EPG sources, Dispatcharr downloads their EPG data
    asynchronously — the Channels importer must not run before that download so
    Dispatcharr's channel↔EPG matching has rows to match against. Mirrors the
    bounded 2-stage poll in ``m3u_accounts.apply_deferred_auto_sync``:

    1. **Trigger** — best-effort ``refresh_epg_source`` per created source (the
       create usually kicks a fetch itself; the explicit trigger makes the wait
       deterministic). A trigger failure is logged and never fatal.
    2. **Bounded poll** — re-read each source row until it is terminal
       (:func:`_epg_download_done`) or ``max_polls`` is exhausted. The row is
       checked BEFORE the first sleep, so an already-downloaded source costs
       zero waiting.

    Non-silent on timeout: a source that never reached a terminal state is
    returned with ``completed=False`` (the orchestrator reflects it into the
    :class:`RestoreReport` notes) and logged as a WARNING. Never raises, never
    hangs, never fails the restore — channels still restore without EPG data,
    just without upstream EPG matching.

    Args:
        source_ids: DESTINATION ids of the EPG sources created this run.
        client: The Dispatcharr API client.
        get_source_fn: ``async (source_id) -> dict`` row probe seam
            (defaults to ``client.get_epg_source``).
        refresh_fn: ``async (source_id) -> dict`` trigger seam
            (defaults to ``client.refresh_epg_source``).
        sleep_fn: ``async (seconds) -> None`` sleep seam (``asyncio.sleep``).
        poll_interval_seconds: Seconds between polls.
        max_polls: Hard upper bound on polls per source (never an infinite loop).

    Returns:
        Per-source summaries: ``{"epg_source_id", "completed", "status",
        "polls"}`` — safe fields only, never a url/credential.
    """
    if sleep_fn is None:
        import asyncio

        sleep_fn = asyncio.sleep
    if get_source_fn is None:
        get_source_fn = client.get_epg_source
    if refresh_fn is None:
        refresh_fn = client.refresh_epg_source

    summaries: list[dict] = []
    for source_id in source_ids:
        # Stage 1 — best-effort download trigger (never fatal).
        try:
            await refresh_fn(source_id)
        except Exception as exc:  # noqa: BLE001 - trigger is best-effort
            logger.warning(
                "[DBAS-EPG] EPG download trigger failed for source id=%s: %s",
                source_id,
                redact_exception_text(exc),
            )

        # Stage 2 — bounded poll; check first, sleep between polls.
        completed = False
        status: str | None = None
        polls = 0
        while polls < max_polls:
            polls += 1
            try:
                source = await get_source_fn(source_id)
            except Exception as exc:  # noqa: BLE001 - a probe error is a non-terminal poll
                logger.warning(
                    "[DBAS-EPG] EPG source probe failed for id=%s: %s",
                    source_id,
                    redact_exception_text(exc),
                )
                source = None
            if isinstance(source, dict):
                raw_status = source.get("status")
                status = raw_status if isinstance(raw_status, str) else status
            if _epg_download_done(source):
                completed = True
                break
            if polls < max_polls:
                await sleep_fn(poll_interval_seconds)

        if completed:
            logger.info(
                "[DBAS-EPG] EPG data download finished for source id=%s "
                "(status=%s, polls=%d).",
                source_id,
                status,
                polls,
            )
        else:
            logger.warning(
                "[DBAS-EPG] EPG data download for source id=%s did NOT finish within "
                "the bounded wait (status=%s, polls=%d); continuing — channel EPG "
                "matching may be incomplete.",
                source_id,
                status,
                polls,
            )
        summaries.append(
            {
                "epg_source_id": source_id,
                "completed": completed,
                "status": status,
                "polls": polls,
            }
        )
    return summaries
