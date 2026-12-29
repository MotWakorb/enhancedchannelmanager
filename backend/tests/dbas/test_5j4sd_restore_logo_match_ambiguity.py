"""A restore must not bind an archived logo to a GUESSED destination logo
(bead enhancedchannelmanager-5j4sd; the restore-side twin of …-v74pe).

THE DEFECT. Before a logo is uploaded, the importer checks whether the
destination already has it. It matched by name, then by filename basename, and
on a collision the LOWEST destination id won. Restoring or syncing into a
populated Dispatcharr, an archived ``logo.png`` matched whichever unrelated
destination logo also ended in ``logo.png``: it was reported "already exists",
never uploaded, and its channels were bound to an image that was never theirs.

THE RULE (``plan_logo_matches``). Ordered rules; for each archived logo the
FIRST rule with any candidate decides — one binds, several are ambiguous — so a
weaker rival never cancels a stronger match:

1. ``src`` id remap; 2. identical http(s) ``url`` (both bind on their own);
3. identical non-web ``path`` with a compatible name;
4. ``earlier_upload``: same name on ``<stem>-<id>[-<n>].<ext>``;
5. ``name_file``: same name AND filename;
6. ``name``, or ``file`` only where one side has no name.

Rules 3-6 also need no other archived logo to pick the same destination logo,
and a remote archived logo never binds to a destination logo with a different
http(s) url. Ambiguous logos are treated as new and counted in
``RestoreReport.logos_ambiguous_match``. Uploads never reuse a destination
filename. Restore and sync, dry run and apply, and successive sync cycles all
agree — sync has no memory between cycles (a fresh id remap each time), so
convergence rests on these rules alone.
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

# Two destination logos both named ESPN and both ending in logo.png: the
# archived ESPN logo.png cannot be told apart between them.
_DEST_ESPN_A = {"id": 41, "name": "ESPN", "url": "/data/logos/logo.png"}
_DEST_ESPN_B = {"id": 42, "name": "ESPN", "url": "https://cdn.example/espn/logo.png"}
# Unrelated destination logos that merely share the filename.
_DEST_FOX = {"id": 43, "name": "Fox", "url": "/data/logos/logo.png"}
_DEST_CNN = {"id": 44, "name": "CNN Logo", "url": "https://cdn.example/cnn/logo.png"}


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


def test_two_same_named_logos_sharing_the_filename_bind_nothing():
    assert _match(_archived(), [_DEST_ESPN_A, _DEST_ESPN_B]) == (None, "ambiguous")


def test_a_filename_on_differently_named_logos_is_not_a_match():
    """The headline defect: ESPN's logo.png is not Fox's or CNN's logo.png."""
    assert _match(_archived(), [_DEST_FOX]) == (None, "miss")
    assert _match(_archived(), [_DEST_FOX, _DEST_CNN]) == (None, "miss")


def test_a_filename_binds_when_one_side_has_no_name():
    assert _match(_archived(), [{"id": 45, "url": "/data/logos/logo.png"}]) == (45, "file")
    assert _match(_archived(name=None), [_DEST_FOX]) == (43, "file")


def test_a_name_unique_on_both_sides_still_binds():
    dest = [{"id": 50, "name": "espn", "url": "https://cdn.example/espn-hd.png"}]
    assert _match(_archived(filename="other.png"), dest) == (50, "name")


def test_a_filename_on_another_named_logo_does_not_compete_with_a_name():
    dest = [
        {"id": 801, "name": "ESPN"},
        {"id": 802, "name": "Other", "url": "http://x/logo.png"},
    ]
    assert _match(_archived(), dest) == (801, "name")


def test_an_identical_remote_url_beats_a_name_match_elsewhere():
    url = "https://cdn.example/espn.png"
    dest = [
        {"id": 10, "name": "ESPN", "url": "https://other.example/espn.png"},
        {"id": 11, "name": "Sports", "url": url},
    ]
    record = _archived(url=url, content=False, filename=None)
    assert _match(record, dest) == (11, "url")


def test_a_remote_logo_never_binds_to_a_different_address_by_name():
    record = _archived(url="http://a.example/espn.png", content=False, filename=None)
    dest = [{"id": 41, "name": "ESPN", "url": "http://b.example/x.png"}]
    assert _match(record, dest) == (None, "miss")
    # A destination logo with a non-web path is not "another address".
    hosted = [{"id": 46, "name": "ESPN", "url": "/data/logos/espn.png"}]
    assert _match(record, hosted) == (46, "name")


def test_an_identical_path_beats_a_same_named_rival():
    """H1 (a): same instance, unchanged. The exact path must not be cancelled
    by a weaker rival carrying the same name and filename."""
    dest = [
        {"id": 5, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 9, "name": "ESPN", "url": "images/espn.png"},
    ]
    record = _archived(src_id=5, filename="espn.png", url="/data/logos/espn.png")
    assert _match(record, dest) == (5, "path")


def test_an_identical_path_needs_a_compatible_name():
    """M1: Dispatcharr stores uploads flat, so two instances can hold
    /data/logos/logo.png with different images."""
    record = _archived(url="/data/logos/logo.png")
    assert _match(record, [_DEST_FOX]) == (None, "miss")
    unnamed = [{"id": 47, "url": "/data/logos/logo.png"}]
    assert _match(record, unnamed) == (47, "path")


def test_name_and_filename_together_beat_a_name_only_rival():
    dest = [
        {"id": 30, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 31, "name": "ESPN", "url": "https://cdn.example/espn-alt.png"},
    ]
    assert _match(_archived(filename="espn.png"), dest) == (30, "name_file")


def test_two_archived_logos_claiming_one_destination_logo_bind_nothing():
    dest = [{"id": 60, "name": "ESPN", "url": "https://cdn.example/a.png"}]
    first = _archived(src_id=1, filename="one.png")
    second = _archived(src_id=2, filename="two.png")
    archive = [first, second]
    assert _match(first, dest, archive=archive) == (None, "ambiguous")
    assert _match(second, dest, archive=archive) == (None, "ambiguous")


def test_a_destination_logo_bound_by_url_is_not_a_candidate_for_another():
    url = "https://cdn.example/espn.png"
    dest = [{"id": 70, "name": "ESPN", "url": url}]
    by_url = _archived(src_id=1, url=url, content=False, filename=None)
    by_name = _archived(src_id=2, filename="espn-old.png")
    archive = [by_url, by_name]
    assert _match(by_url, dest, archive=archive) == (70, "url")
    assert _match(by_name, dest, archive=archive) == (None, "miss")


@pytest.mark.parametrize("uploaded_as", ["logo-7.png", "LOGO-7.PNG", "logo-7-2.png", "logo-7-13.png"])
def test_an_earlier_upload_is_recognised_above_same_named_rivals(uploaded_as):
    """H1 (b) + L1: what an earlier run uploaded, including the -<n> fallback,
    ranks above name+filename rivals."""
    ours = {"id": 91, "name": "ESPN", "url": "/data/logos/%s" % uploaded_as}
    assert _match(_archived(), [_DEST_ESPN_A, _DEST_ESPN_B, ours]) == (91, "earlier_upload")


@pytest.mark.parametrize("not_ours", ["logo-7x.png", "logo-77.png", "logo-7-.png", "logo-7-2.jpg"])
def test_near_miss_upload_names_are_not_recognised(not_ours):
    dest = [_DEST_ESPN_A, _DEST_ESPN_B, {"id": 92, "name": "ESPN", "url": "/data/logos/%s" % not_ours}]
    assert _match(_archived(), dest) == (None, "ambiguous")


def test_an_earlier_upload_name_needs_the_same_logo_name():
    """``logo-7.png`` from a different archive's logo 7 is not this logo."""
    dest = [{"id": 90, "name": "Other", "url": "/data/logos/logo-7.png"}]
    assert _match(_archived(), dest) == (None, "miss")


def test_the_remap_still_wins_over_everything():
    remap = IdRemapTable()
    remap.add(EntityType.LOGO, 7, 700)
    assert _match(_archived(), [_DEST_ESPN_A, _DEST_ESPN_B], remap=remap) == (700, "src")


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
        [_archived()], [_DEST_ESPN_A, _DEST_ESPN_B], is_dry_run=False
    )

    cat = report.category(EntityType.LOGO)
    assert cat.created == 1
    assert cat.skipped == 0
    assert report.logos_ambiguous_match == 1
    assert report.logo_misses == 0
    # Bound to the logo this restore uploaded, never to 41 or 42.
    assert remap.resolve(EntityType.LOGO, 7) == 901
    # The upload does not reuse a filename the destination already holds.
    (_name, filename, _data, _ctype) = client.upload_logo_file.await_args.args
    assert filename == "logo-7.png"


@pytest.mark.asyncio
async def test_a_differently_named_filename_collision_is_uploaded_under_a_free_name():
    report, remap, client, _ = await _import(
        [_archived()], [_DEST_FOX, _DEST_CNN], is_dry_run=False
    )

    assert report.category(EntityType.LOGO).created == 1
    assert report.logos_ambiguous_match == 0  # no candidate at all: a plain miss
    assert remap.resolve(EntityType.LOGO, 7) == 901
    assert client.upload_logo_file.await_args.args[1] == "logo-7.png"


@pytest.mark.asyncio
async def test_dry_run_and_apply_agree_on_an_ambiguous_logo():
    dest = [_DEST_ESPN_A, _DEST_ESPN_B, {"id": 48, "name": "Fox", "url": "/data/logos/fox.png"}]
    archive = [_archived(), _archived(src_id=8, name="Fox", filename="fox.png")]
    dry, _, dry_client, _ = await _import(archive, dest, is_dry_run=True)
    applied, _, _, _ = await _import(archive, dest, is_dry_run=False)

    dry_cat, applied_cat = dry.category(EntityType.LOGO), applied.category(EntityType.LOGO)
    assert dry.logos_ambiguous_match == applied.logos_ambiguous_match == 1
    assert dry_cat.would_create == applied_cat.created == 1
    assert dry_cat.would_skip == applied_cat.skipped == 1  # Fox
    dry_client.upload_logo_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_unique_exact_match_is_reused_without_a_duplicate():
    record = _archived(filename="espn.png", url="/data/logos/espn.png")
    dest = [
        {"id": 20, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 21, "name": "ESPN", "url": "https://cdn.example/espn.png"},
    ]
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


async def _runs_until_stable(archive, dest, *, runs=4):
    """Apply ``runs`` times, feeding each run's uploads into the next run's
    destination (no memory between runs, as on the sync path)."""
    dest = [dict(d) for d in dest]
    created_per_run = []
    for _ in range(runs):
        report, remap, client, _ = await _import(archive, dest, is_dry_run=False)
        uploads = client.upload_logo_file.await_args_list
        for n, call in enumerate(uploads):
            dest.append({
                "id": 2000 + len(dest) + n, "name": call.args[0],
                "url": "/data/logos/%s" % call.args[1],
            })
        created_per_run.append(report.category(EntityType.LOGO).created)
    return created_per_run, dest


@pytest.mark.asyncio
async def test_reruns_reuse_the_first_upload_when_the_upload_name_is_taken_too():
    """L1: ``logo-7.png`` already belongs to someone else, so the first upload
    is ``logo-7-2.png``; later runs must recognise it."""
    dest = [_DEST_ESPN_A, _DEST_ESPN_B, {"id": 49, "name": "Other", "url": "/data/logos/logo-7.png"}]
    created, final = await _runs_until_stable([_archived()], dest)
    assert created == [1, 0, 0, 0]
    assert sum(1 for d in final if d["url"] == "/data/logos/logo-7-2.png") == 1


@pytest.mark.asyncio
async def test_a_remote_logo_converges_on_its_own_address():
    """M2: re-created from its address on run 1, matched by that address after."""
    record = _archived(url="http://a.example/espn.png", content=False, filename=None)
    dest = [{"id": 41, "name": "ESPN", "url": "http://b.example/x.png"}]

    first, _, client, _ = await _import([record], dest, is_dry_run=False)
    client.create_logo.assert_awaited_once()
    assert client.create_logo.await_args.args[0]["url"] == "http://a.example/espn.png"
    assert first.category(EntityType.LOGO).created == 1

    after = dest + [{"id": 950, "name": "ESPN", "url": "http://a.example/espn.png"}]
    second, remap, client, _ = await _import([record], after, is_dry_run=False)
    client.create_logo.assert_not_awaited()
    assert remap.resolve(EntityType.LOGO, 7) == 950


def test_an_earlier_upload_must_sit_where_dispatcharr_stores_uploads():
    """A provider file that merely LOOKS like our upload name is not ours, and
    must not beat an exact name+filename copy."""
    record = _archived(src_id=1, filename="espn.png", url="/data/logos/sub/espn.png")
    dest = [
        {"id": 10, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 11, "name": "ESPN", "url": "http://p/espn-1.png"},
    ]
    assert _match(record, dest) == (10, "name_file")
    # Below /data/logos/ is not where an upload lands: at most a name match.
    nested = [{"id": 12, "name": "ESPN", "url": "/data/logos/q/espn-1.png"}]
    assert _match(record, nested) == (12, "name")


@pytest.mark.asyncio
async def test_existing_copies_of_our_own_upload_bind_the_lowest_instead_of_another():
    """Two rows already follow our naming for this logo: both are copies of it,
    so the lowest id is reused rather than a third uploaded every cycle."""
    dest = [
        {"id": 1, "name": "Fox", "url": "/data/logos/logo.png"},
        {"id": 3, "name": "ESPN", "url": "/data/logos/logo-5-2.png"},
        {"id": 2, "name": "ESPN", "url": "/data/logos/logo-5.png"},
        {"id": 4, "name": "ESPN", "url": "https://cdn.example/logo-5.png"},
    ]
    record = _archived(src_id=5, url="/data/logos/logo.png")
    assert _match(record, dest) == (2, "earlier_upload")
    created, final = await _runs_until_stable([record], dest)
    assert created == [0, 0, 0, 0]
    assert len(final) == len(dest)


@pytest.mark.asyncio
async def test_an_unlinked_local_file_converges_after_one_upload():
    """A record with no source id (an ECM-local file linked to no logo)."""
    record = _archived(src_id=None, name="espn", filename="espn.png")
    dest = [
        {"id": 1, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 2, "name": "ESPN", "url": "http://cdn.example/espn.png"},
    ]
    created, final = await _runs_until_stable([record], dest)
    assert created == [1, 0, 0, 0]
    assert len(final) == 3


@pytest.mark.asyncio
async def test_two_unlinked_local_files_sharing_a_filename_each_converge():
    """Two id-less files with one basename (v74pe's unlinked case): each must
    find its own upload, so neither is re-uploaded on later cycles."""
    first = _archived(src_id=None, name="espn", filename="espn.png")
    first["archive_member"] = "binary/logos/a/espn.png"
    second = _archived(src_id=None, name="espn", filename="espn.png")
    second["_ecm_logo_rel"] = "b/espn.png"
    dest = [
        {"id": 1, "name": "ESPN", "url": "/data/logos/espn.png"},
        {"id": 2, "name": "ESPN", "url": "http://cdn.example/espn.png"},
    ]
    created, final = await _runs_until_stable([first, second], dest)
    assert created == [2, 0, 0, 0]
    assert len(final) == 4
    plan = [
        _match(r, final, archive=[first, second]) for r in (first, second)
    ]
    assert {tier for _id, tier in plan} == {"earlier_upload"}
    assert plan[0][0] != plan[1][0]


def test_an_unlinked_file_tag_is_the_same_on_restore_and_sync():
    from dbas.importers.logos import _upload_tag

    restored = {"archive_member": "binary/logos/a/espn.png"}
    synced = {"_ecm_logo_rel": "a/espn.png"}
    assert _upload_tag(restored) == _upload_tag(synced)
    assert _upload_tag({"_ecm_logo_rel": "b/espn.png"}) != _upload_tag(synced)
    assert _upload_tag({}) == "restored"
    assert _upload_tag({"id": 5}) == "5"


def test_ambiguity_is_informational_not_a_delivery_shortfall():
    assert "logos_ambiguous_match" not in RestoreReport.DELIVERY_SHORTFALL_FIELDS


@pytest.mark.asyncio
async def test_the_operator_line_names_ambiguous_logos():
    from tasks.dbas_restore import DbasRestoreTask

    dest = [_DEST_ESPN_A, _DEST_ESPN_B]
    applied, _, _, _ = await _import([_archived()], dest, is_dry_run=False)
    dry, _, _, _ = await _import([_archived()], dest, is_dry_run=True)

    line = DbasRestoreTask._credential_reentry_suffix(applied)
    preview = DbasRestoreTask._credential_reentry_suffix(dry, is_preview=True)
    assert "1 logo(s) not matched to an existing logo" in line
    assert "1 logo(s) would not be matched to an existing logo" in preview
    for text in (line, preview):
        assert "could not be reinstated" not in text


# ---------------------------------------------------------------------------
# Restore (real artifact) and sync (stateful two-instance harness)
# ---------------------------------------------------------------------------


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


def _instance(logos, *, source=False):
    """A fake instance holding ``logos`` exactly (several may share a name)."""
    inst = (
        StatefulDispatcharrFake.seeded_source() if source
        else StatefulDispatcharrFake.empty_dest()
    )
    rows = [inst.logos.create({"name": d["name"], "url": d["url"]}) for d in logos]
    if source:
        cnn = next(r for r in inst.channels.rows.values() if r.get("name") == "CNN")
        cnn["logo_id"] = rows[0]["id"]
    return inst, rows


def _channel_logo_url(inst, channel_name):
    channel = next(r for r in inst.channels.rows.values() if r.get("name") == channel_name)
    logo_id = channel.get("logo_id")
    return None if logo_id is None else inst.logos.rows[logo_id]["url"]


async def _sync_cycles(source, dest, tmp_path, *, cycles):
    reports = []
    for _ in range(cycles):
        reports.append(await SyncHarness(
            source=source, dest=dest, target=make_sync_target(sync_logos=True),
        ).run(confirm_apply=True, ledger_dir=tmp_path))
    return reports


_SOURCE_ESPN = {"name": "ESPN", "url": "/data/logos/sports/logo.png"}


@pytest.mark.asyncio
async def test_restore_of_a_real_artifact_into_a_populated_destination(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [{"id": 13, **_SOURCE_ESPN}], {13: _PNG}
    )
    dest = [_DEST_ESPN_A, _DEST_ESPN_B]

    dry, _ = await _restore_artifact(art, dest, is_dry_run=True)
    applied, remap = await _restore_artifact(art, dest, is_dry_run=False)

    assert dry.logos_ambiguous_match == applied.logos_ambiguous_match == 1
    assert dry.category(EntityType.LOGO).would_create == 1
    assert applied.category(EntityType.LOGO).created == 1
    assert remap.resolve(EntityType.LOGO, 13) not in (41, 42)


@pytest.mark.asyncio
async def test_sync_into_a_replica_with_same_named_rivals_converges(tmp_path):
    """H1 (b): the first cycle uploads once; no later cycle adds a row."""
    source, _ = _instance([_SOURCE_ESPN], source=True)
    dest, seeded = _instance([_DEST_ESPN_A, _DEST_ESPN_B])

    dry = await SyncHarness(
        source=source, dest=dest, target=make_sync_target(sync_logos=True)
    ).run(confirm_apply=False, ledger_dir=tmp_path)
    reports = await _sync_cycles(source, dest, tmp_path, cycles=3)

    assert dry.logos_ambiguous_match == reports[0].logos_ambiguous_match == 1
    assert dry.category(EntityType.LOGO).would_create == 1
    assert [r.category(EntityType.LOGO).created for r in reports] == [1, 0, 0]
    assert all(r.category(EntityType.LOGO).failed == 0 for r in reports)
    assert [r.logos_ambiguous_match for r in reports[1:]] == [0, 0]
    assert len(dest.logos.rows) == 3
    bound = _channel_logo_url(dest, "CNN")
    assert bound not in {row["url"] for row in seeded}
    assert bound.startswith("/data/logos/logo-")


@pytest.mark.asyncio
async def test_sync_between_identical_instances_adds_nothing(tmp_path):
    """H1 (a): same logos on both sides, two named ESPN ending espn.png."""
    logos = [
        {"name": "ESPN", "url": "/data/logos/espn.png"},
        {"name": "ESPN", "url": "images/espn.png"},
    ]
    source, _ = _instance(logos, source=True)
    dest, _ = _instance(logos)

    reports = await _sync_cycles(source, dest, tmp_path, cycles=3)

    for report in reports:
        cat = report.category(EntityType.LOGO)
        assert (cat.created, cat.failed) == (0, 0)
        assert report.logos_ambiguous_match == 0
    assert len(dest.logos.rows) == 2
    assert _channel_logo_url(dest, "CNN") == "/data/logos/espn.png"


@pytest.mark.asyncio
async def test_restore_and_sync_agree_on_an_identical_path(tmp_path):
    """L3: sync's byte-bearing records carry the source url, so the path rule
    sees the same evidence as a restore of the same logo."""
    espn = {"name": "ESPN", "url": "/data/logos/espn.png"}
    dest_logos = [
        {"id": 51, **espn},
        {"id": 52, "name": "ESPN", "url": "https://cdn.example/espn.png"},
    ]
    art = await _build_artifact_with_source_logos(tmp_path, [{"id": 13, **espn}], {13: _PNG})
    restored, remap = await _restore_artifact(art, dest_logos, is_dry_run=False)

    source, _ = _instance([espn], source=True)
    dest, _ = _instance([{k: v for k, v in d.items() if k != "id"} for d in dest_logos])
    synced = (await _sync_cycles(source, dest, tmp_path, cycles=1))[0]

    assert remap.resolve(EntityType.LOGO, 13) == 51
    assert _channel_logo_url(dest, "CNN") == "/data/logos/espn.png"
    for report in (restored, synced):
        cat = report.category(EntityType.LOGO)
        assert (cat.created, cat.skipped, cat.failed) == (0, 1, 0)
        assert report.logos_ambiguous_match == 0


@pytest.mark.asyncio
async def test_restore_and_sync_count_the_same_ambiguity(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [{"id": 13, **_SOURCE_ESPN}], {13: _PNG}
    )
    restored, _ = await _restore_artifact(art, [_DEST_ESPN_A, _DEST_ESPN_B], is_dry_run=False)
    source, _ = _instance([_SOURCE_ESPN], source=True)
    dest, _ = _instance([_DEST_ESPN_A, _DEST_ESPN_B])
    synced = (await _sync_cycles(source, dest, tmp_path, cycles=1))[0]

    assert restored.logos_ambiguous_match == synced.logos_ambiguous_match == 1
    assert restored.logo_misses == synced.logo_misses == 0
