"""A restore must not bind an archived logo to a GUESSED destination logo
(bead enhancedchannelmanager-5j4sd; the restore-side twin of …-v74pe).

THE DEFECT. Before a logo is uploaded, :func:`resolve_logo_match` checks whether
the destination already has it. It matched by name, then by filename basename,
and on a collision the LOWEST destination id won. Restoring or syncing into a
populated Dispatcharr, an archived ``logo.png`` matched whichever unrelated
destination logo also ended in ``logo.png``: it was reported "already exists",
never uploaded, and its channels were bound to an image that was never theirs.
Silent: no miss, no warning.

THE RULE.

* Strong evidence binds on its own: the LOGO id remap, or an identical absolute
  http(s) url (the same address is the same image).
* Weaker evidence binds only when it is UNAMBIGUOUS on both sides. An identical
  non-remote path, or the same name AND the same filename, binds when exactly
  one destination logo carries it and no other archived logo claims that
  destination logo the same way. A name alone or a filename alone binds only
  when exactly one destination logo matches either and no other archived logo
  points at it.
* Anything else binds NOTHING: the logo takes its normal miss path (upload,
  re-create by URL, or source unavailable) and is counted in
  ``RestoreReport.logos_ambiguous_match``. An upload never reuses a filename the
  destination already holds.
* Dry run and apply, restore and sync, agree.
"""
from __future__ import annotations

import base64
import zipfile
from unittest.mock import AsyncMock

import pytest

from dbas.importers.logos import import_logos, resolve_logo_match
from dbas.restore_artifact import decode_artifact_to_plan, logo_content_provider
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
    SkipReason,
)
from routers.backup import validate_artifact_manifest
from tests.dbas.test_restore_roundtrip import _build_artifact_with_source_logos
from tests.fixtures.sync_harness import (
    StatefulDispatcharrFake,
    SyncHarness,
    make_sync_target,
)

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_PNG_B64 = base64.b64encode(_PNG).decode("ascii")

# Two UNRELATED destination logos whose urls both end in logo.png.
_DEST_FOX = {"id": 41, "name": "Fox", "url": "/data/logos/logo.png"}
_DEST_CNN = {"id": 42, "name": "CNN Logo", "url": "https://cdn.example/cnn/logo.png"}


def _archived(*, src_id=7, name="ESPN", filename="logo.png", url=None, content=True):
    record = {"id": src_id, "name": name, "filename": filename}
    if url is not None:
        record["url"] = url
    if content:
        record["content_b64"] = _PNG_B64
        record["content_type"] = "image/png"
    return record


def _match(record, dest, *, archive=None, remap=None):
    return resolve_logo_match(
        record,
        dest_logos=dest,
        remap=remap or IdRemapTable(),
        archive_logos=archive,
    )


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------


def test_a_basename_shared_by_two_destination_logos_binds_nothing():
    assert _match(_archived(), [_DEST_FOX, _DEST_CNN]) == (None, "ambiguous")


def test_a_basename_unique_on_both_sides_still_binds():
    """Unchanged: the destination genuinely has the logo, so no duplicate."""
    assert _match(_archived(), [_DEST_FOX]) == (41, "file")


def test_a_name_unique_on_both_sides_still_binds():
    dest = [{"id": 50, "name": "espn", "url": "https://cdn.example/espn-hd.png"}]
    assert _match(_archived(filename="other.png"), dest) == (50, "name")


def test_an_identical_remote_url_beats_a_name_match_elsewhere():
    url = "https://cdn.example/espn.png"
    dest = [
        {"id": 10, "name": "ESPN", "url": "https://other.example/espn.png"},
        {"id": 11, "name": "Sports", "url": url},
    ]
    record = _archived(url=url, content=False, filename=None)
    assert _match(record, dest) == (11, "url")


def test_an_identical_hosted_path_binds_despite_a_basename_rival():
    dest = [
        {"id": 20, "name": "Renamed", "url": "/data/logos/espn.png"},
        {"id": 21, "name": "Other", "url": "https://cdn.example/espn.png"},
    ]
    record = _archived(filename="espn.png", url="/data/logos/espn.png")
    assert _match(record, dest) == (20, "path")


def test_name_and_filename_together_beat_a_name_only_rival():
    dest = [
        {"id": 30, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 31, "name": "ESPN", "url": "https://cdn.example/espn-alt.png"},
    ]
    assert _match(_archived(filename="espn.png"), dest) == (30, "name_file")


def test_name_and_filename_pointing_at_different_logos_bind_nothing():
    """Conflicting weak evidence is a guess either way."""
    dest = [
        {"id": 801, "name": "ESPN"},
        {"id": 802, "name": "Other", "url": "http://x/espn.png"},
    ]
    assert _match(_archived(filename="espn.png"), dest) == (None, "ambiguous")


def test_two_archived_logos_claiming_one_destination_logo_bind_nothing():
    dest = [{"id": 60, "name": "ESPN", "url": "https://cdn.example/a.png"}]
    first = _archived(src_id=1, filename="one.png")
    second = _archived(src_id=2, filename="two.png")
    archive = [first, second]
    assert _match(first, dest, archive=archive) == (None, "ambiguous")
    assert _match(second, dest, archive=archive) == (None, "ambiguous")


def test_a_destination_logo_bound_by_url_is_not_a_weak_candidate_for_another():
    url = "https://cdn.example/espn.png"
    dest = [{"id": 70, "name": "ESPN", "url": url}]
    by_url = _archived(src_id=1, url=url, content=False, filename=None)
    by_name = _archived(src_id=2, url="https://cdn.example/espn-old.png", content=False, filename=None)
    archive = [by_url, by_name]
    assert _match(by_url, dest, archive=archive) == (70, "url")
    assert _match(by_name, dest, archive=archive) == (None, "miss")


def test_an_earlier_runs_upload_name_needs_the_same_logo_name():
    """``logo-7.png`` from a different archive's logo 7 is not this logo."""
    dest = [{"id": 90, "name": "Other", "url": "/data/logos/logo-7.png"}]
    assert _match(_archived(), dest) == (None, "miss")
    renamed_here = [{"id": 91, "name": "ESPN", "url": "/data/logos/logo-7.png"}]
    assert _match(_archived(), renamed_here + [_DEST_FOX]) == (91, "path")


def test_the_remap_still_wins_over_everything():
    remap = IdRemapTable()
    remap.add(EntityType.LOGO, 7, 700)
    assert _match(_archived(), [_DEST_FOX, _DEST_CNN], remap=remap) == (700, "src")


# ---------------------------------------------------------------------------
# The importer
# ---------------------------------------------------------------------------


def _client(dest):
    client = AsyncMock()
    client.get_all_logos_paginated = AsyncMock(return_value=[dict(d) for d in dest])
    counter = {"n": 900}

    async def _upload(name, filename, content, content_type):
        counter["n"] += 1
        return {"id": counter["n"], "name": name, "url": "/data/logos/%s" % filename}

    client.upload_logo_file = AsyncMock(side_effect=_upload)
    client.create_logo = AsyncMock(return_value={"id": 950})
    return client


async def _import(archive, dest, *, is_dry_run):
    report = RestoreReport(is_dry_run=is_dry_run)
    remap = IdRemapTable()
    client = _client(dest)
    result = await import_logos(
        archive_logos=archive, client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="t"), remap=remap, is_dry_run=is_dry_run,
    )
    return report, remap, client, result


@pytest.mark.asyncio
async def test_an_ambiguous_logo_is_uploaded_not_bound_and_is_counted():
    report, remap, client, _ = await _import(
        [_archived()], [_DEST_FOX, _DEST_CNN], is_dry_run=False
    )

    cat = report.category(EntityType.LOGO)
    assert cat.created == 1
    assert cat.skipped == 0
    assert not any(
        d.reason == SkipReason.ALREADY_EXISTS_IDENTICAL for d in cat.skip_details
    )
    assert report.logos_ambiguous_match == 1
    assert report.logo_misses == 0
    # Bound to the logo this restore uploaded, never to 41 or 42.
    assert remap.resolve(EntityType.LOGO, 7) == 901
    # The upload does not reuse a filename the destination already holds, so
    # it can neither overwrite Fox's file nor be folded into Fox's row.
    (_name, filename, _data, _ctype) = client.upload_logo_file.await_args.args
    assert filename.lower() != "logo.png"
    assert filename == "logo-7.png"


@pytest.mark.asyncio
async def test_dry_run_and_apply_agree_on_an_ambiguous_logo():
    archive = [_archived(), _archived(src_id=8, name="Fox", filename="fox.png")]
    dry, _, dry_client, _ = await _import(archive, [_DEST_FOX, _DEST_CNN], is_dry_run=True)
    applied, _, _, _ = await _import(archive, [_DEST_FOX, _DEST_CNN], is_dry_run=False)

    dry_cat, applied_cat = dry.category(EntityType.LOGO), applied.category(EntityType.LOGO)
    assert dry.logos_ambiguous_match == applied.logos_ambiguous_match == 1
    assert dry_cat.would_create == applied_cat.created == 1
    assert dry_cat.would_skip == applied_cat.skipped == 1  # Fox, by its unique name
    dry_client.upload_logo_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_unique_exact_match_is_reused_without_a_duplicate():
    record = _archived(filename="espn.png", url="/data/logos/espn.png")
    dest = [{"id": 20, "name": "ESPN", "url": "/data/logos/espn.png"}, _DEST_FOX]
    report, remap, client, _ = await _import([record], dest, is_dry_run=False)

    client.upload_logo_file.assert_not_awaited()
    assert remap.resolve(EntityType.LOGO, 7) == 20
    assert report.logos_ambiguous_match == 0
    assert report.category(EntityType.LOGO).skip_details[0].reason == (
        SkipReason.ALREADY_EXISTS_IDENTICAL
    )


@pytest.mark.asyncio
async def test_two_misses_sharing_a_filename_upload_under_distinct_names():
    archive = [
        _archived(src_id=1, name="Team A", filename="logo.png"),
        _archived(src_id=2, name="Team B", filename="logo.png"),
    ]
    _, remap, client, _ = await _import(archive, [], is_dry_run=False)

    filenames = [call.args[1] for call in client.upload_logo_file.await_args_list]
    assert len(filenames) == 2
    assert len({f.lower() for f in filenames}) == 2
    assert remap.resolve(EntityType.LOGO, 1) != remap.resolve(EntityType.LOGO, 2)


@pytest.mark.asyncio
async def test_a_rerun_matches_the_logo_a_disambiguated_upload_created():
    """The second run must reuse the first run's upload, not add another."""
    archive = [_archived()]
    dest = [_DEST_FOX, _DEST_CNN]
    _, _, first_client, _ = await _import(archive, dest, is_dry_run=False)
    (_n, filename, _d, _c) = first_client.upload_logo_file.await_args.args
    after_first = dest + [{"id": 901, "name": "ESPN", "url": "/data/logos/%s" % filename}]

    report, remap, client, _ = await _import(archive, after_first, is_dry_run=False)

    client.upload_logo_file.assert_not_awaited()
    assert remap.resolve(EntityType.LOGO, 7) == 901
    assert report.logos_ambiguous_match == 0


def test_ambiguity_is_informational_not_a_delivery_shortfall():
    assert "logos_ambiguous_match" not in RestoreReport.DELIVERY_SHORTFALL_FIELDS


@pytest.mark.asyncio
async def test_the_operator_line_names_ambiguous_logos():
    from tasks.dbas_restore import DbasRestoreTask

    applied, _, _, _ = await _import([_archived()], [_DEST_FOX, _DEST_CNN], is_dry_run=False)
    dry, _, _, _ = await _import([_archived()], [_DEST_FOX, _DEST_CNN], is_dry_run=True)

    line = DbasRestoreTask._credential_reentry_suffix(applied)
    preview = DbasRestoreTask._credential_reentry_suffix(dry, is_preview=True)
    assert "1 logo(s) not matched to an existing logo" in line
    assert "1 logo(s) would not be matched to an existing logo" in preview
    for text in (line, preview):
        assert "could not be reinstated" not in text


# ---------------------------------------------------------------------------
# Restore (real artifact) and sync (stateful two-instance harness) agree
# ---------------------------------------------------------------------------

_SOURCE_ESPN = {"id": 13, "name": "ESPN", "url": "/data/logos/espn/logo.png"}


async def _restore_artifact(art, dest, *, is_dry_run):
    with zipfile.ZipFile(art.zip_path) as zf:
        plan = decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))
        logos = plan.category(EntityType.LOGO).entities
        report = RestoreReport(is_dry_run=is_dry_run)
        remap = IdRemapTable()
        client = _client(dest)
        await import_logos(
            archive_logos=logos, client=client, selected=True, report=report,
            ledger=RollbackLedger(restore_id="r"), remap=remap,
            is_dry_run=is_dry_run, content_provider=logo_content_provider(zf),
        )
    return report, remap


@pytest.mark.asyncio
async def test_restore_of_a_real_artifact_into_a_populated_destination(tmp_path):
    art = await _build_artifact_with_source_logos(tmp_path, [_SOURCE_ESPN], {13: _PNG})

    dry, _ = await _restore_artifact(art, [_DEST_FOX, _DEST_CNN], is_dry_run=True)
    applied, remap = await _restore_artifact(art, [_DEST_FOX, _DEST_CNN], is_dry_run=False)

    assert dry.logos_ambiguous_match == applied.logos_ambiguous_match == 1
    assert dry.category(EntityType.LOGO).would_create == 1
    assert applied.category(EntityType.LOGO).created == 1
    assert remap.resolve(EntityType.LOGO, 13) not in (41, 42)


def _populated_dest():
    dest = StatefulDispatcharrFake.empty_dest()
    dest.logos.create({"name": _DEST_FOX["name"], "url": _DEST_FOX["url"]})
    dest.logos.create({"name": _DEST_CNN["name"], "url": _DEST_CNN["url"]})
    return dest


def _source_with_espn():
    source = StatefulDispatcharrFake.seeded_source()
    created = source.logos.create({"name": "ESPN", "url": _SOURCE_ESPN["url"]})
    cnn = next(r for r in source.channels.rows.values() if r.get("name") == "CNN")
    cnn["logo_id"] = created["id"]
    return source


@pytest.mark.asyncio
async def test_sync_into_a_populated_replica_binds_the_right_logo_and_converges(tmp_path):
    source = _source_with_espn()
    dest = _populated_dest()

    def harness():
        return SyncHarness(source=source, dest=dest, target=make_sync_target(sync_logos=True))

    dry = await harness().run(confirm_apply=False, ledger_dir=tmp_path)
    applied = await harness().run(confirm_apply=True, ledger_dir=tmp_path)

    for report in (dry, applied):
        assert report.logos_ambiguous_match == 1
        assert report.logo_misses == 0
        assert report.category(EntityType.LOGO).failed == 0
    assert dry.category(EntityType.LOGO).would_create == applied.category(EntityType.LOGO).created == 1
    # The replica's CNN channel shows ESPN's image, not Fox's or CNN Logo's.
    assert dest.channel_logo_name("CNN") == "ESPN"
    assert dest.logo_names() == {"fox", "cnn logo", "espn"}

    # The next cycle reuses what the first one uploaded: nothing new, no failure.
    again = await harness().run(confirm_apply=True, ledger_dir=tmp_path)
    assert again.category(EntityType.LOGO).created == 0
    assert again.category(EntityType.LOGO).failed == 0
    assert again.logos_ambiguous_match == 0
    assert dest.channel_logo_name("CNN") == "ESPN"


@pytest.mark.asyncio
async def test_restore_and_sync_count_the_same_ambiguity(tmp_path):
    art = await _build_artifact_with_source_logos(tmp_path, [_SOURCE_ESPN], {13: _PNG})
    restored, _ = await _restore_artifact(art, [_DEST_FOX, _DEST_CNN], is_dry_run=False)
    synced = await SyncHarness(
        source=_source_with_espn(), dest=_populated_dest(),
        target=make_sync_target(sync_logos=True),
    ).run(confirm_apply=True, ledger_dir=tmp_path)

    assert restored.logos_ambiguous_match == synced.logos_ambiguous_match == 1
    assert restored.logo_misses == synced.logo_misses == 0
