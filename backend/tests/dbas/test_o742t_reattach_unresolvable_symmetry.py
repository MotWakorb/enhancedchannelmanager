"""PRESERVE and OVERWRITE treat an unresolvable channel the same (bead ``…-o742t``).

A channel the channels importer refused (the ambiguous null-``channel_number``
CONFLICT, or ``DEPENDENCY_UNRESOLVED``) has no CHANNEL remap entry and is not in
``created_source_ids``. OVERWRITE already resolved the remap first and kept such
a channel out of the population split. PRESERVE asked ``_is_preserved`` first,
which only knows "not created", so it counted the channel as preserved and named
it to the operator as one of their own channels that was left alone, for a row
the restore had explicitly declined to identify with any destination channel.

Both reattach passes now resolve the remap before deciding "preserved". An
unresolvable channel is therefore in neither half of the split in either mode,
and an apply reports it exactly as OVERWRITE always did (a counted, named miss),
while a dry run records nothing (the dgnms rule).

Layer: pure pass logic against an ``AsyncMock`` client.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from dbas.archive_keys import ARCHIVE_EPG_TVG_ID_KEY
from dbas.channel_reattach import reattach_channel_logos, reattach_epg_links
from dbas.restore_contracts import (
    ChannelReattachMode,
    EntityType,
    IdRemapTable,
    RestoreReport,
)

MODES = (ChannelReattachMode.PRESERVE, ChannelReattachMode.OVERWRITE)

# 101 was matched (remapped, not created); 102 was refused by the importer
# (no remap entry, not created).
_RESOLVED = {"id": 101, "name": "Matched", "channel_number": 1}
_REFUSED = {"id": 102, "name": "Refused By Importer", "channel_number": None}


def _remap() -> IdRemapTable:
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)
    remap.add(EntityType.LOGO, 55, 955)
    return remap


def _client() -> AsyncMock:
    client = AsyncMock()
    client.get_epg_data.return_value = [{"id": 4001, "tvg_id": "a.us"}]
    return client


def _split(population) -> tuple:
    return (
        population.created_channels,
        population.existing_channels,
        population.preserved_channels,
        population.existing_channels_named,
        population.preserved_channels_named,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True])
@pytest.mark.parametrize("mode", MODES)
async def test_logo_pass_keeps_an_unresolvable_channel_out_of_the_split(
    mode, is_dry_run
):
    report = RestoreReport(is_dry_run=is_dry_run)

    await reattach_channel_logos(
        client=_client(), report=report, remap=_remap(),
        archive_channels=[{**_REFUSED, "logo_id": 55}],
        created_source_ids=set(), mode=mode, is_dry_run=is_dry_run,
            matched_existing_channels=None,
    )

    assert _split(report.logo_reattach) == (0, 0, 0, [], [])
    # The apply counts it as OVERWRITE always did; a preview never records a miss.
    assert report.logo_misses == (0 if is_dry_run else 1)
    if not is_dry_run:
        assert [c.name for c in report.logo_miss_details[0].channels] == [
            "Refused By Importer"
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True])
@pytest.mark.parametrize("mode", MODES)
async def test_epg_pass_keeps_an_unresolvable_channel_out_of_the_split(
    mode, is_dry_run
):
    report = RestoreReport(is_dry_run=is_dry_run)

    await reattach_epg_links(
        client=_client(), report=report, remap=_remap(),
        archive_channels=[
            {**_REFUSED, "epg_data_id": 7, ARCHIVE_EPG_TVG_ID_KEY: "a.us"},
        ],
        created_source_ids=set(), mode=mode, is_dry_run=is_dry_run,
            matched_existing_channels=None,
    )

    assert _split(report.epg_link_reattach) == (0, 0, 0, [], [])
    assert report.epg_links_unrestored == (0 if is_dry_run else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True])
async def test_both_modes_count_a_mixed_population_the_same_way(is_dry_run):
    """Only the RESOLVED channel moves between halves; the refused one never counts."""
    archived = [
        {**_RESOLVED, "logo_id": 55, "epg_data_id": 7, ARCHIVE_EPG_TVG_ID_KEY: "a.us"},
        {**_REFUSED, "logo_id": 55, "epg_data_id": 8, ARCHIVE_EPG_TVG_ID_KEY: "a.us"},
    ]
    totals = {}
    for mode in MODES:
        report = RestoreReport(is_dry_run=is_dry_run)
        remap = _remap()
        client = _client()
        await reattach_epg_links(
            client=client, report=report, remap=remap,
            archive_channels=archived,
            created_source_ids=set(), mode=mode, is_dry_run=is_dry_run,
            matched_existing_channels=None,
        )
        await reattach_channel_logos(
            client=client, report=report, remap=remap,
            archive_channels=archived,
            created_source_ids=set(), mode=mode, is_dry_run=is_dry_run,
            matched_existing_channels=None,
        )
        for pop in (report.epg_link_reattach, report.logo_reattach):
            totals.setdefault(mode, []).append(
                pop.existing_channels + pop.preserved_channels
            )
            assert "Refused By Importer" not in pop.preserved_channels_named
            assert "Refused By Importer" not in pop.existing_channels_named

    # One channel (the matched one) in the split per pass, in both modes.
    assert totals[ChannelReattachMode.PRESERVE] == [1, 1]
    assert totals[ChannelReattachMode.OVERWRITE] == [1, 1]
