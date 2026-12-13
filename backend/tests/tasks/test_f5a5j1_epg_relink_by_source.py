"""Sync relinks a channel's guide within the EPG source it uses on A.

Two EPG sources on the replica can carry the same ``tvg_id`` (one provider's
guide and an aggregator's guide both list ``news.one``). A guide ID alone does
not say which source a channel was linked to, so a relink keyed only on it
either attached the channel to whichever source happened to hold the ID first,
or gave up and left an earlier wrong link in place.

Measured on a two-instance throwaway stack: on the first cycle the provider
guide on B was still empty, so three channels were linked to the other source
and the run reported success with nothing missing. Once both sources held the
IDs, the next cycle reported "3 channel(s) restored without an EPG link" and
left the wrong links where they were.

These tests drive the real sync engine through the stateful two-instance
harness. Both instances hold the same two sources (matched by type and name,
the identity the EPG source importer already uses); the guide rows carry each
instance's own row and source ids.
"""
from __future__ import annotations

import pytest

from tests.fixtures.sync_harness import StatefulDispatcharrFake, SyncHarness

XC = {"name": "XC Guide", "source_type": "xmltv", "url": "http://xc.test/guide.xml"}
SHARED = {
    "name": "Shared Guide",
    "source_type": "xmltv",
    "url": "http://shared.test/guide.xml",
}
TVG_ID = "news.one"


def _source_linked_to_xc() -> tuple[StatefulDispatcharrFake, dict]:
    """A: both sources carry ``news.one``; the channel is linked to XC's row."""
    source = StatefulDispatcharrFake.seeded_source()
    xc = source.epg_sources.create(dict(XC))
    shared = source.epg_sources.create(dict(SHARED))
    # The shared guide's row is minted FIRST, so any first-match choice lands on
    # the wrong source.
    source.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    xc_row = source.epg_data.create(
        {"name": "News One (XC)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )
    channel = next(iter(source.channels.rows.values()))
    channel["epg_data_id"] = xc_row["id"]
    channel["tvg_id"] = None
    return source, channel


def _dest_with_both_sources() -> tuple[StatefulDispatcharrFake, dict, dict]:
    dest = StatefulDispatcharrFake.empty_dest()
    xc = dest.epg_sources.create(dict(XC))
    shared = dest.epg_sources.create(dict(SHARED))
    return dest, xc, shared


def _dest_channel(dest: StatefulDispatcharrFake, name: str) -> dict:
    return next(row for row in dest.channels.rows.values() if row["name"] == name)


@pytest.mark.asyncio
async def test_relink_uses_the_source_the_channel_is_linked_to_on_a(tmp_path):
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    xc_row = dest.epg_data.create(
        {"name": "News One (XC)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _dest_channel(dest, channel["name"])["epg_data_id"] == xc_row["id"]
    assert report.epg_links_unrestored == 0
    assert report.epg_links_corrected == 0


@pytest.mark.asyncio
async def test_empty_source_on_b_is_reported_and_never_falls_back(tmp_path):
    """XC's guide has not downloaded on B yet; the shared guide holds the ID."""
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _dest_channel(dest, channel["name"]).get("epg_data_id") is None
    assert report.epg_links_unrestored == 1
    miss = report.epg_link_miss_details[0]
    assert miss.name == channel["name"]
    assert miss.epg_source == "XC Guide"
    assert "no guide data" in miss.reason


@pytest.mark.asyncio
async def test_channel_links_on_a_later_cycle_once_the_source_loads(tmp_path):
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    xc_row = dest.epg_data.create(
        {"name": "News One (XC)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )
    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _dest_channel(dest, channel["name"])["epg_data_id"] == xc_row["id"]
    assert report.epg_links_unrestored == 0


@pytest.mark.asyncio
async def test_channel_linked_to_the_wrong_source_is_corrected_and_reported(tmp_path):
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    wrong = dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    right = dest.epg_data.create(
        {"name": "News One (XC)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )
    existing = dest.channels.create(
        {
            "name": channel["name"],
            "channel_number": channel["channel_number"],
            "streams": [],
            "epg_data_id": wrong["id"],
            "tvg_id": None,
        }
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert dest.channels.rows[existing["id"]]["epg_data_id"] == right["id"]
    assert report.epg_links_unrestored == 0
    assert report.epg_links_corrected == 1
    correction = report.epg_link_correction_details[0]
    assert correction.name == channel["name"]
    assert correction.from_epg_source == "Shared Guide"
    assert correction.to_epg_source == "XC Guide"


@pytest.mark.asyncio
async def test_correct_link_is_not_counted_as_a_correction_on_the_next_cycle(tmp_path):
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    wrong = dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    dest.epg_data.create(
        {"name": "News One (XC)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )
    dest.channels.create(
        {
            "name": channel["name"],
            "channel_number": channel["channel_number"],
            "streams": [],
            "epg_data_id": wrong["id"],
            "tvg_id": None,
        }
    )
    await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert report.epg_links_corrected == 0
    assert report.epg_links_unrestored == 0


@pytest.mark.asyncio
async def test_tvg_id_duplicated_within_the_source_is_reported_as_ambiguous(tmp_path):
    source, channel = _source_linked_to_xc()
    dest, xc, shared = _dest_with_both_sources()
    dest.epg_data.create(
        {"name": "News One (shared)", "tvg_id": TVG_ID, "epg_source": shared["id"]}
    )
    dest.epg_data.create(
        {"name": "News One (XC east)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )
    dest.epg_data.create(
        {"name": "News One (XC west)", "tvg_id": TVG_ID, "epg_source": xc["id"]}
    )

    report = await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert _dest_channel(dest, channel["name"]).get("epg_data_id") is None
    assert report.epg_links_unrestored == 1
    miss = report.epg_link_miss_details[0]
    assert miss.epg_source == "XC Guide"
    assert "more than one" in miss.reason
