"""Post-create channel reattachment — EPG links, logos, profile membership.

Bead ``enhancedchannelmanager-dfkbn`` items 1-3. Three kinds of channel state
that the drill (run 2026-08-04-run1, ECM 0.18.1-0022 / Dispatcharr 0.28.2)
measured as SILENTLY LOST while the restore reported ``success … created 32,
failed 0``:

======================  ========================  ===============================
State                   Drill measurement         Why it was lost
======================  ========================  ===============================
Channel logos           13 -> 0                   ``logo_id`` is dropped from the
                                                  channel create payload (it is
                                                  a SOURCE id) and nothing put it
                                                  back afterwards.
Channel EPG links       10 of 12 linked -> 0      ``epg_data_id`` is dropped for
                                                  the same reason; the EPG SOURCE
                                                  restored fine (14,668 entries)
                                                  but no channel was reconnected.
Profile membership      9 of 12 -> 12 of 12       Dispatcharr's channel create
                                                  adds each new channel to EVERY
                                                  profile with ``enabled=True``,
                                                  and nothing re-asserted the
                                                  archived selection.
======================  ========================  ===============================

Dropping the two FK fields at create time is CORRECT — a stale source id would
either 400 or, worse, silently bind an unrelated destination row. What was
missing is the second half: a post-create pass that re-derives each reference on
the DESTINATION and PATCHes it back. That is this module.

----------------------------------------------------------------------------
HOW EACH REFERENCE IS RE-DERIVED
----------------------------------------------------------------------------

* **Logos** — through the ``LOGO`` :class:`~dbas.restore_contracts.IdRemapTable`
  namespace the logos importer populates (matched OR uploaded OR re-created by
  URL). A channel whose archived ``logo_id`` does not resolve is a COUNTED miss:
  it feeds :attr:`~dbas.restore_contracts.RestoreReport.logo_misses` with the
  affected channels NAMED. This is the counter the drill needed — it read ``0``
  while 12 channels lost a logo they had.

* **EPG links** — by the archived ``tvg_id``, NOT by ``epg_data_id``. A
  Dispatcharr EPG row's pk is instance-local and is re-minted when the source
  re-downloads its guide, so it cannot round-trip; ``tvg_id`` is the stable
  cross-instance identity (it is the id the XMLTV feed itself carries, and
  Dispatcharr's own channel↔EPG matching keys on it). Unresolvable => counted in
  ``epg_links_unrestored`` and named.

  WHICH SOURCE. A ``tvg_id`` is not unique across EPG sources: a provider's
  guide and an aggregator's guide routinely list the same id. Matching across
  every source attached channels to whichever source held the id (measured on
  a two-instance stack: the provider guide on the replica had not downloaded
  yet, so channels were linked to the other source and the run reported
  success). The producer therefore also stamps the row's EPG SOURCE by name and
  type, and this pass looks the id up only in the destination source with that
  identity (:func:`_resolve_guide_row`). It never falls back to another source;
  a missing, empty or ambiguous source is a named miss with a reason. A
  pre-existing channel linked to another source's row is moved and counted in
  ``epg_links_corrected``. An artifact that does not name the source keeps the
  earlier rule: link only when exactly one destination row carries the id.

  WHICH ``tvg_id`` (drill run 2026-08-04-run2, bead ``…-dfkbn``). A channel row
  carries its OWN ``tvg_id`` field, and that field is NOT the link: ECM's own
  channel PATCH sets ``epg_data_id`` and leaves ``tvg_id`` null, which the drill
  measured directly (``epg_data_id=1``, ``tvg_id=None`` after the PATCH). Every
  one of the drill's 7 linked channels therefore reached this pass with an empty
  ``tvg_id`` and every link was dropped. The link's natural key lives on the EPG
  ROW the channel points at, so the backup producer now resolves it there and
  stamps it on the archived channel as :data:`ARCHIVE_EPG_TVG_ID_KEY`
  (``routers/backup.py``, ``_resolve_epg_link_natural_keys``). This pass PREFERS
  that resolved value and FALLS BACK to the channel's own ``tvg_id``. An OLD
  artifact carries no resolved key, so it behaves exactly as it did before.

  WHAT THE RELINK WRITES (drill run 2026-08-08-run17, bead ``…-qka89``). The
  PATCH carries the resolved ``epg_data_id`` AND the channel's own archived
  ``tvg_id``, because restoring only the link left the channel resolving to one
  guide row while advertising another — see :func:`_relink_payload`.
  ``tvc_guide_stationid`` is NOT part of this: it is the Gracenote station id,
  it has no half restored by this pass, and a channel this restore CREATES gets
  it verbatim from the archive through the channel-create payload. It therefore
  has no asymmetry to fix here.

* **Profile membership** — from the archived CHANNEL PROFILE rows, whose
  ``channels`` field is Dispatcharr's list of ENABLED channel ids
  (``ChannelProfileSerializer.get_channels`` filters ``enabled=True``). This is
  the only place the selection exists: Dispatcharr's CHANNEL serializer carries
  no membership at all, which is why the channels importer's original
  ``profile_memberships``-on-the-channel reattach never had anything to read.
  Every restored channel is re-asserted ENABLED or DISABLED against that list,
  and each flip away from the destination's enable-everything default is counted
  as DRIFT.

----------------------------------------------------------------------------
WHAT A DRY RUN CAN HONESTLY PREDICT
----------------------------------------------------------------------------

Both passes also run on a DRY RUN, because the number that decides whether an
operator wants :attr:`~dbas.restore_contracts.ChannelReattachMode.OVERWRITE` at
all is "how many channels I ALREADY have would this replace", and that number is
useless after the fact. Neither pass mutates anything on a dry run.

Neither pass records a MISS on a dry run either. A miss is a claim that
something the operator had is GONE, and the dgnms defect was exactly a preview
making that claim about a restore that was going to work. On a dry run these
passes report the population SPLIT and nothing else.

What each pass may resolve at preview time is NOT symmetric, and the asymmetry
is about one question: does the destination state this pass matches against
already exist, or does THIS RESTORE create it?

* **EPG links — resolve the CHANNEL remap, never the GUIDE.** The two are
  different kinds of state and the rule above sorts them cleanly.

  The GUIDE rows this pass matches ``tvg_id`` against are rows the restore ITSELF
  puts there: the EPG-source step runs before channels and waits for Dispatcharr
  to download the guide (``_epg_step_with_download_wait``), and on a dry run that
  wrapper is a pass-through. Reading the destination's guide during a preview
  therefore reads the PRE-restore guide, which on a disaster-recovery target is
  EMPTY. An earlier cut of this module did resolve it, and a 200-channel DR
  preview reported "200 channels restored without an EPG link", named all 200,
  and then the apply restored every one.

  The CHANNEL REMAP is the opposite: this same run's channels importer populates
  it, on a dry run as much as on an apply, so it is state that already exists by
  the time this pass runs. A later cut over-corrected and stopped reading it too,
  and a channel the importer SKIPPED — ``DEPENDENCY_UNRESOLVED``, or the
  ambiguous null-``channel_number`` CONFLICT — has no entry in it, so it was
  classified as a pre-existing channel whose live guide link would be REPLACED.
  An operator previewing a merge with "replace" selected and channel groups
  deselected got a red alert naming their channels for a restore that touches
  none of them. A channel that does not resolve is in NEITHER half of the split
  and is not a miss: it is simply not visible from a preview.

* **Logos — resolve what already exists, plus what this run has decided to
  create.** The ``LOGO`` remap this pass reads is populated during the SAME run
  by the logos importer, which registers a destination id for every archived
  logo it MATCHES against the destination (``importers/logos.py``) on a dry run
  as much as on an apply. For a merge into a live install that matched
  population IS the population, so the preview was already faithful there.

  It was NOT faithful on a FRESH target (bead ``…-dgnms``, drill run 4). Nothing
  matches on an empty destination, so every logo is a would-CREATE, and a
  would-create has no destination id — the importer deliberately registers none,
  because the id an apply mints is not knowable and a fabricated one would
  corrupt every FK resolved through it. The whole population fell out of the
  split and the preview reported ``logo_reattach.created_channels: 0`` for an
  apply that reattached 11 minutes later.

  So the importer now also reports the SOURCE ids it would create
  (``LogoImportResult.would_create_source_ids``) and this pass counts those
  channels too. No id is invented: "this logo will exist" is a decision the same
  run's importer has already taken, which is the same class of already-existing
  state as the CHANNEL remap — and squarely the opposite of the destination
  GUIDE, which no part of the preview has decided anything about. A logo the
  importer REJECTS is not in the set, so it stays out of the split.

----------------------------------------------------------------------------
BEST-EFFORT, NEVER FATAL
----------------------------------------------------------------------------

These passes run after their category's entities already exist. An upstream
error is logged and surfaced (as a report note or a counted miss); it never
raises, never fails the category, and never triggers a rollback of state the
operator would rather keep. Losing a logo must not cost the operator their
channels — the same reasoning that made ``dispatcharr_users`` the one non-fatal
category (bead ``…-y65si``).

Conventions (``docs/style_guide.md`` / ``backend/CLAUDE.md``): ``snake_case``;
Google-style docstrings; lazy ``%`` logging with a ``[DBAS-REATTACH]`` prefix;
only operator-facing names in logs and report fields — never a URL or a secret.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from dbas.archive_keys import (
    ARCHIVE_EPG_SOURCE_NAME_KEY,
    ARCHIVE_EPG_SOURCE_TYPE_KEY,
    ARCHIVE_EPG_TVG_ID_KEY,
    EPG_INDEX_MAX_ROWS,
    as_int as _as_int,
)
from dbas.importers.epg_sources import epg_source_identity
from dbas.restore_contracts import (
    ChannelReattachMode,
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    LogoMissChannel,
    ReattachPopulation,
    RestoreReport,
    SkipReason,
)
from dispatcharr_client import DispatcharrClient

logger = logging.getLogger(__name__)

# Re-exported for callers that already import the archive contract from here.
__all__ = [
    "ARCHIVE_EPG_TVG_ID_KEY",
    "CHANNEL_GROUPS_NOT_CHECKED_NOTE",
    "EPG_INDEX_MAX_ROWS",
    "reattach_channel_logos",
    "reattach_epg_links",
    "reattach_profile_memberships",
    "reconcile_channel_groups",
]

# Shown in a drift row when a channel belongs to no group on one side. A NAME is
# what these rows carry, and "no group" is a real state, not a missing value.
_NO_GROUP_LABEL = "no group"

# What the report says when :func:`reconcile_channel_groups` never ran because
# the operator deselected the channel-groups category (bead ``…-r1ei7``).
#
# The pass CANNOT run in that state — no archived group resolves through the
# remap, so every matched channel would report drift against a group this
# restore was never asked to touch — but staying silent leaves
# ``channel_group_drift = 0`` to be read as "no drift found" when nothing was
# ever examined. That is the same ambiguity class as an OMITTED preview category
# (bead ``…-tddmw``), and it gets the same answer: say so, in one sentence, in
# every surface the count itself reaches.
#
# ONE string, used verbatim by the restore-complete panel and by the task
# one-liner, so the two can never say different things about the same run. It is
# a complete sentence rather than a count phrase because it is a caveat, not an
# action item — nothing about it is a number the operator can act on.
CHANNEL_GROUPS_NOT_CHECKED_NOTE = (
    "Channel grouping was not checked: the channel groups category was not "
    "selected for this restore, so no group drift was looked for."
)


def _channel_label(archive_channel: dict) -> str:
    """Operator-facing identifier for a channel — its name, never a secret."""
    name = archive_channel.get("name")
    return str(name) if name else "<unknown>"


def _is_preserved(
    source_channel_id: int | None,
    *,
    mode: ChannelReattachMode,
    created_source_ids: set[int] | None,
    remap: IdRemapTable,
) -> bool:
    """Whether this archived channel must be left alone by a reattach pass.

    True only in :attr:`ChannelReattachMode.PRESERVE` for a channel this restore
    did NOT create. ``created_source_ids`` is the set of ARCHIVE (source) ids the
    channels importer created or, on a dry run, would create; source ids are used
    rather than destination ids because a dry run's provisional destination id is
    not the id an apply would mint, and the split has to read identically in both
    modes.

    Two deliberate FALSE cases, both "we cannot prove we did not create it, so we
    must not claim we preserved it" (PR review round 2, findings 4 and 6):

    * ``source_channel_id`` is ``None`` — the archived row carried no id this
      module's coercion accepts, so it is not IN ``created_source_ids`` for a
      reason that has nothing to do with who created the channel. Preserving on
      that would put "we left your existing channel alone" in the report about a
      channel THIS RESTORE MADE. Returning False sends it down the normal path,
      where its unresolvable destination id becomes a counted, named miss — the
      behaviour before any of this existed.
    * ``created_source_ids`` is ``None`` — the caller has no population
      information at all. This is now only reachable from a test that passes it
      explicitly; the parameter is required on both passes precisely so a
      forgotten argument cannot silently disable a safety default.

    And a third (bead ``…-o742t``): the channel has no ``CHANNEL`` remap entry.
    Only a channel the channels importer REFUSED gets here that way (the
    ambiguous null-``channel_number`` CONFLICT, or ``DEPENDENCY_UNRESOLVED``);
    a matched or created channel is always remapped. Such a row was never
    identified with any destination channel, so "left your existing channel
    alone" would name a channel that may not exist. Returning False sends it
    down the same path OVERWRITE takes: out of the split, and on an apply a
    counted, named miss.
    """
    if mode is not ChannelReattachMode.PRESERVE:
        return False
    if created_source_ids is None:
        return False
    if source_channel_id is None:
        return False
    if remap.resolve(EntityType.CHANNEL, source_channel_id) is None:
        return False
    return source_channel_id not in created_source_ids


# ---------------------------------------------------------------------------
# The OVERWRITE baseline check (bead …-zyp63)
# ---------------------------------------------------------------------------
#
# The jjjnh/dtv8p rule, as wbqlf applied it to the pipeline: a write to a channel
# this run did NOT create compares against the value the run planned from, and
# does not overwrite a change somebody else made after that read. The baseline
# is the destination row the channels importer matched
# (``matched_existing_channels``), the one place this restore reads it. The sync
# path runs OVERWRITE on every cycle, and before this check a converged replica
# had its logo and guide link rewritten every cycle while CHANNEL said
# ``identical``.
#
# A channel this run CREATED is exempt, as hjtln.6 exempts same-run number
# writes: the create payload dropped both references, and nobody else has had a
# chance to set them.

# Verdicts. ``_WRITE`` is the only one that PATCHes.
_WRITE = "write"
_UNCHANGED = "unchanged"
_CHANGED_SINCE_READ = "changed_since_read"
_UNVERIFIABLE = "unverifiable"

# Foreign-key fields, compared through ``as_int``. That coercion is STRICT (it
# accepts only a real ``int``, never a numeric string or a bool), so it does not
# make ``"7"`` equal ``7``; it only keeps a bool from passing for an id.
_ID_FIELDS = frozenset({"logo_id", "epg_data_id"})

# Text fields where an empty string and ``None`` both mean "not set". ECM's
# channel PATCH leaves ``tvg_id`` null while an archive or Dispatcharr row can
# carry ``""``; treating them as different rewrote the field every sync cycle.
_BLANK_EQUALS_NULL_FIELDS = frozenset({"tvg_id"})


def _same_value(field: str, current, wanted) -> bool:
    """Whether a destination field already holds the value a write would set."""
    if field in _ID_FIELDS:
        current_id, wanted_id = _as_int(current), _as_int(wanted)
        if current_id is not None and wanted_id is not None:
            return current_id == wanted_id
        # At least one side is not an id (None, a string, a bool, ...). Compare
        # raw, and only within one type, so two different non-int values never
        # collapse to ``None == None`` and ``True`` never equals ``1``.
        return type(current) is type(wanted) and current == wanted
    if field in _BLANK_EQUALS_NULL_FIELDS:
        return (None if current == "" else current) == (None if wanted == "" else wanted)
    return current == wanted


def _holds(row: dict, wanted: dict) -> bool:
    """Whether ``row`` already carries every field of ``wanted``."""
    return all(_same_value(key, row.get(key), value) for key, value in wanted.items())


def _planned_verdict(
    matched: dict[int, dict],
    source_channel_id: int | None,
    wanted: dict | None,
) -> str:
    """A dry run's verdict, from the plan read alone (a preview reads nothing).

    ``wanted`` is ``None`` when the target value is not knowable on a preview (a
    logo the apply will create, or a guide row the restore downloads), so the
    channel can only be predicted as a write.
    """
    baseline = matched.get(source_channel_id) if source_channel_id is not None else None
    if not isinstance(baseline, dict):
        return _UNVERIFIABLE
    if wanted is not None and _holds(baseline, wanted):
        return _UNCHANGED
    return _WRITE


async def _baseline_verdict(
    *,
    client: DispatcharrClient,
    matched: dict[int, dict],
    source_channel_id: int | None,
    dest_channel_id: int,
    wanted: dict,
    label: str,
) -> str:
    """Decide whether an apply may write ``wanted`` onto a pre-existing channel.

    The plan's row answers the common case without a request: a channel already
    holding the archive's value is ``_UNCHANGED``. Otherwise the channel is
    re-read just before the write. If it now holds the archive's value it is
    ``_UNCHANGED``; if it no longer holds what the plan read, somebody else
    changed it and it is ``_CHANGED_SINCE_READ``. A channel with no plan row, or
    one that cannot be re-read, is ``_UNVERIFIABLE`` and refused rather than
    assumed. Dispatcharr has no conditional write, so a change landing between
    this read and the PATCH is still lost.
    """
    baseline = matched.get(source_channel_id) if source_channel_id is not None else None
    if not isinstance(baseline, dict):
        logger.warning(
            "[DBAS-REATTACH] Not writing channel '%s' (id=%s): this run has no "
            "record of its value to check against.",
            label, dest_channel_id,
        )
        return _UNVERIFIABLE
    if _holds(baseline, wanted):
        return _UNCHANGED
    try:
        fresh = await client.get_channel(dest_channel_id)
    except Exception as exc:  # noqa: BLE001 - every read failure refuses the write
        # TYPE only: an httpx error's str() embeds the request URL.
        logger.warning(
            "[DBAS-REATTACH] Not writing channel '%s' (id=%s): re-read failed: %s",
            label, dest_channel_id, type(exc).__name__,
        )
        return _UNVERIFIABLE
    if not isinstance(fresh, dict):
        logger.warning(
            "[DBAS-REATTACH] Not writing channel '%s' (id=%s): re-read returned "
            "no channel.",
            label, dest_channel_id,
        )
        return _UNVERIFIABLE
    if _holds(fresh, wanted):
        return _UNCHANGED
    if not _holds(fresh, {key: baseline.get(key) for key in wanted}):
        logger.warning(
            "[DBAS-REATTACH] Left channel '%s' (id=%s) as found: it changed on "
            "the destination after this run read it.",
            label, dest_channel_id,
        )
        return _CHANGED_SINCE_READ
    return _WRITE


def _epg_write_proven(archive_channel: dict, baseline: dict) -> bool:
    """Whether the plan read alone proves the apply will rewrite this link.

    For a dry run, which never resolves the destination guide row. Two cases
    are provable without it: the channel has no link at all (the relink always
    writes a non-null ``epg_data_id``), or the relink writes a ``tvg_id`` the
    channel does not hold. Anything else may already be current.
    """
    if _as_int(baseline.get("epg_data_id")) is None:
        return True
    return "tvg_id" in archive_channel and not _same_value(
        "tvg_id", baseline.get("tvg_id"), archive_channel["tvg_id"]
    )


def _count_channel_rewrite(
    report: RestoreReport, source_channel_id: int | None, *, is_dry_run: bool
) -> None:
    """Move a matched channel from CHANNEL ``identical`` to ``updated``, once.

    The channels importer counted the channel ``ALREADY_EXISTS_IDENTICAL``
    before any reattach pass ran. A real rewrite makes that wrong, so the skip
    row is removed and the channel counted as updated. A channel with no such
    row was already counted as updated (a stream-list rewrite, or the other
    reattach pass), so it is not counted twice.
    """
    if source_channel_id is None:
        return
    cat = report.category(EntityType.CHANNEL)
    for index, detail in enumerate(cat.skip_details):
        if (
            detail.reason == SkipReason.ALREADY_EXISTS_IDENTICAL
            and detail.source_export_id == source_channel_id
        ):
            del cat.skip_details[index]
            if is_dry_run:
                cat.would_skip -= 1
                cat.would_update += 1
            else:
                cat.skipped -= 1
                cat.updated += 1
            return


# ---------------------------------------------------------------------------
# Logos (bead …-dfkbn item 1)
# ---------------------------------------------------------------------------


async def reattach_channel_logos(
    *,
    client: DispatcharrClient,
    report: RestoreReport,
    remap: IdRemapTable,
    archive_channels: list[dict],
    created_source_ids: set[int] | None,
    matched_existing_channels: dict[int, dict] | None,
    mode: ChannelReattachMode = ChannelReattachMode.PRESERVE,
    is_dry_run: bool = False,
    would_create_logo_source_ids: set[int] | None = None,
) -> int:
    """Put each restored channel's archived logo back on it.

    Resolves the archived ``logo_id`` through the ``LOGO`` remap namespace and
    PATCHes it onto the destination channel. A reference that does not resolve
    (the logo's bytes were only ever on the Dispatcharr volume, or its upload was
    rejected) is recorded as a logo MISS naming the affected channel, so the
    aggregate the operator reads is the number of channels left without the logo
    they had rather than a flat ``0``.

    MODE (PR review W1). In :attr:`ChannelReattachMode.PRESERVE` (the default) a
    channel this restore did NOT create keeps whatever logo the operator gave it.
    In :attr:`ChannelReattachMode.OVERWRITE` the archive's logo is applied to it
    too. Either way the split lands in ``report.logo_reattach``.

    DRY RUN. Resolves exactly what the apply resolves, PATCHes nothing, and
    records NO miss. A channel is counted into the split only when BOTH its
    destination id and its logo resolve, which is the same condition the apply
    requires before it touches anything: counting before resolution told the
    operator two channels would be replaced when the apply replaced none.

    A logo the restore will CREATE counts too, via
    ``would_create_logo_source_ids`` (bead ``…-dgnms``, drill run 4). It has no
    destination id yet — the logos importer registers none for a would-create,
    because the id an apply mints is not knowable — but "this logo will exist"
    is a FACT that importer already established, so the preview reports it. This
    used to be the documented LOWER BOUND, and on a FRESH target the bound was
    the whole answer: nothing matches, so every logo is a would-create, and the
    preview reported ``created_channels: 0`` for an apply that reattached 11.
    See the module docstring for why the EPG pass makes the opposite call about
    the destination GUIDE — that is state the restore creates and cannot be read
    early; this is state the SAME RUN's logos importer has already decided.

    Args:
        client: The Dispatcharr API client.
        report: The shared :class:`RestoreReport`.
        remap: The shared :class:`IdRemapTable` (``CHANNEL`` + ``LOGO``).
        archive_channels: The CHANNEL records from the export archive.
        created_source_ids: ARCHIVE ids of the channels this restore created (or,
            on a dry run, would create). REQUIRED, and deliberately not
            defaulted: ``None`` disables preserving entirely, so a forgotten
            argument would silently turn a safety default off (PR review round 2,
            finding 6). Pass ``None`` explicitly to mean "no population
            information".
        mode: What to do about channels this restore did not create.
        is_dry_run: Report the split without mutating anything.
        would_create_logo_source_ids: ARCHIVE (source) logo ids a DRY RUN
            determined the apply would create — from
            :attr:`dbas.importers.logos.LogoImportResult.would_create_source_ids`.
            Read ONLY on a dry run; an apply resolves real destination ids
            through the remap and ignores this entirely.
        matched_existing_channels: ``source id -> destination row`` as the
            channels importer read it (its out-parameter). When given, a write
            to a channel this run did not create is baseline-checked (bead
            ``…-zyp63``): skipped when the channel already holds the archive's
            logo, left as found when its logo changed after that read, and
            counted as a CHANNEL update when it really is rewritten. ``None``
            means the caller has no plan read, and the pass writes as it did
            before the check existed. REQUIRED, and deliberately not
            defaulted, for the same reason as ``created_source_ids``: a
            forgotten argument must not silently turn the check off. Pass
            ``None`` explicitly to mean "no plan read".

    Returns:
        The number of channels whose logo was reattached (0 on a dry run).
    """
    population = ReattachPopulation(mode=mode)
    report.logo_reattach = population
    reattached = 0
    # One miss ROW per archived logo, listing every channel it left without a
    # logo. The LogoMissDetail contract counts logos and names channels.
    missed: dict[int, list[LogoMissChannel]] = {}
    # Logos the logos importer already classified "source unavailable" (bead
    # …-v4bh6, GH #1061): the SOURCE could not serve them either, so they were
    # deliberately not re-created. A channel pointing at one is left without a
    # logo on the replica exactly as it effectively is on the source, and that
    # is not a loss — recording it here would put back the miss (and the red
    # banner, and the outcome downgrade) the importer just declined to record.
    source_unavailable = report.logo_source_unavailable_ids()

    for archive_channel in archive_channels or []:
        source_logo_id = _as_int(archive_channel.get("logo_id"))
        if source_logo_id is None:
            continue
        source_channel_id = _as_int(archive_channel.get("id"))
        label = _channel_label(archive_channel)
        was_created = (
            created_source_ids is not None and source_channel_id in created_source_ids
        )

        if _is_preserved(
            source_channel_id,
            mode=mode,
            created_source_ids=created_source_ids,
            remap=remap,
        ):
            population.name_preserved(label)
            continue

        dest_channel_id = (
            remap.resolve(EntityType.CHANNEL, source_channel_id)
            if source_channel_id is not None
            else None
        )
        dest_logo_id = remap.resolve(EntityType.LOGO, source_logo_id)
        # A dry-run-only widening (bead …-dgnms): the logo has no destination id
        # because the apply has not created it yet, but the logos importer has
        # already decided it WILL. Never consulted on an apply, where
        # ``dest_logo_id`` is the real, minted id and the only thing PATCHable.
        would_be_created = (
            is_dry_run
            and dest_logo_id is None
            and would_create_logo_source_ids is not None
            and source_logo_id in would_create_logo_source_ids
        )
        if (dest_logo_id is None and not would_be_created) or dest_channel_id is None:
            # A dry run records NO miss: the logos importer has not uploaded yet,
            # so an unresolved reference here is "not visible from a preview",
            # not "the operator lost this". Claiming otherwise is the dgnms
            # defect. The channel simply stays out of the split. A logo the
            # source could not serve is not a miss on either run (…-v4bh6).
            if not is_dry_run and not (
                dest_logo_id is None and source_logo_id in source_unavailable
            ):
                missed.setdefault(source_logo_id, []).append(
                    LogoMissChannel(channel_id=dest_channel_id, name=label)
                )
            continue

        # Baseline check for a channel this run did not create (…-zyp63).
        checked = matched_existing_channels is not None and not was_created
        if checked:
            if is_dry_run:
                # A would-create logo has no id yet, so it cannot already be on
                # the channel: predicted as a write.
                verdict = _planned_verdict(
                    matched_existing_channels,
                    source_channel_id,
                    None if dest_logo_id is None else {"logo_id": dest_logo_id},
                )
            else:
                verdict = await _baseline_verdict(
                    client=client,
                    matched=matched_existing_channels,
                    source_channel_id=source_channel_id,
                    dest_channel_id=dest_channel_id,
                    wanted={"logo_id": dest_logo_id},
                    label=label,
                )
            if verdict == _UNCHANGED:
                population.unchanged_channels += 1
                continue
            if verdict == _CHANGED_SINCE_READ:
                population.name_changed_since_read(label)
                continue
            if verdict == _UNVERIFIABLE:
                # The archive's logo did not land and nothing shows the
                # channel's own is newer: the same counted miss a rejected write
                # gets. A preview records no miss (the dgnms rule).
                if not is_dry_run:
                    missed.setdefault(source_logo_id, []).append(
                        LogoMissChannel(channel_id=dest_channel_id, name=label)
                    )
                continue

        if is_dry_run:
            # Resolvable, so the apply WOULD reattach it. Count the split and
            # stop: a preview mutates nothing.
            if was_created:
                population.created_channels += 1
            else:
                population.name_existing(label)
                if checked:
                    _count_channel_rewrite(report, source_channel_id, is_dry_run=True)
            continue

        try:
            await client.update_channel(dest_channel_id, {"logo_id": dest_logo_id})
        except Exception as exc:  # noqa: BLE001 - per-channel containment
            # TYPE only (PR review W4): an httpx error's str() embeds the full
            # request URL, and a Dispatcharr URL is not a thing this log may
            # carry. The channel is already named; the type is the diagnosis.
            logger.warning(
                "[DBAS-REATTACH] Could not reattach the logo for channel '%s' "
                "(id=%s): %s",
                label, dest_channel_id, type(exc).__name__,
            )
            missed.setdefault(source_logo_id, []).append(
                LogoMissChannel(channel_id=dest_channel_id, name=label)
            )
            continue
        reattached += 1
        if was_created:
            population.created_channels += 1
        else:
            population.name_existing(label)
            if checked:
                _count_channel_rewrite(report, source_channel_id, is_dry_run=False)

    for source_logo_id, channels in missed.items():
        # This pass never sees the archived logo's NAME — only the reference on
        # the channel — so the label is composed from the id and declares itself
        # synthetic (bead …-k2r7m). When the logos importer already reported the
        # same logo lost, its row keeps the operator-facing name and absorbs
        # these channels instead of a second row appearing under this label.
        report.record_logo_miss(
            label="logo #%d (archived)" % source_logo_id,
            source_export_id=source_logo_id,
            channels=channels,
            label_is_synthetic=True,
        )

    if missed:
        logger.warning(
            "[DBAS-REATTACH] %d archived logo(s) could not be reinstated, "
            "affecting %d channel(s).",
            len(missed),
            sum(len(v) for v in missed.values()),
        )
    if population.preserved_channels:
        logger.info(
            "[DBAS-REATTACH] Left the logo of %d pre-existing channel(s) alone "
            "(mode=%s).",
            population.preserved_channels, mode.value,
        )
    logger.info(
        "[DBAS-REATTACH] Reattached %d channel logo(s) (dry_run=%s; %d created, "
        "%d pre-existing, %d already current, %d changed since read).",
        reattached, is_dry_run, population.created_channels,
        population.existing_channels, population.unchanged_channels,
        population.changed_since_read_channels,
    )
    return reattached


# ---------------------------------------------------------------------------
# EPG links (bead …-dfkbn item 2)
# ---------------------------------------------------------------------------


@dataclass
class _GuideIndex:
    """The destination's guide rows and EPG sources, read once per pass.

    ``by_tvg_id`` maps a normalized ``tvg_id`` to ``{row id: source id}`` for
    EVERY row carrying it, duplicates included: whether a duplicate matters
    depends on which source the channel used, so it is decided per channel.
    """

    rows_readable: bool = False
    by_tvg_id: dict[str, dict[int, int | None]] = field(default_factory=dict)
    rows_per_source: dict[int, int] = field(default_factory=dict)
    row_source: dict[int, int | None] = field(default_factory=dict)
    sources_readable: bool = False
    sources_by_identity: dict[tuple, list[int]] = field(default_factory=dict)
    source_names: dict[int, str] = field(default_factory=dict)

    def source_label(self, source_id: int | None) -> str:
        """A source's operator-facing name, for reports."""
        if source_id is None:
            return "no EPG source"
        return self.source_names.get(source_id) or "an unnamed EPG source"


@dataclass
class _GuideMatch:
    """Where one channel's link resolved, or why it did not."""

    row_id: int | None = None
    source_id: int | None = None
    reason: str = ""


async def _guide_index(client: DispatcharrClient) -> _GuideIndex:
    """Read the destination guide rows and EPG sources for the relink.

    Never raises. An unreadable guide leaves ``rows_readable`` false, which
    turns every link into an honest, counted miss rather than a crash. An
    unreadable source list leaves ``sources_readable`` false, which refuses
    every link that names its source: guessing a source is the defect this
    index exists to prevent.
    """
    index = _GuideIndex()
    try:
        rows = await client.get_epg_data(max_results=EPG_INDEX_MAX_ROWS)
    except Exception as exc:  # noqa: BLE001 - best-effort post-create pass
        # TYPE only (PR review W4): an httpx error's str() embeds the request URL.
        logger.warning(
            "[DBAS-REATTACH] Could not list destination EPG data: %s",
            type(exc).__name__,
        )
        rows = None
    if rows is not None and len(rows or []) >= EPG_INDEX_MAX_ROWS:
        logger.warning(
            "[DBAS-REATTACH] Destination EPG data hit the %d-row read ceiling; "
            "link identity is incomplete, so no channel EPG links were applied.",
            EPG_INDEX_MAX_ROWS,
        )
        rows = None
    if rows is not None:
        index.rows_readable = True
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            row_id = _as_int(row.get("id"))
            if row_id is None:
                continue
            source_id = _as_int(row.get("epg_source"))
            index.row_source[row_id] = source_id
            if source_id is not None:
                index.rows_per_source[source_id] = (
                    index.rows_per_source.get(source_id, 0) + 1
                )
            tvg_id = row.get("tvg_id")
            if not isinstance(tvg_id, str):
                continue
            key = tvg_id.strip().lower()
            if key:
                index.by_tvg_id.setdefault(key, {})[row_id] = source_id

    try:
        sources = await client.get_epg_sources()
    except Exception as exc:  # noqa: BLE001 - best-effort post-create pass
        logger.warning(
            "[DBAS-REATTACH] Could not list destination EPG sources: %s",
            type(exc).__name__,
        )
        sources = None
    if isinstance(sources, list):
        index.sources_readable = True
        for source in sources:
            if not isinstance(source, dict):
                continue
            source_id = _as_int(source.get("id"))
            if source_id is None:
                continue
            name = source.get("name")
            if isinstance(name, str) and name.strip():
                index.source_names[source_id] = name.strip()
            identity = epg_source_identity(source)
            if identity[1] is not None:
                index.sources_by_identity.setdefault(identity, []).append(source_id)
    return index


def _archived_source_name(archive_channel: dict) -> str:
    """The name of the EPG source the channel used on the source, or ""."""
    raw = archive_channel.get(ARCHIVE_EPG_SOURCE_NAME_KEY)
    return raw.strip() if isinstance(raw, str) else ""


def _resolve_guide_row(
    index: _GuideIndex, archive_channel: dict, tvg_id: str
) -> _GuideMatch:
    """Find the destination guide row one archived channel links to.

    When the archive names the channel's EPG source, the ``tvg_id`` is looked
    up in THAT source on the destination and nowhere else. A source that is
    missing, has not loaded its guide yet, lacks the id, or holds it more than
    once is reported, never substituted: another source carrying the same id
    is a different guide, and linking to it is the silent wrong answer.

    An archive that does not name the source (a backup from before the source
    was recorded) keeps the earlier rule: link only when exactly one row on
    the whole destination carries the id, and otherwise say which sources hold
    it.
    """
    source_name = _archived_source_name(archive_channel)
    if not tvg_id:
        return _GuideMatch(
            reason="the source instance did not record which guide entry this "
            "channel uses"
        )
    if not index.rows_readable:
        return _GuideMatch(reason="this instance's guide data could not be read")
    candidates = index.by_tvg_id.get(tvg_id.lower(), {})

    if source_name:
        if not index.sources_readable:
            return _GuideMatch(
                reason="this instance's EPG source list could not be read"
            )
        identity = epg_source_identity(
            {
                "source_type": archive_channel.get(ARCHIVE_EPG_SOURCE_TYPE_KEY),
                "name": source_name,
            }
        )
        source_ids = index.sources_by_identity.get(identity, [])
        if not source_ids:
            return _GuideMatch(
                reason="EPG source '%s' is not on this instance" % source_name
            )
        if len(source_ids) > 1:
            return _GuideMatch(
                reason="more than one EPG source on this instance is named '%s'"
                % source_name
            )
        source_id = source_ids[0]
        in_source = [row for row, owner in candidates.items() if owner == source_id]
        if len(in_source) == 1:
            return _GuideMatch(row_id=in_source[0], source_id=source_id)
        if in_source:
            return _GuideMatch(
                reason="EPG source '%s' has more than one entry for guide ID '%s'"
                % (source_name, tvg_id)
            )
        if not index.rows_per_source.get(source_id):
            return _GuideMatch(
                reason="EPG source '%s' has no guide data on this instance yet; "
                "the channel is linked once it has loaded" % source_name
            )
        return _GuideMatch(
            reason="EPG source '%s' has no entry for guide ID '%s'"
            % (source_name, tvg_id)
        )

    if len(candidates) == 1:
        row_id, source_id = next(iter(candidates.items()))
        return _GuideMatch(row_id=row_id, source_id=source_id)
    if not candidates:
        return _GuideMatch(
            reason="no EPG source on this instance has guide ID '%s'" % tvg_id
        )
    holders = ", ".join(
        sorted({index.source_label(owner) for owner in candidates.values()})
    )
    return _GuideMatch(
        reason="guide ID '%s' has more than one entry on this instance (%s), "
        "and the source instance did not record which EPG source the channel "
        "used" % (tvg_id, holders)
    )


def _link_tvg_id(
    archive_channel: dict, *, allow_channel_fallback: bool = True
) -> str:
    """The natural key to relink this archived channel by, trimmed (may be "").

    PREFERS :data:`ARCHIVE_EPG_TVG_ID_KEY`, the tvg_id the backup producer read
    off the EPG-DATA ROW the channel pointed at, which is the identity of the
    LINK. Falls back to the channel's own ``tvg_id`` field, which is the only
    thing an OLD artifact carries and is what this pass always used before.

    The preference order matters and is not arbitrary: the two can legitimately
    DISAGREE (an operator can link a channel to a guide row whose tvg_id differs
    from the one the channel's own field advertises), and in that case the row
    the operator actually linked is the one to restore. The channel's own
    ``tvg_id`` remains its own field and is restored to the channel untouched by
    the channel create. This pass only reads it, never writes it.
    """
    keys = (
        (ARCHIVE_EPG_TVG_ID_KEY, "tvg_id")
        if allow_channel_fallback
        else (ARCHIVE_EPG_TVG_ID_KEY,)
    )
    for key in keys:
        raw = archive_channel.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _relink_payload(archive_channel: dict, dest_epg_id: int) -> dict:
    """The PATCH that restores BOTH halves of a channel's guide link.

    ``epg_data_id`` is the LINK; the channel's own ``tvg_id`` is what the channel
    ADVERTISES, and downstream M3U/XMLTV output plus any later EPG re-match are
    keyed on the latter. Restoring only the link leaves the channel internally
    inconsistent — drill run 2026-08-08-run17 (bead ``…-qka89``) measured a
    ``replace`` restore putting ``epg_data_id=3425`` back while the operator's
    ``tvg_id='KERA-DT2(HD06)(KERADT2).us'`` survived, so the channel resolved to
    one guide row and advertised another. ECM's own Edit Channel modal writes
    both fields together when an operator picks a guide row; only this path was
    asymmetric.

    The channel's OWN field is restored from the channel's OWN archived field,
    NEVER from :data:`ARCHIVE_EPG_TVG_ID_KEY`. The two are allowed to disagree
    (see :func:`_link_tvg_id`): the resolved key identifies the ROW the operator
    linked, while ``tvg_id`` is the channel's advertised id, and overwriting one
    with the other would restore a value the backup never held.

    An artifact with no ``tvg_id`` key at all carries no archived value, so the
    payload stays link-only rather than inventing a ``None``. A key that is
    PRESENT is written verbatim — including an empty/``None`` value, which is a
    real archived state (ECM's channel PATCH leaves ``tvg_id`` unset) and is the
    same thing the channel CREATE path writes for a channel this restore makes.

    ``tvc_guide_stationid`` is deliberately absent — see the module docstring's
    "WHAT THE RELINK WRITES" note.
    """
    payload: dict = {"epg_data_id": dest_epg_id}
    if "tvg_id" in archive_channel:
        payload["tvg_id"] = archive_channel["tvg_id"]
    return payload


def _record_wrong_source_correction(
    report: RestoreReport,
    *,
    index: _GuideIndex,
    baseline,
    match: _GuideMatch,
    source_name: str,
    label: str,
    dest_channel_id: int,
) -> None:
    """Count a rewrite that moved a channel off another source's guide row.

    Only where the archive names the channel's source: without it there is no
    "right" source to have been wrong about. A previous link to a row this run
    cannot place (deleted, or in no source) is an ordinary relink, not a
    correction.
    """
    if not source_name or not isinstance(baseline, dict):
        return
    previous_row = _as_int(baseline.get("epg_data_id"))
    if previous_row is None:
        return
    previous_source = index.row_source.get(previous_row)
    if previous_source is None or previous_source == match.source_id:
        return
    report.record_epg_link_corrected(
        name=label,
        channel_id=dest_channel_id,
        from_epg_source=index.source_label(previous_source),
        to_epg_source=index.source_label(match.source_id),
    )


async def reattach_epg_links(
    *,
    client: DispatcharrClient,
    report: RestoreReport,
    remap: IdRemapTable,
    archive_channels: list[dict],
    created_source_ids: set[int] | None,
    matched_existing_channels: dict[int, dict] | None,
    mode: ChannelReattachMode = ChannelReattachMode.PRESERVE,
    is_dry_run: bool = False,
    allow_channel_tvg_id_fallback: bool = True,
) -> int:
    """Reconnect each restored channel to its EPG row via the archived tvg_id.

    Only channels that HAD a link in the archive are considered: a channel with
    no archived ``epg_data_id`` was unlinked on the source too, and linking it
    now would be inventing state the operator never had.

    MODE (PR review W1). In :attr:`ChannelReattachMode.PRESERVE` (the default) a
    channel this restore did NOT create keeps the EPG link the operator gave it;
    in :attr:`ChannelReattachMode.OVERWRITE` the archived link is applied to it
    too. The split lands in ``report.epg_link_reattach`` either way.

    DRY RUN — SPLIT ONLY, and this pass resolves NOTHING (PR review round 2, the
    blocking finding). The guide rows it matches ``tvg_id`` against are rows the
    RESTORE ITSELF creates: EPG sources are restored and downloaded before
    channels, and on a dry run that download wrapper is a pass-through. Reading
    the destination guide during a preview therefore reads the PRE-restore guide,
    which on a disaster-recovery target is empty. An earlier cut of this function
    did resolve here, and a measured 2-channel DR preview reported
    ``epg_links_unrestored=2`` naming both channels while the apply relinked both
    — the dgnms class, on the very pass this changeset added to the dry run. So a
    preview partitions preserved-vs-actionable, which needs no destination state,
    and reports that. It never fetches the index, never records a miss, and the
    ``created`` / ``existing`` counts it reports are what the apply will act on.

    Args:
        client: The Dispatcharr API client.
        report: The shared :class:`RestoreReport`.
        remap: The shared :class:`IdRemapTable` (``CHANNEL``).
        archive_channels: The CHANNEL records from the export archive.
        created_source_ids: ARCHIVE ids of the channels this restore created (or,
            on a dry run, would create). REQUIRED, and deliberately not
            defaulted: ``None`` disables preserving entirely, so a forgotten
            argument would silently turn a safety default off (PR review round 2,
            finding 6). Pass ``None`` explicitly to mean "no population
            information".
        mode: What to do about channels this restore did not create.
        is_dry_run: Report the split without reading or writing anything.
        allow_channel_tvg_id_fallback: Accept the channel row's own ``tvg_id``
            for legacy artifacts without a stamped link key. Live sync disables
            this because the channel field is not provenance for its EPG link.
        matched_existing_channels: ``source id -> destination row`` as the
            channels importer read it. When given, a relink of a channel this
            run did not create is baseline-checked on BOTH fields the PATCH
            writes (bead ``…-zyp63``), exactly as the logo pass does. A dry run
            cannot tell an already-current link from a stale one, because it
            never resolves the guide row (see above), so its ``existing`` count
            is an upper bound: the apply may report some of those channels as
            ``unchanged_channels`` instead. The CHANNEL category is NOT an
            upper bound: a preview moves a channel to "would update" only when
            the plan read proves the write (:func:`_epg_write_proven`), so it
            matches the apply on a converged replica. ``None`` means no plan read; the
            pass writes as it did before the check existed. REQUIRED and not
            defaulted, like ``created_source_ids``; pass ``None`` explicitly.

    Returns:
        The number of channels relinked (the WOULD-BE number on a dry run).
    """
    population = ReattachPopulation(mode=mode)
    report.epg_link_reattach = population

    wanted = [
        ch
        for ch in archive_channels or []
        if _as_int(ch.get("epg_data_id")) is not None
    ]
    if not wanted:
        return 0

    # Partition BEFORE the fetch: when every linked channel is preserved there is
    # nothing left to resolve, and the guide fetch would be pure cost.
    actionable = []
    for archive_channel in wanted:
        source_channel_id = _as_int(archive_channel.get("id"))
        if _is_preserved(
            source_channel_id,
            mode=mode,
            created_source_ids=created_source_ids,
            remap=remap,
        ):
            population.name_preserved(_channel_label(archive_channel))
            continue
        actionable.append((archive_channel, source_channel_id))

    if not actionable:
        logger.info(
            "[DBAS-REATTACH] Left the EPG link of %d pre-existing channel(s) "
            "alone (mode=%s); nothing to relink.",
            population.preserved_channels, mode.value,
        )
        return 0

    if is_dry_run:
        # The destination GUIDE is not readable as a prediction here (see the
        # docstring): the restore is what puts those rows there. The CHANNEL
        # REMAP is a different kind of state and IS readable — this same run's
        # channels importer populates it, on a dry run as much as on an apply,
        # which is the identical justification the logo pass resolves under.
        #
        # A channel the importer SKIPPED has no entry in it, and skipping the
        # resolve here classified every such channel as a pre-existing channel
        # whose live guide link would be REPLACED. Two reachable producers, both
        # ordinary: ``DEPENDENCY_UNRESOLVED`` (the operator deselected
        # ``channel_groups``, or a group create failed) and the ambiguous
        # null-``channel_number`` CONFLICT. An operator previewing a merge with
        # "replace" selected and groups deselected got a red alert naming their
        # channels for a restore that touches none of them.
        for archive_channel, source_channel_id in actionable:
            dest_channel_id = (
                remap.resolve(EntityType.CHANNEL, source_channel_id)
                if source_channel_id is not None
                else None
            )
            if dest_channel_id is None:
                # Not visible from a preview, so it is neither a split entry nor
                # a miss. The apply reaches the same verdict by a different road:
                # an unresolvable destination id there is a counted, NAMED miss,
                # and a miss is never in the split.
                continue
            if created_source_ids is not None and source_channel_id in created_source_ids:
                population.created_channels += 1
                continue
            if matched_existing_channels is not None:
                baseline = matched_existing_channels.get(source_channel_id)
                if not isinstance(baseline, dict):
                    # No baseline: the apply refuses it, so it is not predicted.
                    continue
                # The guide row is not resolvable here, so the preview cannot tell
                # an already-current link from a stale one. CHANNEL is moved to
                # "would update" only when the plan read PROVES a write (review
                # S1): otherwise a converged replica previewed as "would update"
                # while the apply left it "identical", the dgnms class.
                if _epg_write_proven(archive_channel, baseline):
                    _count_channel_rewrite(report, source_channel_id, is_dry_run=True)
            population.name_existing(_channel_label(archive_channel))
        would_relink = population.created_channels + population.existing_channels
        logger.info(
            "[DBAS-REATTACH] Dry run: %d channel EPG link(s) would be applied "
            "(%d created, %d pre-existing), %d left alone (mode=%s).",
            would_relink, population.created_channels,
            population.existing_channels, population.preserved_channels,
            mode.value,
        )
        return would_relink

    index = await _guide_index(client)
    relinked = 0

    for archive_channel, source_channel_id in actionable:
        label = _channel_label(archive_channel)
        dest_channel_id = (
            remap.resolve(EntityType.CHANNEL, source_channel_id)
            if source_channel_id is not None
            else None
        )
        tvg_id = _link_tvg_id(
            archive_channel,
            allow_channel_fallback=allow_channel_tvg_id_fallback,
        )
        source_name = _archived_source_name(archive_channel)
        was_created = (
            created_source_ids is not None and source_channel_id in created_source_ids
        )

        if dest_channel_id is None:
            report.record_epg_link_unrestored(
                name=label, channel_id=None, tvg_id=tvg_id, epg_source=source_name,
                reason="the channel was not restored to this instance",
            )
            continue
        match = _resolve_guide_row(index, archive_channel, tvg_id)
        if match.row_id is None:
            report.record_epg_link_unrestored(
                name=label, channel_id=dest_channel_id, tvg_id=tvg_id,
                epg_source=source_name, reason=match.reason,
            )
            continue
        dest_epg_id = match.row_id

        payload = _relink_payload(archive_channel, dest_epg_id)
        # Baseline check for a channel this run did not create (…-zyp63).
        checked = matched_existing_channels is not None and not was_created
        if checked:
            verdict = await _baseline_verdict(
                client=client,
                matched=matched_existing_channels,
                source_channel_id=source_channel_id,
                dest_channel_id=dest_channel_id,
                wanted=payload,
                label=label,
            )
            if verdict == _UNCHANGED:
                population.unchanged_channels += 1
                continue
            if verdict == _CHANGED_SINCE_READ:
                population.name_changed_since_read(label)
                continue
            if verdict == _UNVERIFIABLE:
                report.record_epg_link_unrestored(
                    name=label, channel_id=dest_channel_id, tvg_id=tvg_id,
                    epg_source=source_name,
                    reason="the channel's current link could not be checked "
                    "before replacing it",
                )
                continue

        try:
            await client.update_channel(dest_channel_id, payload)
        except Exception as exc:  # noqa: BLE001 - per-channel containment
            # TYPE only (PR review W4): an httpx error's str() embeds the
            # request URL. The channel is already named in this line.
            logger.warning(
                "[DBAS-REATTACH] Could not relink channel '%s' (id=%s) to its "
                "EPG row: %s",
                label, dest_channel_id, type(exc).__name__,
            )
            report.record_epg_link_unrestored(
                name=label, channel_id=dest_channel_id, tvg_id=tvg_id,
                epg_source=source_name,
                reason="the channel could not be updated",
            )
            continue
        relinked += 1
        if was_created:
            population.created_channels += 1
        else:
            population.name_existing(label)
            if checked:
                _count_channel_rewrite(report, source_channel_id, is_dry_run=False)
                _record_wrong_source_correction(
                    report,
                    index=index,
                    baseline=matched_existing_channels.get(source_channel_id),
                    match=match,
                    source_name=source_name,
                    label=label,
                    dest_channel_id=dest_channel_id,
                )

    if report.epg_links_unrestored:
        logger.warning(
            "[DBAS-REATTACH] %d channel(s) restored WITHOUT their EPG link.",
            report.epg_links_unrestored,
        )
    if report.epg_links_corrected:
        logger.info(
            "[DBAS-REATTACH] Moved %d channel(s) off a guide entry in the wrong "
            "EPG source.",
            report.epg_links_corrected,
        )
    if population.preserved_channels:
        logger.info(
            "[DBAS-REATTACH] Left the EPG link of %d pre-existing channel(s) "
            "alone (mode=%s).",
            population.preserved_channels, mode.value,
        )
    logger.info(
        "[DBAS-REATTACH] Relinked %d channel(s) to EPG data (%d created, "
        "%d pre-existing, %d already current, %d changed since read).",
        relinked, population.created_channels, population.existing_channels,
        population.unchanged_channels, population.changed_since_read_channels,
    )
    return relinked


# ---------------------------------------------------------------------------
# Channel-profile membership (bead …-dfkbn item 3)
# ---------------------------------------------------------------------------


def _archived_enabled_channels(archive_profile: dict) -> set[int] | None:
    """The SOURCE channel ids a profile had ENABLED, or ``None`` if unknown.

    Dispatcharr's ``ChannelProfileSerializer`` exposes ``channels`` as the list
    of ENABLED channel ids (``get_channels`` filters ``enabled=True``), so the
    absence of a channel from that list IS the exclusion. A profile record with
    no ``channels`` key at all carries no selection to restore — distinct from an
    EMPTY list, which is a real "nothing is enabled" selection and must be
    honoured.
    """
    channels = archive_profile.get("channels")
    if not isinstance(channels, list):
        return None
    enabled: set[int] = set()
    for value in channels:
        if isinstance(value, dict):
            value = value.get("id") if "id" in value else value.get("channel")
        as_int = _as_int(value)
        if as_int is not None:
            enabled.add(as_int)
    return enabled


def _profile_name_key(value) -> str | None:
    """A channel profile's cross-instance identity: its NAME, normalized.

    Case-insensitive and whitespace-trimmed, matching
    ``dbas.importers.groups_profiles._norm_name`` — the function that decides
    which destination profile an archived one IS. Comparing by anything else
    here would let this pass and the importer disagree about the same profile.
    """
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    return key or None


async def _destination_enabled_by_profile(
    client: DispatcharrClient,
) -> "dict[str, set[int]] | None":
    """``{profile name key: the channel ids that profile currently ENABLES}``.

    Bead ``…-ukjx5``. The state the membership pass never read, and the reason
    its counter could not tell "we corrected 4 memberships" from "4 memberships
    had drifted". ``ChannelProfileSerializer.channels`` is the ENABLED-channel
    list (0.28.2 and re-confirmed on 0.29.0), so absence from it IS the
    exclusion — the same fact :func:`_archived_enabled_channels` reads on the
    archive side, asked of the destination.

    Keyed by NAME, not by id, and in BOTH the preview and the apply. A profile
    this run would CREATE has only a PROVISIONAL destination id (the archive's
    own), which on a populated destination can collide with a real profile that
    means something else — the identical trap :func:`_group_identity` was written
    to avoid after drill run 12 reported 3 of 7 drifted channels as correct. A
    name that maps to more than one destination profile is DROPPED rather than
    guessed at.

    Returns ``None`` when the destination cannot be read at all — a genuine
    "unknown", which the caller reports rather than papering over.
    """
    try:
        rows = await client.get_channel_profiles()
    except Exception as exc:  # noqa: BLE001 - best-effort; the caller says so
        # TYPE only (PR review W4): an httpx error's str() embeds the request URL.
        logger.warning(
            "[DBAS-REATTACH] Could not list destination channel profiles: %s",
            type(exc).__name__,
        )
        return None
    enabled_by_name: dict[str, set[int]] = {}
    ambiguous: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = _profile_name_key(row.get("name"))
        if key is None:
            continue
        if key in enabled_by_name:
            ambiguous.add(key)
            continue
        enabled_by_name[key] = {
            channel_id
            for value in (row.get("channels") or [])
            if (channel_id := _as_int(value)) is not None
        }
    for key in ambiguous:
        enabled_by_name.pop(key, None)
    return enabled_by_name


async def reattach_profile_memberships(
    *,
    client: DispatcharrClient,
    report: RestoreReport,
    remap: IdRemapTable,
    archive_profiles: list[dict],
    archive_channels: list[dict],
    created_source_ids: set[int] | None = None,
    is_dry_run: bool = False,
) -> int:
    """Re-assert each archived profile's channel selection on the destination.

    For every restored channel, the membership is PATCHed to the archived
    ``enabled`` state. Dispatcharr's single-membership endpoint
    (``PATCH /api/channels/profiles/<p>/channels/<c>/``) CREATES the row when it
    is absent (0.28.2 ``apps/channels/api_views.py``, re-read on 0.29.0 —
    ``UpdateChannelMembershipAPIView.patch`` still creates the missing row at
    ``enabled=False`` and then applies the payload), so this works whether the
    channel create already added it or not.

    A CHANNEL PROFILE IS A RESTRICTION, so the degraded direction is not
    symmetric (bead ``…-38c5a``; the same fail-closed reasoning bead ``…-if05f``
    established for a user's ``channel_profiles`` list). Every way this pass can
    fail to assert a membership leaves Dispatcharr's enable-everything create
    default standing, which is the MAXIMUM exposure — so each of them is either
    corrected toward fewer enabled channels or counted where an operator will
    see it:

    * **The archive does not say what the profile enabled** (no ``channels``
      key at all, as opposed to an empty list, which is a real "nothing is
      enabled" selection). There is no faithful answer, so this DISABLES the
      memberships THIS run created — undoing the enable-everything side effect
      of our own channel creates, never touching a membership an operator set
      on a pre-existing destination channel — and names the profile in
      ``report.notes``. It used to ``continue`` silently, which handed the
      destination an unrestricted copy of a restricting profile.
    * **A membership PATCH the destination refuses** (B rate-limits, so a 429
      here is an ordinary operational event). The channel is left enabled and
      there is nothing this pass can do about it, so it is recorded as a
      CHANNEL_PROFILE failure — ``failed`` + a :class:`FailureDetail` — the same
      structure ``dbas/importers/channels.py`` uses for the same event. That
      forbids a SUCCESS outcome. It does NOT trigger a rollback: this pass runs
      inside the CHANNEL step, whose own category is what the orchestrator
      checks, and rolling a whole cycle back over one throttled PATCH would cost
      more than it saved.

    Only channels THIS restore resolved are touched: a channel that already
    existed on the destination and is not in the archive keeps whatever
    membership the operator gave it.

    WHAT THE COUNTER MEANS: MEMBERSHIPS THAT DRIFTED, NOT ONES WE ASSERTED
    (bead ``…-ukjx5``). The pass PATCHes every membership every cycle — that is
    the fail-closed guarantee above and it is deliberately unchanged — but it
    used to COUNT every flip it asserted, without ever asking what the
    destination already had. On a one-shot restore that is harmless. On a
    SCHEDULED cross-instance sync it meant a fully converged replica reported
    ``profile_membership_drift: 4`` on every cycle, forever: a number that looks
    like a finding, never changes, and trains the operator to ignore the one
    surface that would tell them a profile had genuinely widened.

    So the destination's CURRENT enabled set is read first
    (:func:`_destination_enabled_by_profile`) and a membership is counted only
    when what the destination has DIFFERS from what the archive says. Bead
    ``…-15g1j``'s line, from the other direction: re-asserting a membership that
    was already correct is faithful work, not a shortfall.

    Two things this deliberately does NOT do. It does not narrow what the pass
    WRITES — bead ``…-kcfru``'s rule is that detection and write authority are
    separate concerns, and the assert-everything write is what makes the pass
    idempotent and fail-closed. And it does not decide what the operator is
    SHOWN or whether any of this downgrades an outcome; that is bead
    ``…-posm1``'s.

    DRY RUN (bead ``…-dgnms``, drill run 4). This pass used to be apply-only, so
    a preview reported ``profile_membership_drift: 0`` for an apply that then
    reported 6 — the counter that exists precisely to warn an operator their
    hide-these-channels profile is about to widen was silent in the one place it
    could still be acted on. It is now predicted, from state the preview already
    holds plus the same destination reading the apply takes, and PATCHes nothing.

    The prediction stays EXACT because both branches now run the identical
    expression: a membership is treated as currently enabled when the
    destination's profile enables it, when this run CREATED the channel
    (Dispatcharr adds every new channel to every profile enabled — so a preview
    can predict what the apply is about to walk into), or when the profile is not
    on the destination yet at all. Whatever changes that must still change both
    branches together.

    Args:
        client: The Dispatcharr API client.
        report: The shared :class:`RestoreReport`; each flip away from the
            destination's default is counted as membership DRIFT.
        remap: The shared :class:`IdRemapTable` (``CHANNEL`` + ``CHANNEL_PROFILE``).
        archive_profiles: The CHANNEL_PROFILE records from the export archive.
        archive_channels: The CHANNEL records from the export archive.
        created_source_ids: The source ids of the channels THIS run created.
            Used only by the fail-closed path above, to keep it from touching a
            membership on a channel that already existed on the destination.
        is_dry_run: Report the drift without PATCHing any membership.

    Returns:
        The number of memberships successfully asserted (the WOULD-BE number on
        a dry run).
    """
    asserted = 0
    # ONE destination reading for the whole pass — see the docstring. ``None``
    # is a failed read, which is NOT the same as "the destination enables
    # nothing" and must not be reported as though the pass had measured drift.
    enabled_by_name = await _destination_enabled_by_profile(client)
    if enabled_by_name is None:
        report.notes.append(
            "the destination's current channel-profile memberships could not be "
            "read, so the profile membership count below assumes Dispatcharr's "
            "enable-everything default: it is what this run turned OFF, not what "
            "was measured to have drifted. The memberships were still applied."
        )

    for archive_profile in archive_profiles or []:
        enabled_sources = _archived_enabled_channels(archive_profile)
        # FAIL CLOSED. "The archive never said" is not "the archive said
        # everything" — see the docstring. Treat the selection as empty and
        # restrict the correction to the channels this run created.
        selection_unknown = enabled_sources is None
        if selection_unknown:
            enabled_sources = set()
        source_profile_id = _as_int(archive_profile.get("id"))
        dest_profile_id = (
            remap.resolve(EntityType.CHANNEL_PROFILE, source_profile_id)
            if source_profile_id is not None
            else None
        )
        profile_label = str(archive_profile.get("name") or "<unknown>")
        # What the DESTINATION currently enables for this profile. ``None`` means
        # "not knowable": the profile is not on the destination yet (this run
        # would create it), its name is ambiguous there, or the whole read
        # failed. In every one of those cases the memberships this cycle touches
        # land on Dispatcharr's enable-everything default, so "currently enabled"
        # is the honest reading — and it is also exactly the pre-…-ukjx5
        # behaviour, which keeps a failed read no worse than it used to be.
        name_key = _profile_name_key(archive_profile.get("name"))
        currently_enabled_ids = (
            enabled_by_name.get(name_key)
            if enabled_by_name is not None and name_key is not None
            else None
        )
        if dest_profile_id is None:
            report.notes.append(
                "channel profile '%s' was not restored on this destination, so its "
                "channel selection could not be re-applied." % profile_label
            )
            continue

        # Dispatcharr enables EVERY channel in EVERY profile on create, so the
        # channels the archive EXCLUDED are the ones that silently widened the
        # profile. Track both directions so the drift row says what happened.
        disabled_names: list[str] = []
        enabled_names: list[str] = []

        for archive_channel in archive_channels or []:
            source_channel_id = _as_int(archive_channel.get("id"))
            if source_channel_id is None:
                continue
            dest_channel_id = remap.resolve(EntityType.CHANNEL, source_channel_id)
            if dest_channel_id is None:
                continue
            if selection_unknown and (
                created_source_ids is None
                or source_channel_id not in created_source_ids
            ):
                # Not ours to close down: this channel already existed on the
                # destination and its membership is whatever the operator made
                # it, not a side effect of this run.
                continue
            label = _channel_label(archive_channel)
            should_be_enabled = source_channel_id in enabled_sources
            # THE ONE EXPRESSION BOTH BRANCHES USE (…-ukjx5). A channel this run
            # created is enabled by Dispatcharr on create, whether that create
            # has happened yet (apply) or is about to (preview); an unknown
            # destination set means the same thing for every channel in it.
            currently_enabled = (
                created_source_ids is not None
                and source_channel_id in created_source_ids
            ) or (
                currently_enabled_ids is None
                or dest_channel_id in currently_enabled_ids
            )
            drifted = currently_enabled != should_be_enabled
            if is_dry_run:
                # Predict, never PATCH. Falls through to the same counting below
                # so the preview and the apply can only ever report the same
                # number for the same inputs.
                asserted += 1
                if drifted and not should_be_enabled:
                    disabled_names.append(label)
                elif drifted:
                    enabled_names.append(label)
                continue
            try:
                await client.update_profile_channel(
                    dest_profile_id, dest_channel_id, {"enabled": should_be_enabled}
                )
            except Exception as exc:  # noqa: BLE001 - per-membership containment
                # TYPE only (PR review W4): an httpx error's str() embeds the
                # request URL. Both the channel and the profile are already
                # named in this line, so the type is the only thing missing.
                logger.warning(
                    "[DBAS-REATTACH] Could not set channel '%s' %s in profile '%s': %s",
                    label,
                    "enabled" if should_be_enabled else "disabled",
                    profile_label,
                    type(exc).__name__,
                )
                # COUNTED, not swallowed. A refused DISABLE leaves the channel
                # enabled — the fail-open outcome this pass exists to prevent —
                # and a refused ENABLE leaves the destination's own membership
                # unasserted. Either way the archived selection is NOT on the
                # destination, so the run must not report a clean success.
                # Fetched lazily so a pass that reports nothing does not
                # materialize an empty CHANNEL_PROFILE block on the report.
                profile_cat = report.category(EntityType.CHANNEL_PROFILE)
                profile_cat.failed += 1
                profile_cat.failure_details.append(
                    FailureDetail(
                        reason=FailureReason.UPSTREAM_API_ERROR,
                        label=profile_label,
                        message=(
                            "could not set channel '%s' %s in this profile (%s); "
                            "the destination profile does not match the source's "
                            "channel selection."
                            % (
                                label,
                                "enabled" if should_be_enabled else "disabled",
                                type(exc).__name__,
                            )
                        ),
                        source_export_id=source_profile_id,
                    )
                )
                continue
            asserted += 1
            if drifted and not should_be_enabled:
                # The destination HAD it enabled — Dispatcharr's create default,
                # or someone turned it back on — and the archive says it was
                # excluded. That is the drift that turned a 9-of-12 profile into
                # a 12-of-12 one. A membership that was ALREADY correct is not
                # counted: re-asserting it is faithful work, not a finding
                # (…-ukjx5).
                disabled_names.append(label)
            elif drifted:
                # The mirror: the destination had it OFF and the archive enables
                # it. Recorded in the row's own direction so the operator can see
                # which way the profile had moved.
                enabled_names.append(label)

        if selection_unknown:
            logger.warning(
                "[DBAS-REATTACH] Channel profile '%s' carried no channel "
                "selection; %d membership(s) this run created were DISABLED "
                "rather than left on Dispatcharr's enable-everything default.",
                profile_label,
                len(disabled_names),
            )
            report.notes.append(
                "channel profile '%s' arrived without its channel selection, so "
                "the %d membership(s) this run created were disabled rather than "
                "left enabled — a profile is a restriction, and guessing "
                "'everything' would have widened it. Re-apply the profile's "
                "channel selection on the destination."
                % (profile_label, len(disabled_names))
            )

        report.record_profile_membership_drift(
            name=profile_label,
            profile_id=dest_profile_id,
            channels_disabled=disabled_names,
            channels_enabled=enabled_names,
        )
        if disabled_names:
            logger.warning(
                "[DBAS-REATTACH] Profile '%s': %s %d channel(s) that the "
                "destination had enabled by default.",
                profile_label,
                "would re-exclude" if is_dry_run else "re-excluded",
                len(disabled_names),
            )

    logger.info(
        "[DBAS-REATTACH] Asserted %d channel-profile membership(s) (dry_run=%s).",
        asserted, is_dry_run,
    )
    return asserted


# ---------------------------------------------------------------------------
# Channel -> group membership (bead …-r1ei7)
# ---------------------------------------------------------------------------


def _group_name_index(rows) -> dict[int, str]:
    """``{group id: name}`` for a list of channel-group rows. Never raises."""
    index: dict[int, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        group_id = _as_int(row.get("id"))
        name = row.get("name")
        if group_id is not None and name:
            index[group_id] = str(name)
    return index


def _group_label(group_id: int | None, names: dict[int, str]) -> str:
    """Operator-facing name for a group id — never an id, never a blank."""
    if group_id is None:
        return _NO_GROUP_LABEL
    return names.get(group_id) or "group %d" % group_id


def _group_identity(group_id: int | None, names: dict[int, str]) -> str | None:
    """The cross-instance identity of a group reference: its NAME, or ``None``.

    A channel group's ONLY identity across two instances is its name — that is
    what the restore itself adopts by (kxuj2 contract; ADR-008), and the ids on
    either side are instance-local. Comparing NAMES rather than ids is also the
    only comparison a PREVIEW can make honestly: a group this restore would
    CREATE has no destination id yet, and the provisional id the importers use
    in its place is the archive's own id, which on a populated target can
    collide with a real destination group that means something else entirely.
    (Run 12's target had renamed group 376; comparing ids made a preview report
    3 of the 7 drifted channels as correct.)

    Returns ``None`` when the id resolves to no name — the caller then falls back
    to an id comparison rather than guessing. ``group_id`` of ``None`` is not
    unknown: it is the real state "belongs to no group", and gets its own
    sentinel so two ungrouped channels compare equal.
    """
    if group_id is None:
        return ""
    name = names.get(group_id)
    if not name:
        return None
    return name.strip().lower()


async def reconcile_channel_groups(
    *,
    client: DispatcharrClient,
    report: RestoreReport,
    remap: IdRemapTable,
    archive_channels: list[dict],
    archive_channel_groups: list[dict],
    matched_existing_channels: "dict[int, dict] | None",
    created_source_ids: "set[int] | None",
    mode: ChannelReattachMode = ChannelReattachMode.PRESERVE,
    is_dry_run: bool = False,
) -> int:
    """Report — and under OVERWRITE, restore — each channel's archived group.

    Bead ``…-r1ei7``. A channel that already exists on the destination is matched
    ``ALREADY_EXISTS_IDENTICAL`` and never overwritten (spike ``xp6mp``), so its
    ``channel_group_id`` is never written. On a POPULATED target that means the
    lineup keeps whatever grouping the destination had — and drill run 12
    measured exactly that, in BOTH relink modes, with the restore reporting
    ``outcome=success, failed 0`` and no counter, panel or note mentioning it.
    The counts reconcile perfectly, which is what makes it dangerous.

    WHY THIS RUNS AFTER CHANNELS, NOT INSIDE THE GROUPS IMPORTER. Groups are
    restored BEFORE channels (the hard Phase-2 ordering; ADR-012), and a group's
    membership is not on the group row at all — it is the ``channel_group_id`` on
    each CHANNEL. At group-import time the destination's future membership does
    not exist yet, so there is nothing to compare. The comparison is only
    possible once every channel has been created or matched, which is here.

    MODE. :attr:`ChannelReattachMode.PRESERVE` (the default) REPORTS every
    divergence and PATCHes nothing — the operator merging into a live install
    chose it so their own lineup is left alone, and the "never overwrite an
    existing channel" contract keeps holding. :attr:`ChannelReattachMode.OVERWRITE`
    additionally moves the channel into the archive's group, and STILL records
    what it moved: reconciling silently would trade one invisible outcome for
    another.

    WHAT IS NOT DRIFT. A channel THIS restore created carried the archive's
    (remapped) group in its create payload, so it is correct by construction —
    counting it would report a correction that never happened, and on a fresh
    disaster-recovery target that is every channel. A channel already sitting in
    the archive's group is not news either.

    DRY RUN. Predicts exactly what the apply reports, from the same two inputs
    (the archived ``channel_group_id`` and the destination row the channels
    importer matched), and PATCHes nothing. The number that tells an operator
    what ``replace`` is about to do to their lineup is useless after the fact —
    the ``dgnms`` discipline.

    BEST-EFFORT, NEVER FATAL. An upstream failure is logged (by exception TYPE
    only — an httpx error's ``str()`` embeds the request URL) and the row is
    reported as NOT moved. Nothing here raises or triggers a rollback.

    Args:
        client: The Dispatcharr API client.
        report: The shared :class:`RestoreReport`; each divergence is recorded
            via ``record_channel_group_drift``.
        remap: The shared :class:`IdRemapTable` (``CHANNEL`` + ``CHANNEL_GROUP``).
        archive_channels: The CHANNEL records from the export archive.
        archive_channel_groups: The CHANNEL_GROUP records from the export
            archive — read for their NAMES, so a drift row can say which group
            the archive means rather than quoting an instance-local id.
        matched_existing_channels: ``source id -> the destination row as the
            channels importer found it``, its out-parameter. A channel absent
            from it was not matched against a pre-existing row, so this pass has
            no destination grouping to compare and stays silent about it.
        created_source_ids: ARCHIVE ids this restore created (or would create).
            Excluded — see WHAT IS NOT DRIFT above.
        mode: What to do about a divergence. See MODE above.
        is_dry_run: Report the drift without PATCHing anything.

    Returns:
        The number of channels moved into the archive's group (the WOULD-BE
        number on a dry run; always ``0`` under ``preserve``).
    """
    matched = matched_existing_channels or {}
    created = created_source_ids or set()
    if not matched:
        return 0

    # The destination's group NAMES. Best-effort: a failed read costs the rows
    # their pretty name, never the finding itself.
    try:
        destination_names = _group_name_index(await client.get_channel_groups())
    except Exception as exc:  # noqa: BLE001 - best-effort, never fatal
        logger.warning(
            "[DBAS-REATTACH] Could not list destination channel groups; drift "
            "rows will name groups by id: %s",
            type(exc).__name__,
        )
        destination_names = {}
    archive_names = _group_name_index(archive_channel_groups)

    moved_count = 0
    for archive_channel in archive_channels or []:
        source_channel_id = _as_int(archive_channel.get("id"))
        if source_channel_id is None or source_channel_id in created:
            continue
        existing = matched.get(source_channel_id)
        if not isinstance(existing, dict):
            continue

        current_group_id = _as_int(existing.get("channel_group_id"))
        archive_group_source = _as_int(archive_channel.get("channel_group_id"))
        if archive_group_source is None:
            # The archive puts this channel in NO group. That is a real
            # selection, and it resolves without consulting the remap.
            archive_group_dest: int | None = None
            resolvable = True
        else:
            archive_group_dest = remap.resolve(
                EntityType.CHANNEL_GROUP, archive_group_source
            )
            resolvable = archive_group_dest is not None

        # Compare by NAME, the only identity a channel group carries across two
        # instances, falling back to destination ids only when a name is not
        # available on both sides (a failed destination read, or an archive that
        # carries no row for the group). See :func:`_group_identity`.
        current_identity = _group_identity(current_group_id, destination_names)
        archive_identity = _group_identity(archive_group_source, archive_names)
        if current_identity is not None and archive_identity is not None:
            if current_identity == archive_identity:
                continue
        elif resolvable and current_group_id == archive_group_dest:
            continue

        label = _channel_label(archive_channel)
        dest_channel_id = remap.resolve(EntityType.CHANNEL, source_channel_id)
        if dest_channel_id is None:
            dest_channel_id = _as_int(existing.get("id"))

        moved = False
        if mode is ChannelReattachMode.OVERWRITE and resolvable:
            if is_dry_run:
                moved = True
            elif dest_channel_id is not None:
                try:
                    await client.update_channel(
                        dest_channel_id, {"channel_group_id": archive_group_dest}
                    )
                    moved = True
                except Exception as exc:  # noqa: BLE001 - per-channel containment
                    # TYPE only: an httpx error's str() embeds the request URL.
                    # The channel is already named in this line.
                    logger.warning(
                        "[DBAS-REATTACH] Could not move channel '%s' (id=%s) into "
                        "its archived group: %s",
                        label, dest_channel_id, type(exc).__name__,
                    )
        elif mode is ChannelReattachMode.OVERWRITE and not resolvable:
            # The archived group is not on this destination (its category was
            # deselected, or its create failed). There is no id to move the
            # channel to, and inventing one would be worse than the silence this
            # bead exists to end. Report it and leave it.
            logger.warning(
                "[DBAS-REATTACH] Channel '%s' belongs to an archived group that "
                "was not restored here; its group was left as-is.",
                label,
            )

        report.record_channel_group_drift(
            name=label,
            channel_id=dest_channel_id,
            current_group=_group_label(current_group_id, destination_names),
            archive_group=(
                _NO_GROUP_LABEL
                if archive_group_source is None
                else _group_label(archive_group_source, archive_names)
            ),
            moved=moved,
        )
        if moved:
            moved_count += 1

    if report.channel_group_drift:
        logger.warning(
            "[DBAS-REATTACH] %d existing channel(s) are in a different group "
            "than the backup assigns them; %s %d (mode=%s, dry_run=%s).",
            report.channel_group_drift,
            "would move" if is_dry_run else "moved",
            moved_count,
            mode.value,
            is_dry_run,
        )
    return moved_count
