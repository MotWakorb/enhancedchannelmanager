"""A channel's guide is relinked within the EPG source it used, never across sources.

The relink pass and the backup producer that feeds it, tested directly, plus
one restore round trip through a real backup artifact. The sync-engine side of
the same rule is ``tests/tasks/test_f5a5j1_epg_relink_by_source.py``.

On the destination, guide rows are ``{id, tvg_id, epg_source}``: the shape the
recorded Dispatcharr survey in ``tests/fixtures/dispatcharr_epg_lcn_recorded.json``
captured, including two sources carrying the same ``tvg_id``.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dbas.archive_keys import (
    ARCHIVE_EPG_SOURCE_NAME_KEY,
    ARCHIVE_EPG_SOURCE_TYPE_KEY,
    ARCHIVE_EPG_TVG_ID_KEY,
)
from dbas.channel_reattach import reattach_epg_links
from dbas.restore_contracts import (
    ChannelReattachMode,
    EntityType,
    IdRemapTable,
    RestoreReport,
)

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_epg_lcn_recorded.json"
)

XC_SOURCE = {"id": 31, "name": "XC Guide", "source_type": "xmltv"}
SHARED_SOURCE = {"id": 32, "name": "Shared Guide", "source_type": "xmltv"}


def _dest_client(*, sources, rows) -> AsyncMock:
    client = AsyncMock()
    client.get_epg_sources.return_value = sources
    client.get_epg_data.return_value = rows
    client.update_channel.return_value = {}
    return client


def _archived(**extra) -> dict:
    return {"id": 101, "name": "News One", "tvg_id": None, "epg_data_id": 88, **extra}


def _stamped(name="XC Guide", source_type="xmltv") -> dict:
    return _archived(
        **{
            ARCHIVE_EPG_TVG_ID_KEY: "news.one",
            ARCHIVE_EPG_SOURCE_NAME_KEY: name,
            ARCHIVE_EPG_SOURCE_TYPE_KEY: source_type,
        }
    )


async def _relink(client, archive_channels) -> RestoreReport:
    report = RestoreReport(is_dry_run=False)
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)
    await reattach_epg_links(
        client=client,
        report=report,
        remap=remap,
        archive_channels=archive_channels,
        created_source_ids={101},
        matched_existing_channels=None,
    )
    return report


# ---------------------------------------------------------------------------
# Channels whose link names its source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recorded_rows_sharing_a_tvg_id_relink_within_the_named_source():
    recorded = json.loads(FIXTURE.read_text())
    rows = recorded["epgdata_response"]["results"]
    sources = recorded["source_response"]
    client = _dest_client(sources=sources, rows=rows)

    report = await _relink(
        client,
        [
            _archived(
                **{
                    ARCHIVE_EPG_TVG_ID_KEY: "10101",
                    ARCHIVE_EPG_SOURCE_NAME_KEY: "Recorded XMLTV",
                    ARCHIVE_EPG_SOURCE_TYPE_KEY: "xmltv",
                }
            )
        ],
    )

    client.update_channel.assert_awaited_once_with(
        201, {"epg_data_id": 102, "tvg_id": None}
    )
    assert report.epg_links_unrestored == 0


@pytest.mark.asyncio
async def test_source_absent_on_destination_is_reported_and_never_falls_back():
    client = _dest_client(
        sources=[SHARED_SOURCE],
        rows=[{"id": 9002, "tvg_id": "news.one", "epg_source": 32}],
    )

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    assert report.epg_links_unrestored == 1
    miss = report.epg_link_miss_details[0]
    assert miss.name == "News One"
    assert miss.epg_source == "XC Guide"
    assert "not on this instance" in miss.reason


@pytest.mark.asyncio
async def test_same_name_with_a_different_source_type_is_not_the_same_source():
    client = _dest_client(
        sources=[{"id": 31, "name": "XC Guide", "source_type": "schedules_direct"}],
        rows=[{"id": 9001, "tvg_id": "news.one", "epg_source": 31}],
    )

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    assert report.epg_links_unrestored == 1


@pytest.mark.asyncio
async def test_unreadable_destination_source_list_does_not_fall_back_to_tvg_id():
    client = _dest_client(
        sources=[],
        rows=[{"id": 9002, "tvg_id": "news.one", "epg_source": 32}],
    )
    client.get_epg_sources.side_effect = RuntimeError("upstream down")

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    assert report.epg_links_unrestored == 1
    assert report.epg_link_miss_details[0].epg_source == "XC Guide"


@pytest.mark.asyncio
async def test_source_with_no_guide_data_yet_is_reported_as_not_linked_yet():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[{"id": 9002, "tvg_id": "news.one", "epg_source": 32}],
    )

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    miss = report.epg_link_miss_details[0]
    assert miss.epg_source == "XC Guide"
    assert "no guide data" in miss.reason


@pytest.mark.asyncio
async def test_tvg_id_missing_from_a_loaded_source_names_the_source():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[
            {"id": 9001, "tvg_id": "other.one", "epg_source": 31},
            {"id": 9002, "tvg_id": "news.one", "epg_source": 32},
        ],
    )

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    miss = report.epg_link_miss_details[0]
    assert miss.epg_source == "XC Guide"
    assert "has no entry" in miss.reason


@pytest.mark.asyncio
async def test_tvg_id_duplicated_within_the_named_source_is_ambiguous():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[
            {"id": 9001, "tvg_id": "news.one", "epg_source": 31},
            {"id": 9003, "tvg_id": "NEWS.ONE", "epg_source": 31},
            {"id": 9002, "tvg_id": "news.one", "epg_source": 32},
        ],
    )

    report = await _relink(client, [_stamped()])

    client.update_channel.assert_not_awaited()
    assert "more than one" in report.epg_link_miss_details[0].reason


# ---------------------------------------------------------------------------
# Legacy links: the backup does not say which source the channel used
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_link_with_one_candidate_still_relinks():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[{"id": 9002, "tvg_id": "news.one", "epg_source": 32}],
    )

    report = await _relink(client, [_archived(**{ARCHIVE_EPG_TVG_ID_KEY: "news.one"})])

    client.update_channel.assert_awaited_once_with(
        201, {"epg_data_id": 9002, "tvg_id": None}
    )
    assert report.epg_links_unrestored == 0


@pytest.mark.asyncio
async def test_legacy_link_shared_by_two_sources_is_reported_naming_both():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[
            {"id": 9001, "tvg_id": "news.one", "epg_source": 31},
            {"id": 9002, "tvg_id": "news.one", "epg_source": 32},
        ],
    )

    report = await _relink(client, [_archived(**{ARCHIVE_EPG_TVG_ID_KEY: "news.one"})])

    client.update_channel.assert_not_awaited()
    miss = report.epg_link_miss_details[0]
    assert miss.name == "News One"
    assert "Shared Guide" in miss.reason
    assert "XC Guide" in miss.reason


# ---------------------------------------------------------------------------
# Correcting a channel linked to the wrong source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overwrite_corrects_a_link_to_the_wrong_source_and_names_both():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[
            {"id": 9001, "tvg_id": "news.one", "epg_source": 31},
            {"id": 9002, "tvg_id": "news.one", "epg_source": 32},
        ],
    )
    current = {"id": 201, "name": "News One", "epg_data_id": 9002, "tvg_id": None}
    client.get_channel.return_value = dict(current)
    report = RestoreReport(is_dry_run=False)
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)

    await reattach_epg_links(
        client=client,
        report=report,
        remap=remap,
        archive_channels=[_stamped()],
        created_source_ids=set(),
        matched_existing_channels={101: current},
        mode=ChannelReattachMode.OVERWRITE,
    )

    client.update_channel.assert_awaited_once_with(
        201, {"epg_data_id": 9001, "tvg_id": None}
    )
    assert report.epg_links_corrected == 1
    detail = report.epg_link_correction_details[0]
    assert (detail.name, detail.from_epg_source, detail.to_epg_source) == (
        "News One",
        "Shared Guide",
        "XC Guide",
    )


@pytest.mark.asyncio
async def test_preserve_leaves_a_wrong_source_link_alone_on_a_pre_existing_channel():
    client = _dest_client(
        sources=[XC_SOURCE, SHARED_SOURCE],
        rows=[
            {"id": 9001, "tvg_id": "news.one", "epg_source": 31},
            {"id": 9002, "tvg_id": "news.one", "epg_source": 32},
        ],
    )
    report = RestoreReport(is_dry_run=False)
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)

    await reattach_epg_links(
        client=client,
        report=report,
        remap=remap,
        archive_channels=[_stamped()],
        created_source_ids=set(),
        matched_existing_channels=None,
        mode=ChannelReattachMode.PRESERVE,
    )

    client.update_channel.assert_not_awaited()
    assert report.epg_links_corrected == 0


# ---------------------------------------------------------------------------
# The producer: which source a linked guide row belongs to
# ---------------------------------------------------------------------------


def _source_client(*, rows, sources) -> AsyncMock:
    client = AsyncMock()
    client.get_epg_data.return_value = rows
    client.get_epg_sources.return_value = sources
    return client


@pytest.mark.asyncio
async def test_producer_stamps_the_linked_rows_source_name_and_type():
    from routers.backup import _resolve_epg_link_natural_keys

    client = _source_client(
        rows=[
            {"id": 7, "tvg_id": "news.one", "epg_source": 32},
            {"id": 8, "tvg_id": "news.one", "epg_source": 31},
        ],
        sources=[XC_SOURCE, SHARED_SOURCE],
    )
    channels = [{"id": 101, "name": "News One", "epg_data_id": 8}]

    await _resolve_epg_link_natural_keys(client, channels)

    assert channels[0][ARCHIVE_EPG_TVG_ID_KEY] == "news.one"
    assert channels[0][ARCHIVE_EPG_SOURCE_NAME_KEY] == "XC Guide"
    assert channels[0][ARCHIVE_EPG_SOURCE_TYPE_KEY] == "xmltv"


@pytest.mark.asyncio
async def test_backup_producer_keeps_the_guide_id_when_the_source_list_fails():
    from routers.backup import _resolve_epg_link_natural_keys

    client = _source_client(
        rows=[{"id": 8, "tvg_id": "news.one", "epg_source": 31}], sources=[]
    )
    client.get_epg_sources.side_effect = RuntimeError("upstream down")
    channels = [{"id": 101, "name": "News One", "epg_data_id": 8}]

    await _resolve_epg_link_natural_keys(client, channels)

    assert channels[0][ARCHIVE_EPG_TVG_ID_KEY] == "news.one"
    assert ARCHIVE_EPG_SOURCE_NAME_KEY not in channels[0]


@pytest.mark.asyncio
async def test_sync_producer_refuses_a_guide_id_whose_source_it_cannot_name():
    from routers.backup import _resolve_epg_link_natural_keys

    client = _source_client(
        rows=[{"id": 8, "tvg_id": "news.one", "epg_source": 31}], sources=[]
    )
    client.get_epg_sources.side_effect = RuntimeError("upstream down")
    channels = [{"id": 101, "name": "News One", "epg_data_id": 8}]

    await _resolve_epg_link_natural_keys(
        client, channels, allow_truncated=False, require_epg_source=True
    )

    assert ARCHIVE_EPG_TVG_ID_KEY not in channels[0]


# ---------------------------------------------------------------------------
# Restore: producer -> artifact -> decoder -> importer -> relink
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_relinks_within_the_source_named_in_the_backup(tmp_path):
    from dbas.importers.channels import import_channels
    from dbas.restore_contracts import RollbackLedger
    from tests.dbas.test_restore_roundtrip import (
        _build_artifact_with_source_logos,
        _decoded_channel_entities,
        _epg_restore_client,
    )

    art = await _build_artifact_with_source_logos(
        tmp_path,
        [],
        {},
        source_channels=[
            {"id": 101, "name": "News One", "channel_number": 201,
             "tvg_id": None, "epg_data_id": 8},
        ],
        source_epg_data=[
            {"id": 7, "tvg_id": "news.one", "epg_source": 32},
            {"id": 8, "tvg_id": "news.one", "epg_source": 31},
        ],
        source_epg_sources=[XC_SOURCE, SHARED_SOURCE],
    )
    archive_channels = _decoded_channel_entities(art)
    assert archive_channels[0][ARCHIVE_EPG_SOURCE_NAME_KEY] == "XC Guide"

    # The destination minted its own source and row ids, and the shared guide's
    # row comes first.
    client = _epg_restore_client(
        [
            {"id": 9002, "tvg_id": "news.one", "epg_source": 62},
            {"id": 9001, "tvg_id": "news.one", "epg_source": 61},
        ]
    )
    client.get_epg_sources = AsyncMock(
        return_value=[
            {"id": 61, "name": "XC Guide", "source_type": "xmltv"},
            {"id": 62, "name": "Shared Guide", "source_type": "xmltv"},
        ]
    )
    report = RestoreReport(is_dry_run=False)
    remap = IdRemapTable()
    await import_channels(
        archive_channels=archive_channels,
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="r"),
        remap=remap,
    )
    created_payload = client.create_channel.await_args.args[0]
    assert ARCHIVE_EPG_SOURCE_NAME_KEY not in created_payload
    assert ARCHIVE_EPG_SOURCE_TYPE_KEY not in created_payload

    await reattach_epg_links(
        client=client,
        report=report,
        remap=remap,
        archive_channels=archive_channels,
        created_source_ids={101},
        matched_existing_channels=None,
    )

    patches = [c.args for c in client.update_channel.await_args_list]
    assert (505, {"epg_data_id": 9001, "tvg_id": None}) in patches
    assert report.epg_links_unrestored == 0


def test_run_summary_counts_corrected_links():
    from tasks.dbas_restore import DbasRestoreTask

    report = RestoreReport(is_dry_run=False)
    report.record_epg_link_corrected(
        name="News One", from_epg_source="Shared Guide", to_epg_source="XC Guide"
    )

    suffix = DbasRestoreTask._credential_reentry_suffix(report)

    assert "1 channel(s) moved to the EPG source they use on the source" in suffix
