"""Relative (non-/data, non-absolute) Dispatcharr logo URLs (bead
enhancedchannelmanager-v4bh6, GitHub #1061).

THE DEFECT. Dispatcharr's ``LogoViewSet.cache`` (``serve_local_or_remote_image``
on 0.33.0) serves exactly two URL shapes: a path that starts with ``/data`` (a
file on its own volume) and an absolute ``http(s)://`` address (a remote it
proxies). Anything else raises ``Http404``. ``apply_logos_from_epg_icon_url``
copies an EPG ``icon_url`` verbatim, so a real instance can hold hundreds of
logos whose ``url`` is a RELATIVE provider path such as
``uefa.europa/Besiktas/Celtic/logo.png?style=1``. The backup classified every
non-absolute URL as "Dispatcharr-hosted, bytes required", fetched all of them,
got 298 of 298 404s, and marked the logos category degraded on every nightly
run. That trains the operator to ignore the one warning that matters: a
genuinely missing ``/data/logos/*.png`` file.

THE RULE (policy decision of 2026-12-02). A logo whose URL is neither absolute
``http(s)`` nor Dispatcharr-hosted is "source unavailable": the source instance
cannot serve it either, so the replica losing it is not a loss. It is
INFORMATIONAL, never a miss, never a degraded category, never the red banner,
and it is not re-created (a row whose image 404s is worse than an honest
absence). ONE classifier decides it, and the backup producer, the restore
importer (dry-run and apply) and the cross-instance sync all consult it, so the
three surfaces report the same count for the same logos.

THE GUARD AGAINST OVER-CORRECTION. A ``/data``-prefixed logo whose fetch fails
is still a miss and still degrades the category; an absolute URL is untouched.
"""
from __future__ import annotations

import base64
import zipfile
from unittest.mock import AsyncMock

import pytest

from dbas.channel_reattach import reattach_channel_logos
from dbas.importers.logos import (
    LOGO_SOURCE_HOSTED,
    LOGO_SOURCE_REMOTE,
    LOGO_SOURCE_UNSERVEABLE,
    import_logos,
    logo_source_kind,
)
from dbas.restore_artifact import decode_artifact_to_plan, logo_content_provider
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreOutcome,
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

# The reporter's real shape, verbatim from an EPG icon_url.
_RELATIVE_URL = "uefa.europa/Besiktas/Celtic/logo.png?style=1&logo=true&fallback=true&badge=%20"
_RELATIVE_A = {"id": 193, "name": "Besiktas v Celtic", "url": _RELATIVE_URL}
_RELATIVE_B = {"id": 194, "name": "Fenerbahce", "url": "fenerbahce/logo.png"}
_HOSTED = {"id": 13, "name": "Drill Uploaded Logo", "url": "/data/logos/drill-logo.png"}
_REMOTE = {"id": 21, "name": "ESPN", "url": "https://cdn.example.com/espn.png"}


# ---------------------------------------------------------------------------
# The classifier — the one rule every surface consults.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://cdn.example/x.png", LOGO_SOURCE_REMOTE),
        ("HTTPS://cdn.example/x.png", LOGO_SOURCE_REMOTE),
        ("/data/logos/x.png", LOGO_SOURCE_HOSTED),
        ("  /data/logos/x.png  ", LOGO_SOURCE_HOSTED),
        # Dispatcharr's own predicate is ``startswith("/data")``, so an unusual
        # path under that prefix is something it WOULD try to serve from disk.
        # Erring toward hosted keeps a failed fetch an honest miss.
        ("/data", LOGO_SOURCE_HOSTED),
        ("/datastore/x.png", LOGO_SOURCE_HOSTED),
        ("/DATA/logos/x.png", LOGO_SOURCE_HOSTED),
        (_RELATIVE_URL, LOGO_SOURCE_UNSERVEABLE),
        ("logos/x.png", LOGO_SOURCE_UNSERVEABLE),
        ("x.png", LOGO_SOURCE_UNSERVEABLE),
        ("/media/logos/x.png", LOGO_SOURCE_UNSERVEABLE),
        ("//cdn.example/x.png", LOGO_SOURCE_UNSERVEABLE),
        ("file:///data/logos/x.png", LOGO_SOURCE_UNSERVEABLE),
        # Bead …-260mc L4: the edges the review asked to pin.
        ("  https://x/y.png", LOGO_SOURCE_REMOTE),  # leading blanks are trimmed
        ("Http://x", LOGO_SOURCE_REMOTE),  # the scheme is case-insensitive
        ("data:image/png;base64,iVBORw0KGgo=", LOGO_SOURCE_UNSERVEABLE),  # not /data
        ("C:\\logos\\x.png", LOGO_SOURCE_UNSERVEABLE),  # a Windows path
        ("/data/logos/x.png?v=2#f", LOGO_SOURCE_HOSTED),  # query on a /data url
        # No usable URL at all is NOT a relative path. It keeps the pre-existing
        # treatment (bytes required, a failed fetch is a counted miss): this
        # bead only reclassifies the one shape it has evidence about.
        ("", LOGO_SOURCE_HOSTED),
        ("   ", LOGO_SOURCE_HOSTED),
        (None, LOGO_SOURCE_HOSTED),
        ("logos/x\x00.png", LOGO_SOURCE_HOSTED),
        ("http://cdn.example/x\n.png", LOGO_SOURCE_HOSTED),
    ],
)
def test_logo_source_kind(url, expected):
    assert logo_source_kind({"id": 1, "url": url}) == expected


def test_a_record_with_no_url_key_is_not_reclassified():
    assert logo_source_kind({"id": 1}) == LOGO_SOURCE_HOSTED


# ---------------------------------------------------------------------------
# BACKUP — the producer. Reporter's exact scenario: only relative URLs.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backup_of_only_relative_url_logos_is_not_degraded(tmp_path):
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE_A, _RELATIVE_B], {}, client_out=clients
    )

    assert "logos" not in art.degraded_categories
    assert art.unarchived_logo_bytes == 0
    assert art.logos_source_unavailable == 2
    # Asked for once each through the same id-keyed endpoint (bead …-260mc
    # L1); Dispatcharr declined, so they are source unavailable, not misses.
    fetched = sorted(call.args[0] for call in clients[0].fetch_logo_image.await_args_list)
    assert fetched == [193, 194]

    # Still INVENTORIED: the rows travel as metadata so restore can name them.
    with zipfile.ZipFile(art.zip_path) as zf:
        plan = decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))
    rows = {e["id"]: e for e in plan.category(EntityType.LOGO).entities}
    assert rows[193]["url"] == _RELATIVE_URL
    assert rows[194]["url"] == "fenerbahce/logo.png"
    assert "content_b64" not in rows[193] and "filename" not in rows[193]


@pytest.mark.asyncio
async def test_a_failed_data_logo_fetch_still_degrades_beside_relative_ones(tmp_path):
    """The over-correction guard: the hosted miss is still a miss."""
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE_A, _HOSTED, _RELATIVE_B], {13: None}, client_out=clients
    )

    assert "logos" in art.degraded_categories
    assert art.unarchived_logo_bytes == 1
    assert art.logos_source_unavailable == 2
    fetched = [call.args[0] for call in clients[0].fetch_logo_image.await_args_list]
    # The hosted logo first, then the unserveable ones (bead …-260mc L1).
    assert fetched == [13, 193, 194]


@pytest.mark.asyncio
async def test_an_unusual_data_prefixed_logo_is_fetched_and_its_failure_counted(tmp_path):
    """Triage risk #5: an odd-but-/data URL must not be laundered into
    "source unavailable", or a real loss would be understated."""
    odd = {"id": 40, "name": "Odd", "url": "/datastore/odd.png"}
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [odd], {40: None}, client_out=clients
    )

    assert art.unarchived_logo_bytes == 1
    assert art.logos_source_unavailable == 0
    assert "logos" in art.degraded_categories
    clients[0].fetch_logo_image.assert_awaited()


@pytest.mark.asyncio
async def test_absolute_url_logos_are_unchanged(tmp_path):
    clients: list = []
    art = await _build_artifact_with_source_logos(
        tmp_path, [_REMOTE], {}, client_out=clients
    )

    # (This helper leaves two unrelated categories unstubbed, so only "logos"
    # is meaningful in degraded_categories here.)
    assert "logos" not in art.degraded_categories
    assert art.unarchived_logo_bytes == 0
    assert art.logos_source_unavailable == 0
    clients[0].fetch_logo_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_relative_logo_whose_bytes_ecm_holds_locally_is_not_unavailable(tmp_path):
    """ECM's own uploads dir can hold the file a relative URL names (correlated
    by basename). Those bytes ARE archived and restore by upload, so counting
    the logo as "source unavailable" would contradict the restore report."""
    local = {"id": 50, "name": "Local Copy", "url": "provider/path/local.png"}
    art = await _build_artifact_with_source_logos(
        tmp_path, [local], {}, local_logos={"local.png": _PNG}
    )

    assert art.logos_source_unavailable == 0
    assert art.unarchived_logo_bytes == 0


# ---------------------------------------------------------------------------
# RESTORE — dry-run and apply over the SAME real artifact.
# ---------------------------------------------------------------------------


async def _restore(art, *, is_dry_run: bool):
    """Run the logos importer + channel-logo reattach the way the orchestrator does."""
    with zipfile.ZipFile(art.zip_path) as zf:
        plan = decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))
        logos = plan.category(EntityType.LOGO).entities
        channels = plan.category(EntityType.CHANNEL).entities
        client = AsyncMock()
        client.get_all_logos_paginated = AsyncMock(return_value=[])
        client.create_logo = AsyncMock(return_value={"id": 970})
        client.upload_logo_file = AsyncMock(return_value={"id": 980})
        remap = IdRemapTable()
        for channel in channels:
            remap.add(EntityType.CHANNEL, channel["id"], 500 + channel["id"])
        report = RestoreReport(is_dry_run=is_dry_run)
        result = await import_logos(
            archive_logos=logos, archive_channels=channels, client=client,
            selected=True, report=report, ledger=RollbackLedger(restore_id="r"),
            remap=remap, is_dry_run=is_dry_run,
            content_provider=logo_content_provider(zf),
        )
        await reattach_channel_logos(
            client=client, report=report, remap=remap, archive_channels=channels,
            created_source_ids={c["id"] for c in channels},
            matched_existing_channels=None, is_dry_run=is_dry_run,
            would_create_logo_source_ids=result.would_create_source_ids,
        )
    return report, client


def _unavailable_rows(report):
    return sorted(
        d.source_export_id
        for d in report.category(EntityType.LOGO).skip_details
        if d.reason == SkipReason.LOGO_SOURCE_UNAVAILABLE
    )


@pytest.mark.asyncio
async def test_restore_reports_relative_logos_as_source_unavailable_not_a_miss(tmp_path):
    art = await _build_artifact_with_source_logos(
        tmp_path, [_RELATIVE_A, _RELATIVE_B, _REMOTE], {},
        source_channels=[
            {"id": 5, "name": "UEFA 1", "channel_number": 1, "logo_id": 193},
            {"id": 6, "name": "ESPN", "channel_number": 2, "logo_id": 21},
        ],
    )

    dry, _ = await _restore(art, is_dry_run=True)
    applied, apply_client = await _restore(art, is_dry_run=False)

    for report in (dry, applied):
        # No red banner, no drill-down row, no reattach-pass synthetic miss.
        assert report.logo_misses == 0
        assert report.logo_miss_details == []
        assert report.logos_source_unavailable == 2
        assert _unavailable_rows(report) == [193, 194]
        assert report.category(EntityType.LOGO).failed == 0

    # Same classification, same counts, preview and apply.
    assert dry.category(EntityType.LOGO).would_skip == applied.category(EntityType.LOGO).skipped == 2
    assert dry.category(EntityType.LOGO).would_create == applied.category(EntityType.LOGO).created == 1

    # Never re-created: only the remote logo was written, by URL.
    created_urls = [c.args[0]["url"] for c in apply_client.create_logo.await_args_list]
    assert created_urls == [_REMOTE["url"]]
    apply_client.upload_logo_file.assert_not_awaited()
    # The UEFA channel is left without a logo, the ESPN one is bound.
    apply_client.update_channel.assert_awaited_once_with(506, {"logo_id": 970})


@pytest.mark.asyncio
async def test_restore_still_reports_a_bytes_less_data_logo_as_a_miss(tmp_path):
    """A /data logo whose bytes the backup could not fetch stays a miss, beside
    relative ones that do not."""
    art = await _build_artifact_with_source_logos(
        tmp_path, [_HOSTED, _RELATIVE_A], {13: None},
        source_channels=[{"id": 5, "name": "CNN", "channel_number": 1, "logo_id": 13}],
    )

    applied, _ = await _restore(art, is_dry_run=False)

    assert applied.logo_misses == 1
    assert [d.source_export_id for d in applied.logo_miss_details] == [13]
    assert applied.logos_source_unavailable == 1


def test_source_unavailable_is_not_a_delivery_shortfall():
    """It must never downgrade the outcome: the source never had the image."""
    assert "logos_source_unavailable" not in RestoreReport.DELIVERY_SHORTFALL_FIELDS


@pytest.mark.asyncio
async def test_the_operator_line_names_it_without_calling_it_a_loss(tmp_path):
    from tasks.dbas_restore import DbasRestoreTask

    art = await _build_artifact_with_source_logos(tmp_path, [_RELATIVE_A], {})
    applied, _ = await _restore(art, is_dry_run=False)
    dry, _ = await _restore(art, is_dry_run=True)

    line = DbasRestoreTask._credential_reentry_suffix(applied)
    preview = DbasRestoreTask._credential_reentry_suffix(dry, is_preview=True)
    for text in (line, preview):
        assert "1 logo(s)" in text
        assert "source" in text
        assert "could not be reinstated" not in text
        assert "would not be reinstated" not in text


# ---------------------------------------------------------------------------
# SYNC — the third surface, through the stateful two-instance harness.
# ---------------------------------------------------------------------------


def _source_with_logos(logos):
    source = StatefulDispatcharrFake.seeded_source()
    created = [
        source.logos.create({"name": logo["name"], "url": logo["url"]}) for logo in logos
    ]
    cnn = next(r for r in source.channels.rows.values() if r.get("name") == "CNN")
    cnn["logo_id"] = created[0]["id"]
    return source, created


@pytest.mark.asyncio
async def test_sync_dry_run_and_apply_agree_on_relative_url_logos(tmp_path):
    source, created = _source_with_logos([_RELATIVE_A, _RELATIVE_B, _REMOTE])
    unavailable_ids = sorted(row["id"] for row in created[:2])

    dest = StatefulDispatcharrFake.empty_dest()
    dry = await SyncHarness(
        source=source, dest=dest, target=make_sync_target(sync_logos=True)
    ).run(confirm_apply=False, ledger_dir=tmp_path)
    applied = await SyncHarness(
        source=source, dest=dest, target=make_sync_target(sync_logos=True)
    ).run(confirm_apply=True, ledger_dir=tmp_path)

    for report in (dry, applied):
        assert report.logo_misses == 0
        assert report.logos_source_unavailable == 2
        assert _unavailable_rows(report) == unavailable_ids
        assert report.category(EntityType.LOGO).failed == 0
    assert dry.category(EntityType.LOGO).would_skip == applied.category(EntityType.LOGO).skipped

    assert applied.outcome == RestoreOutcome.SUCCESS
    # Nothing was fetched for a shape A's own cache endpoint 404s on.
    assert source.logo_fetch_calls == []
    # Not re-created on B; the remote one was.
    assert dest.logo_names() == {_REMOTE["name"].lower()}
    assert dest.channel_logo_name("CNN") is None


@pytest.mark.asyncio
async def test_restore_and_sync_report_the_same_count_for_the_same_logos(tmp_path):
    logos = [_RELATIVE_A, _RELATIVE_B, _HOSTED, _REMOTE]
    art = await _build_artifact_with_source_logos(tmp_path, logos, {13: _PNG})
    restored, _ = await _restore(art, is_dry_run=False)

    source, _ = _source_with_logos(logos)
    synced = await SyncHarness(
        source=source, dest=StatefulDispatcharrFake.empty_dest(),
        target=make_sync_target(sync_logos=True),
    ).run(confirm_apply=True, ledger_dir=tmp_path)

    assert art.logos_source_unavailable == 2
    assert restored.logos_source_unavailable == synced.logos_source_unavailable == 2
    assert restored.logo_misses == synced.logo_misses == 0
