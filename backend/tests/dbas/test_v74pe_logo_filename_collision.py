"""Uploads-folder logo files must not bind to the WRONG source logo
(bead enhancedchannelmanager-v74pe).

THE DEFECT. The backup builder correlates each file in ECM's own
``/config/uploads/logos/`` to a SOURCE Dispatcharr logo so the restore can
attach the bytes to the right record. It joined on the URL BASENAME alone and,
on a collision, the lowest logo id won. Relative provider paths routinely end in
generic names (``teams/a/logo.png``, ``teams/b/logo.png``), so one local
``logo.png`` was stamped onto an arbitrary provider logo: that logo dropped out
of the "source unavailable" count, and a restore UPLOADED the local bytes for it
and bound its channels to an image that was never theirs. Silent: no miss, no
warning, nothing in the task detail.

THE RULE.

* The strongest key wins: a source url whose PATH corresponds to the local file
  (ECM's legacy ``/uploads/logos/<rel>`` static mount, or Dispatcharr's
  ``/data/logos/<rel>``) matches on the full relative path.
* Only when no such path exists does the basename apply, and only when it is
  UNAMBIGUOUS: exactly one source logo and exactly one local file carry it.
* A collision binds NOTHING. The local file is still archived (uncorrelated),
  each candidate source logo falls through to its normal accounting
  (fetched / remote / source unavailable / miss), and the collision is counted
  and logged rather than guessed.
* Backup, restore and sync share the one correlation, so they agree.
"""
from __future__ import annotations

import json
import logging
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from dbas.restore_artifact import decode_artifact_to_plan
from dbas.restore_contracts import EntityType
from routers import backup as backup_mod
from routers.backup import ARTIFACT_BINARY_METADATA, validate_artifact_manifest
from tasks import dbas_sync_engine
from tests.dbas.test_restore_roundtrip import _build_artifact_with_source_logos
from tests.dbas.test_v4bh6_relative_logo_urls import _PNG, _restore, _unavailable_rows

# Two unrelated provider logos whose relative paths share a generic basename.
_TEAM_A = {"id": 60, "name": "Team A", "url": "teams/alpha/logo.png"}
_TEAM_B = {"id": 61, "name": "Team B", "url": "teams/bravo/logo.png?style=1"}


def _metadata_by_filename(art) -> dict[str, dict]:
    with zipfile.ZipFile(art.zip_path) as zf:
        meta = json.loads(zf.read(ARTIFACT_BINARY_METADATA))
    return {entry["filename"]: entry for entry in meta["logos"]}


def _logo_rows(art) -> dict:
    with zipfile.ZipFile(art.zip_path) as zf:
        plan = decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))
    return plan.category(EntityType.LOGO).entities


# ---------------------------------------------------------------------------
# BACKUP — the collision binds nothing and is visible.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_basename_collision_binds_the_local_file_to_no_logo(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    art = await _build_artifact_with_source_logos(
        tmp_path, [_TEAM_A, _TEAM_B], {}, local_logos={"logo.png": _PNG}
    )

    # The local file is still archived, but correlated to NEITHER logo.
    entry = _metadata_by_filename(art)["logo.png"]
    assert "id" not in entry and "name" not in entry
    # So both logos keep their honest classification: the source cannot serve
    # either of them. Pre-fix, id 60 silently "had" the local bytes and this was 1.
    assert art.logos_source_unavailable == 2
    assert art.unarchived_logo_bytes == 0
    assert "logos" not in art.degraded_categories
    # The collision is visible, never silent.
    assert art.ambiguous_local_logo_files == 1
    assert any(
        "ambiguous" in record.getMessage().lower() for record in caplog.records
    )


@pytest.mark.asyncio
async def test_a_collision_between_remote_logos_binds_nothing(tmp_path):
    remote_a = {"id": 70, "name": "Net A", "url": "https://cdn-a.example/x/logo.png"}
    remote_b = {"id": 71, "name": "Net B", "url": "https://cdn-b.example/y/logo.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [remote_a, remote_b], {}, local_logos={"logo.png": _PNG}
    )

    assert "id" not in _metadata_by_filename(art)["logo.png"]
    assert art.ambiguous_local_logo_files == 1
    # Each remote logo restores from its own URL, not from the local bytes.
    rows = {row.get("id"): row for row in _logo_rows(art) if row.get("id")}
    assert rows[70]["url"] == remote_a["url"] and "content_b64" not in rows[70]
    assert rows[71]["url"] == remote_b["url"] and "content_b64" not in rows[71]


@pytest.mark.asyncio
async def test_two_local_files_with_one_basename_bind_to_no_logo(tmp_path):
    """The collision can be on the LOCAL side: two files, one candidate logo.
    Either guess would put two byte records on one source id."""
    remote = {"id": 72, "name": "Net", "url": "https://cdn.example/logo.png"}
    local_dir = tmp_path / "uploads" / "logos" / "a"
    local_dir.mkdir(parents=True)
    (tmp_path / "uploads" / "logos" / "b").mkdir()
    (local_dir / "logo.png").write_bytes(_PNG)
    (tmp_path / "uploads" / "logos" / "b" / "logo.png").write_bytes(_PNG)

    art = await _build_artifact_with_source_logos(tmp_path, [remote], {})

    meta = _metadata_by_filename(art)
    assert "id" not in meta["a/logo.png"] and "id" not in meta["b/logo.png"]
    assert art.ambiguous_local_logo_files == 2


@pytest.mark.asyncio
async def test_a_unique_basename_still_correlates(tmp_path):
    """The legitimate basename case keeps working: one candidate, one file."""
    unique = {"id": 50, "name": "Local Copy", "url": "provider/path/local.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [unique, _TEAM_A], {}, local_logos={"local.png": _PNG}
    )

    entry = _metadata_by_filename(art)["local.png"]
    assert entry["id"] == 50 and entry["name"] == "Local Copy"
    assert art.ambiguous_local_logo_files == 0
    assert art.logos_source_unavailable == 1  # only Team A


# ---------------------------------------------------------------------------
# The strongest key: a full path that corresponds to the local file.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_legacy_ecm_upload_url_matches_by_full_path_over_a_colliding_basename(
    tmp_path,
):
    """ECM's own legacy Logo Manager (v0.12.2, removed in 275c9b34b) wrote
    ``<uuid>.<ext>`` into /config/uploads/logos and registered the Dispatcharr
    logo as ``<ecm>/uploads/logos/<uuid>.<ext>``. That path IS the mapping.
    A lower-id provider logo with the same basename must not steal it."""
    name = "3f2a9c0e8b7d4e6f9a1b2c3d4e5f6a7b.png"
    impostor = {"id": 79, "name": "Impostor", "url": "provider/%s" % name}
    legacy = {
        "id": 80, "name": "Legacy Upload",
        "url": "http://ecm.local:6100/uploads/logos/%s" % name,
    }
    art = await _build_artifact_with_source_logos(
        tmp_path, [impostor, legacy], {}, local_logos={name: _PNG},
        source_channels=[{"id": 5, "name": "Legacy", "channel_number": 1, "logo_id": 80}],
    )

    assert _metadata_by_filename(art)[name]["id"] == 80
    assert art.ambiguous_local_logo_files == 0
    assert art.logos_source_unavailable == 1  # the impostor, which has no bytes

    applied, client = await _restore(art, is_dry_run=False)
    # The legacy logo is restored from the archived bytes and its channel bound
    # to that upload; the impostor is reported, never given the image.
    client.upload_logo_file.assert_awaited_once()
    client.update_channel.assert_awaited_once_with(505, {"logo_id": 980})
    assert _unavailable_rows(applied) == [79]


@pytest.mark.asyncio
async def test_a_hosted_data_logo_matches_its_local_copy_by_full_path(tmp_path):
    """A ``/data/logos/<rel>`` logo whose local copy sits at the same relative
    path is the right owner of those bytes, even beside a lower-id basename
    twin. Its fetch fails here, so the local copy is the only image there is."""
    twin = {"id": 12, "name": "Twin", "url": "teams/drill-logo.png"}
    hosted = {"id": 13, "name": "Drill Uploaded Logo", "url": "/data/logos/drill-logo.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [twin, hosted], {13: None}, local_logos={"drill-logo.png": _PNG},
        source_channels=[{"id": 5, "name": "CNN", "channel_number": 1, "logo_id": 13}],
    )

    assert _metadata_by_filename(art)["drill-logo.png"]["id"] == 13
    assert art.ambiguous_local_logo_files == 0
    assert art.logos_source_unavailable == 1  # the twin

    applied, client = await _restore(art, is_dry_run=False)
    client.update_channel.assert_awaited_once_with(505, {"logo_id": 980})
    assert _unavailable_rows(applied) == [12]
    assert applied.logo_misses == 0


@pytest.mark.asyncio
async def test_a_hosted_data_logo_fetch_supersedes_its_full_path_local_copy(tmp_path):
    hosted = {"id": 13, "name": "Drill Uploaded Logo", "url": "/data/logos/drill-logo.png"}
    fresh = _PNG + b"fresh"
    art = await _build_artifact_with_source_logos(
        tmp_path, [hosted], {13: fresh}, local_logos={"drill-logo.png": _PNG},
    )

    meta = _metadata_by_filename(art)
    # One record for id 13, carrying the authoritative Dispatcharr bytes.
    assert [m for m in meta.values() if m.get("id") == 13] == [meta["drill-logo.png"]]
    with zipfile.ZipFile(art.zip_path) as zf:
        assert zf.read("binary/logos/drill-logo.png") == fresh


# ---------------------------------------------------------------------------
# RESTORE — the colliding artifact binds the right image (here: none).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_of_a_colliding_artifact_never_binds_the_wrong_image(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [_TEAM_A, _TEAM_B], {}, local_logos={"logo.png": _PNG},
        source_channels=[
            {"id": 5, "name": "Team A TV", "channel_number": 1, "logo_id": 60},
            {"id": 6, "name": "Team B TV", "channel_number": 2, "logo_id": 61},
        ],
    )

    dry, _ = await _restore(art, is_dry_run=True)
    applied, client = await _restore(art, is_dry_run=False)

    for report in (dry, applied):
        assert report.logos_source_unavailable == 2
        assert _unavailable_rows(report) == [60, 61]
        assert report.logo_misses == 0
    # The local file still travels (it is real bytes ECM held), but no channel
    # is bound to it: pre-fix, Team A TV was bound to the uploaded logo.png.
    client.update_channel.assert_not_awaited()


# ---------------------------------------------------------------------------
# SYNC — the same correlation, the same verdict.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_gather_agrees_with_the_backup_on_a_collision(tmp_path):
    local_dir = tmp_path / "uploads" / "logos"
    local_dir.mkdir(parents=True)
    (local_dir / "logo.png").write_bytes(_PNG)

    with patch.object(backup_mod, "CONFIG_DIR", tmp_path), patch.object(
        backup_mod, "_fetch_source_logos", AsyncMock(return_value=[_TEAM_A, _TEAM_B])
    ):
        records = await dbas_sync_engine._gather_live_logos()

    local = [r for r in records if r.get(dbas_sync_engine._LOGO_REL_KEY)]
    assert len(local) == 1 and "id" not in local[0]
    unavailable_ids = sorted(
        r["id"] for r in records
        if r.get("id") in (60, 61) and not r.get(dbas_sync_engine._LOGO_REL_KEY)
    )
    assert unavailable_ids == [60, 61]


# ---------------------------------------------------------------------------
# The correlation itself.
# ---------------------------------------------------------------------------


def test_correlation_is_deterministic_and_never_guesses():
    index = backup_mod._build_source_logo_index([
        _TEAM_B, _TEAM_A,
        {"id": 90, "name": "Solo", "url": "https://cdn.example/solo.png"},
        {"id": 91, "name": "Hosted", "url": "/data/logos/sub/deep.png"},
        {"id": 92, "name": "Other deep", "url": "elsewhere/deep.png"},
    ])
    matches, ambiguous = index.correlate(
        ["logo.png", "SOLO.png", "sub/deep.png", "unknown.png"]
    )

    assert "logo.png" not in matches
    assert matches["SOLO.png"]["id"] == 90
    assert matches["sub/deep.png"]["id"] == 91  # full path, not the basename twin
    assert "unknown.png" not in matches
    assert ambiguous == ["logo.png"]


def test_a_logo_located_by_path_is_not_a_basename_candidate_elsewhere():
    """``/data/logos/sub/deep.png`` lives at ``sub/deep.png``; a root
    ``deep.png`` is not it, so the one remaining candidate is unambiguous."""
    index = backup_mod._build_source_logo_index([
        {"id": 91, "name": "Hosted", "url": "/data/logos/sub/deep.png"},
        {"id": 92, "name": "Other deep", "url": "elsewhere/deep.png"},
    ])
    matches, ambiguous = index.correlate(["deep.png"])

    assert matches["deep.png"]["id"] == 92
    assert ambiguous == []


def test_two_logos_claiming_one_full_path_bind_nothing():
    index = backup_mod._build_source_logo_index([
        {"id": 1, "name": "A", "url": "http://ecm-a.local/uploads/logos/x.png"},
        {"id": 2, "name": "B", "url": "http://ecm-b.local/uploads/logos/x.png"},
    ])
    matches, ambiguous = index.correlate(["x.png"])

    assert matches == {}
    assert ambiguous == ["x.png"]
