"""Logo backup/restore hygiene (beads enhancedchannelmanager-z3ggk, -8if3b and
-260mc; GitHub #1061).

* z3ggk: a hosted ``/data`` logo whose fetch fails is NOT unarchived when an
  ECM-local file correlated to it supplied the bytes. The artifact carries that
  image and the restore binds it, so counting a miss produced a false
  "Completed with Warnings".
* 8if3b: the producer's file correlation and the importer's file match use ONE
  key function (query and fragment stripped from a url, percent-encoding decoded
  only where decoding cannot introduce a separator or a dot segment). The sync
  gather passes the ambiguous-local-file count to the sync report.
* 260mc: the backup still ASKS the source Dispatcharr for a logo whose url it
  classes as unserveable, archives the bytes when it answers, and counts the
  logo as source unavailable only when it does not. Each "Source logo
  unavailable" skip row names the channels that used the logo.
"""
from __future__ import annotations

import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from dbas.importers import logos as logos_mod
from dbas.importers.logos import plan_logo_matches
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, SkipReason
from routers import backup as backup_mod
from routers.backup import ARTIFACT_BINARY_METADATA
from tasks import dbas_sync_engine
from tests.dbas.test_restore_roundtrip import _build_artifact_with_source_logos
from tests.dbas.test_v4bh6_relative_logo_urls import _PNG, _restore, _unavailable_rows

_HOSTED = {"id": 13, "name": "Drill Uploaded Logo", "url": "/data/logos/drill-logo.png"}
_RELATIVE = {"id": 193, "name": "Besiktas v Celtic", "url": "uefa.europa/Celtic/logo.png?style=1"}


def _metadata_by_filename(art) -> dict[str, dict]:
    with zipfile.ZipFile(art.zip_path) as zf:
        meta = json.loads(zf.read(ARTIFACT_BINARY_METADATA))
    return {entry["filename"]: entry for entry in meta["logos"]}


# ---------------------------------------------------------------------------
# z3ggk — a failed fetch is not a miss when a local copy supplied the bytes.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_hosted_fetch_with_a_correlated_local_copy_is_not_unarchived(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [_HOSTED], {13: None}, local_logos={"drill-logo.png": _PNG},
        source_channels=[{"id": 5, "name": "CNN", "channel_number": 1, "logo_id": 13}],
    )

    assert _metadata_by_filename(art)["drill-logo.png"]["id"] == 13
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories

    # The restore really does bring it back, which is why it is not a miss.
    applied, client = await _restore(art, is_dry_run=False)
    assert applied.logo_misses == 0
    client.upload_logo_file.assert_awaited_once()
    client.update_channel.assert_awaited_once_with(505, {"logo_id": 980})


@pytest.mark.asyncio
async def test_a_raising_hosted_fetch_with_a_basename_local_copy_is_not_unarchived(tmp_path):
    """Any unambiguous correlation counts, not only the /data path tier."""
    hosted = {"id": 14, "name": "Sub", "url": "/data/logos/sub/only.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [hosted], _RaisingImages(), local_logos={"only.png": _PNG},
    )

    assert _metadata_by_filename(art)["only.png"]["id"] == 14
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories


@pytest.mark.asyncio
async def test_only_the_hosted_logo_without_a_local_copy_is_unarchived(tmp_path):
    """The over-correction guard: the logo nothing supplied is still a miss."""
    bare = {"id": 15, "name": "Bare", "url": "/data/logos/bare.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [_HOSTED, bare], {13: None, 15: None},
        local_logos={"drill-logo.png": _PNG},
    )

    assert art.unarchived_logo_bytes == 1
    assert "logos" in art.degraded_categories


@pytest.mark.asyncio
async def test_an_ambiguous_local_copy_does_not_excuse_a_failed_fetch(tmp_path):
    """A file correlated to NO logo supplied no logo's bytes."""
    rival = {"id": 10, "name": "CDN", "url": "https://cdn.example/logo.png"}
    hosted = {"id": 45, "name": "Hosted", "url": "/data/logos/logo.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [rival, hosted], {45: None}, local_logos={"logo.png": _PNG},
    )

    assert "id" not in _metadata_by_filename(art)["logo.png"]
    assert art.unarchived_logo_bytes == 1
    assert "logos" in art.degraded_categories


@pytest.mark.asyncio
async def test_no_spool_dir_still_excuses_logos_a_local_copy_supplied(tmp_path, monkeypatch):
    def no_spool(*_args, **_kwargs):
        raise OSError("no space")

    monkeypatch.setattr(backup_mod.tempfile, "mkdtemp", no_spool)
    bare = {"id": 15, "name": "Bare", "url": "/data/logos/bare.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [_HOSTED, bare], {}, local_logos={"drill-logo.png": _PNG},
    )

    assert art.unarchived_logo_bytes == 1  # only "bare"


# ---------------------------------------------------------------------------
# 8if3b L2 — one key function on both sides.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, is_url, expected",
    [
        ("https://cdn.example/a/X.png?v=2#frag", True, "x.png"),
        ("/data/logos/X.png?v=2", True, "x.png"),
        ("teams/alpha/logo.png?style=1", True, "logo.png"),
        ("C:\\logos\\X.png", True, "x.png"),
        ("/data/logos/My%20Logo.png", True, "my logo.png"),
        # A literal filename keeps its query-like characters.
        ("odd?name.png", False, "odd?name.png"),
        ("sub/My Logo.png", False, "my logo.png"),
        ("", True, None),
        (None, False, None),
        ("/data/logos/", True, "logos"),
    ],
)
def test_logo_file_key(value, is_url, expected):
    assert logos_mod.logo_file_key(value, is_url=is_url) == expected


def test_the_producer_uses_the_importers_key_function():
    """Agreement by construction, not by two copies kept in step."""
    assert backup_mod.logo_file_key is logos_mod.logo_file_key


def test_the_importer_file_match_strips_a_destination_query_string():
    """The producer always stripped it; the importer did not, so an archived
    ``x.png`` never matched a destination ``…/x.png?v=2``."""
    plan = plan_logo_matches(
        [{"id": 1, "filename": "x.png"}],
        dest_logos=[{"id": 70, "url": "https://cdn.example/img/x.png?v=2"}],
        remap=IdRemapTable(),
    )
    assert plan == [(70, "file")]


def test_the_importer_file_match_decodes_a_destination_url():
    plan = plan_logo_matches(
        [{"id": 1, "filename": "My Logo.png"}],
        dest_logos=[{"id": 71, "url": "/data/elsewhere/My%20Logo.png"}],
        remap=IdRemapTable(),
    )
    assert plan == [(71, "file")]


def test_a_decoded_key_still_requires_a_unique_match():
    plan = plan_logo_matches(
        [{"id": 1, "filename": "My Logo.png"}],
        dest_logos=[
            {"id": 71, "url": "/data/a/My%20Logo.png"},
            {"id": 72, "url": "/data/b/My Logo.png"},
        ],
        remap=IdRemapTable(),
    )
    assert plan == [(None, "ambiguous")]


# ---------------------------------------------------------------------------
# 8if3b L3 — percent-encoding decoded, traversal guards intact.
# ---------------------------------------------------------------------------


def test_an_encoded_hosted_url_correlates_to_its_local_file():
    index = backup_mod._build_source_logo_index(
        [{"id": 1, "name": "Mine", "url": "/data/logos/sub/My%20Logo.png"}]
    )
    matches, ambiguous = index.correlate(["sub/My Logo.png"])
    assert matches["sub/My Logo.png"]["id"] == 1
    assert ambiguous == []


def test_an_encoded_relative_url_correlates_by_basename():
    index = backup_mod._build_source_logo_index(
        [{"id": 2, "name": "Mine", "url": "provider/path/My%20Logo.png?x=1"}]
    )
    matches, _ambiguous = index.correlate(["My Logo.png"])
    assert matches["My Logo.png"]["id"] == 2


@pytest.mark.parametrize(
    "url, local, basename_may_bind",
    [
        # An encoded slash must not turn one segment into two.
        ("/data/logos/sub%2Fx.png", "sub/x.png", False),
        ("/data/logos/sub%2fx.png", "sub/x.png", False),
        ("/data/logos/sub%5Cx.png", "sub/x.png", False),
        # Nor an encoded dot segment climb out of the folder. Where the url's
        # REAL last segment is "x.png" the basename tier may still bind it
        # (that is ordinary basename evidence); the path tier never does.
        ("/data/logos/%2E%2E/x.png", "x.png", True),
        ("/data/logos/%2e%2e%2Fx.png", "x.png", False),
        ("/data/logos/a/%2E%2E/x.png", "x.png", True),
        ("/data/logos/../x.png", "x.png", True),
        # Decoded exactly once: %252F is a literal "%2F", never a separator.
        ("/data/logos/sub%252Fx.png", "sub/x.png", False),
        # A NUL or control byte is never decoded into a key.
        ("/data/logos/x%00.png", "x.png", False),
    ],
)
def test_encoded_separators_and_dot_segments_never_correlate(url, local, basename_may_bind):
    """Decoding is a matching aid that can never add path structure."""
    assert backup_mod._hosted_logo_rel_key(url) != local.lower()
    index = backup_mod._build_source_logo_index([{"id": 3, "name": "T", "url": url}])
    matches, _ambiguous = index.correlate([local])
    if not basename_may_bind:
        assert matches == {}


@pytest.mark.parametrize(
    "value",
    [
        "/data/logos/a%2Fb.png",
        "/data/logos/a%5Cb.png",
        "/data/logos/%2E%2E",
        "/data/logos/%2e",
        "/data/logos/x%00.png",
        "/data/logos/x%0A.png",
        "/data/logos/%FF%FE.png",
    ],
)
def test_no_key_ever_contains_a_separator_or_dot_segment(value):
    for key in (
        logos_mod.logo_file_key(value, is_url=True),
        backup_mod._hosted_logo_rel_key(value),
    ):
        if key is None:
            continue
        assert "\\" not in key
        assert "\x00" not in key and "\n" not in key
        assert key not in (".", "..")
    file_key = logos_mod.logo_file_key(value, is_url=True)
    assert file_key is None or "/" not in file_key
    rel_key = backup_mod._hosted_logo_rel_key(value)
    if rel_key is not None:
        assert all(seg not in ("", ".", "..") for seg in rel_key.split("/"))


@pytest.mark.parametrize(
    "segment, expected",
    [
        ("My%20Logo.png", "My Logo.png"),
        ("plain.png", "plain.png"),
        ("caf%C3%A9.png", "caf\u00e9.png"),
        # Every unsafe decode keeps the raw segment, unchanged.
        ("a%2Fb.png", "a%2Fb.png"),
        ("a%2fb.png", "a%2fb.png"),
        ("a%5Cb.png", "a%5Cb.png"),
        ("%2E%2E", "%2E%2E"),
        ("%2e", "%2e"),
        (".%2E", ".%2E"),
        ("x%00.png", "x%00.png"),
        ("x%0A.png", "x%0A.png"),
        ("x%7F.png", "x%7F.png"),
        ("%FF%FE.png", "%FF%FE.png"),
        # Exactly one decode.
        ("a%252Fb.png", "a%2Fb.png"),
    ],
)
def test_decode_logo_path_segment(segment, expected):
    assert logos_mod.decode_logo_path_segment(segment) == expected


def test_a_raw_dot_segment_in_a_hosted_url_is_no_path_evidence():
    assert backup_mod._hosted_logo_rel_key("/data/logos/../x.png") is None
    assert backup_mod._hosted_logo_rel_key("/data/logos/a/./x.png") is None


def test_an_unsafe_encoding_matches_only_its_identical_literal():
    """The raw segment is kept, so it can still equal itself, never more."""
    assert logos_mod.logo_file_key("/data/logos/a%2Fb.png", is_url=True) == "a%2fb.png"
    assert backup_mod._hosted_logo_rel_key("/data/logos/a%2Fb.png") == "a%2fb.png"


# ---------------------------------------------------------------------------
# 8if3b test gap — a path-tier logo with a basename rival on another host.
# ---------------------------------------------------------------------------


_UUID_NAME = "0123456789abcdef0123456789abcdef.png"


def test_a_hosted_path_logo_with_a_rival_on_another_host_binds_nothing():
    index = backup_mod._build_source_logo_index([
        {"id": 45, "name": "Hosted", "url": "/data/logos/logo.png"},
        {"id": 46, "name": "Other host", "url": "https://other-host.example/img/logo.png?s=1"},
    ])
    matches, ambiguous = index.correlate(["logo.png"])
    assert matches == {}
    assert ambiguous == ["logo.png"]


def test_a_legacy_path_logo_beats_a_rival_on_another_host():
    index = backup_mod._build_source_logo_index([
        {"id": 47, "name": "Other host", "url": "https://other-host.example/img/%s" % _UUID_NAME},
        {"id": 48, "name": "Legacy", "url": "http://ecm.local:6100/uploads/logos/%s" % _UUID_NAME},
    ])
    matches, ambiguous = index.correlate([_UUID_NAME])
    assert matches[_UUID_NAME]["id"] == 48
    assert ambiguous == []


# ---------------------------------------------------------------------------
# 8if3b L4 — the sync gather reports the ambiguous-local-file count.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sync_gather_reports_ambiguous_local_files_in_notes(tmp_path):
    local_dir = tmp_path / "uploads" / "logos"
    local_dir.mkdir(parents=True)
    (local_dir / "logo.png").write_bytes(_PNG)
    team_a = {"id": 60, "name": "Team A", "url": "teams/alpha/logo.png"}
    team_b = {"id": 61, "name": "Team B", "url": "teams/bravo/logo.png?style=1"}

    notes: list[str] = []
    with patch.object(backup_mod, "CONFIG_DIR", tmp_path), patch.object(
        backup_mod, "_fetch_source_logos", AsyncMock(return_value=[team_a, team_b])
    ):
        await dbas_sync_engine._gather_live_logos(notes=notes)

    assert len(notes) == 1
    assert notes[0].startswith("1 logo file(s) in ECM's own logo folder")
    assert "Nothing was lost" in notes[0]


@pytest.mark.asyncio
async def test_the_sync_gather_adds_no_note_without_ambiguity(tmp_path):
    notes: list[str] = []
    with patch.object(backup_mod, "CONFIG_DIR", tmp_path), patch.object(
        backup_mod, "_fetch_source_logos", AsyncMock(return_value=[])
    ):
        await dbas_sync_engine._gather_live_logos(notes=notes)
    assert notes == []


@pytest.mark.asyncio
async def test_a_sync_cycle_carries_the_ambiguity_note_on_its_report(tmp_path):
    from tests.fixtures.sync_harness import (
        StatefulDispatcharrFake,
        SyncHarness,
        make_sync_target,
    )

    config_dir = tmp_path / "config"
    local_dir = config_dir / "uploads" / "logos"
    local_dir.mkdir(parents=True)
    (local_dir / "logo.png").write_bytes(_PNG)
    source = StatefulDispatcharrFake.seeded_source()
    source.logos.create({"name": "Team A", "url": "teams/alpha/logo.png"})
    source.logos.create({"name": "Team B", "url": "teams/bravo/logo.png"})

    report = await SyncHarness(
        source=source, dest=StatefulDispatcharrFake.empty_dest(),
        target=make_sync_target(sync_logos=True), config_dir=config_dir,
    ).run(confirm_apply=False, ledger_dir=tmp_path)

    notes = [n for n in report.notes if "own logo folder" in n]
    assert len(notes) == 1 and notes[0].startswith("1 logo file(s)")


# ---------------------------------------------------------------------------
# 260mc L1 — the backup asks; only a failed fetch is "source unavailable".
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unserveable_logo_the_source_does_serve_is_archived(tmp_path):
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE], {193: _PNG}, client_out=clients,
        source_channels=[{"id": 5, "name": "UEFA 1", "channel_number": 1, "logo_id": 193}],
    )

    assert art.logos_source_unavailable == 0
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories
    meta = _metadata_by_filename(art)
    assert meta["logo.png"]["id"] == 193
    with zipfile.ZipFile(art.zip_path) as zf:
        assert zf.read("binary/logos/logo.png") == _PNG

    # Restore uploads those bytes and binds the channel; nothing is unavailable.
    for dry in (True, False):
        report, client = await _restore(art, is_dry_run=dry)
        assert report.logos_source_unavailable == 0
        assert report.logo_misses == 0
    client.upload_logo_file.assert_awaited_once()
    client.update_channel.assert_awaited_once_with(505, {"logo_id": 980})


@pytest.mark.asyncio
async def test_an_unserveable_logo_whose_fetch_fails_is_source_unavailable_not_a_miss(tmp_path):
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE], {}, client_out=clients
    )

    assert art.logos_source_unavailable == 1
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories
    # Same outbound path as every other logo: the id-keyed cache endpoint.
    assert [c.args[0] for c in clients[0].fetch_logo_image.await_args_list] == [193]


class _RaisingImages(dict):
    """A ``logo_images`` map whose every fetch raises (a transport failure)."""

    def get(self, _key, _default=None):
        raise RuntimeError("upstream exploded")


@pytest.mark.asyncio
async def test_an_unserveable_fetch_that_raises_is_source_unavailable(tmp_path):
    art = await _build_artifact_with_source_logos(tmp_path, [_RELATIVE], _RaisingImages())
    assert art.logos_source_unavailable == 1
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories


@pytest.mark.asyncio
async def test_hosted_logos_are_fetched_before_unserveable_ones(tmp_path):
    """An unserveable probe must never spend fetch budget a hosted logo needs."""
    clients: list = []
    await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE, _HOSTED], {13: _PNG}, client_out=clients
    )
    assert [c.args[0] for c in clients[0].fetch_logo_image.await_args_list] == [13, 193]


@pytest.mark.asyncio
async def test_an_unserveable_fetch_supersedes_a_correlated_local_copy(tmp_path):
    fresh = _PNG + b"fresh"
    unique = {"id": 50, "name": "Local Copy", "url": "provider/path/local.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [unique], {50: fresh}, local_logos={"local.png": _PNG},
    )
    meta = _metadata_by_filename(art)
    assert [m["filename"] for m in meta.values() if m.get("id") == 50] == ["local.png"]
    with zipfile.ZipFile(art.zip_path) as zf:
        assert zf.read("binary/logos/local.png") == fresh
    assert art.logos_source_unavailable == 0


@pytest.mark.asyncio
async def test_sync_still_does_not_fetch_unserveable_logos(tmp_path):
    from tests.fixtures.sync_harness import (
        StatefulDispatcharrFake,
        SyncHarness,
        make_sync_target,
    )

    source = StatefulDispatcharrFake.seeded_source()
    source.logos.create({"name": "Rel", "url": "fenerbahce/logo.png"})
    await SyncHarness(
        source=source, dest=StatefulDispatcharrFake.empty_dest(),
        target=make_sync_target(sync_logos=True),
    ).run(confirm_apply=False, ledger_dir=tmp_path)
    assert source.logo_fetch_calls == []


# ---------------------------------------------------------------------------
# 260mc L2 — the skip row names the channels that used the logo.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_unavailable_skip_row_names_its_channels(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE], {},
        source_channels=[
            {"id": 5, "name": "UEFA 1", "channel_number": 1, "logo_id": 193},
            {"id": 6, "name": "UEFA 2", "channel_number": 2, "logo_id": 193},
            {"id": 7, "name": "Other", "channel_number": 3},
        ],
    )

    dry, _ = await _restore(art, is_dry_run=True)
    applied, _ = await _restore(art, is_dry_run=False)

    for report, ids in ((dry, [None, None]), (applied, [505, 506])):
        rows = [
            d for d in report.category(EntityType.LOGO).skip_details
            if d.reason == SkipReason.LOGO_SOURCE_UNAVAILABLE
        ]
        assert len(rows) == 1
        assert [c.name for c in rows[0].channels] == ["UEFA 1", "UEFA 2"]
        # A dry run never shows a provisional channel id.
        assert [c.channel_id for c in rows[0].channels] == ids


def test_a_skip_row_without_channels_serialises_an_empty_list():
    report = RestoreReport(is_dry_run=False)
    report.record_logo_source_unavailable(label="x", source_export_id=1, is_dry_run=False)
    row = report.category(EntityType.LOGO).skip_details[0]
    assert row.channels == []
    assert row.model_dump()["channels"] == []


@pytest.mark.asyncio
async def test_the_sync_unavailable_skip_row_names_its_channels(tmp_path):
    from tests.fixtures.sync_harness import (
        StatefulDispatcharrFake,
        SyncHarness,
        make_sync_target,
    )

    source = StatefulDispatcharrFake.seeded_source()
    created = source.logos.create({"name": "Rel", "url": "fenerbahce/logo.png"})
    cnn = next(r for r in source.channels.rows.values() if r.get("name") == "CNN")
    cnn["logo_id"] = created["id"]

    report = await SyncHarness(
        source=source, dest=StatefulDispatcharrFake.empty_dest(),
        target=make_sync_target(sync_logos=True),
    ).run(confirm_apply=True, ledger_dir=tmp_path)

    rows = [
        d for d in report.category(EntityType.LOGO).skip_details
        if d.reason == SkipReason.LOGO_SOURCE_UNAVAILABLE
    ]
    assert [c.name for c in rows[0].channels] == ["CNN"]


# ---------------------------------------------------------------------------
# 260mc L3 — the uploads-folder copy restores: upload, nothing unavailable,
# channel bound.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_relative_logo_whose_bytes_ecm_holds_locally_restores_by_upload(tmp_path):
    local = {"id": 50, "name": "Local Copy", "url": "provider/path/local.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [local], {}, local_logos={"local.png": _PNG},
        source_channels=[{"id": 5, "name": "Local TV", "channel_number": 1, "logo_id": 50}],
    )

    dry, _ = await _restore(art, is_dry_run=True)
    applied, client = await _restore(art, is_dry_run=False)

    for report in (dry, applied):
        assert report.logos_source_unavailable == 0
        assert _unavailable_rows(report) == []
        assert report.logo_misses == 0
    client.upload_logo_file.assert_awaited_once()
    client.create_logo.assert_not_awaited()
    client.update_channel.assert_awaited_once_with(505, {"logo_id": 980})
