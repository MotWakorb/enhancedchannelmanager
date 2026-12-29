"""OVERWRITE-mode reattach writes compare first (bead ``enhancedchannelmanager-zyp63``).

Before this bead, :func:`dbas.channel_reattach.reattach_channel_logos` and
:func:`dbas.channel_reattach.reattach_epg_links` PATCHed every pre-existing
channel in OVERWRITE mode without looking at its current value. The sync path
runs OVERWRITE on every cycle, so a converged replica was rewritten every cycle,
while the CHANNEL category still said ``identical``.

The contract pinned here is the jjjnh/dtv8p baseline rule as wbqlf applied it to
the pipeline: the baseline is the destination row the plan read (the channels
importer's ``matched_existing_channels``), and a write goes out only when

* the baseline differs from the archive's value (otherwise nothing to do), and
* a re-read just before the write still shows the baseline (otherwise somebody
  else changed the channel after the plan read it, and their change stands).

A real write counts the channel as a CHANNEL update, once, however many passes
touch it. Channels this restore CREATED are exempt: the run wrote them itself.

Layer: pure pass logic against an ``AsyncMock`` client, plus one stateful
two-instance sync cycle (``tests/fixtures/sync_harness.py``) for the wiring.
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
    SkipDetail,
    SkipReason,
)

OVERWRITE = ChannelReattachMode.OVERWRITE


def _client(*, current: dict | None = None) -> AsyncMock:
    """A client whose re-read answers with ``current`` (the live channel row)."""
    client = AsyncMock()
    client.get_epg_data.return_value = [{"id": 4001, "tvg_id": "fox.news.us"}]
    client.get_channel.return_value = current
    return client


def _report_with_identical_channel(*, is_dry_run: bool = False) -> RestoreReport:
    """The CHANNEL category as the channels importer leaves a matched channel."""
    report = RestoreReport(is_dry_run=is_dry_run)
    cat = report.category(EntityType.CHANNEL)
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(
        SkipDetail(
            reason=SkipReason.ALREADY_EXISTS_IDENTICAL,
            label="FOX News",
            source_export_id=101,
        )
    )
    return report


def _remap() -> IdRemapTable:
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)
    remap.add(EntityType.LOGO, 55, 955)
    return remap


_LOGO_CHANNEL = {"id": 101, "name": "FOX News", "channel_number": 101, "logo_id": 55}
_EPG_CHANNEL = {
    "id": 101,
    "name": "FOX News",
    "channel_number": 101,
    "epg_data_id": 2078,
    "tvg_id": "fox.news.us",
    ARCHIVE_EPG_TVG_ID_KEY: "fox.news.us",
}


def _row(**fields) -> dict:
    """A destination channel row as Dispatcharr lists it."""
    return {"id": 201, "name": "FOX News", "channel_number": 101, **fields}


def _assert_channel_identical(report: RestoreReport) -> None:
    cat = report.category(EntityType.CHANNEL)
    assert cat.updated == 0
    assert cat.skipped == 1
    assert [d.source_export_id for d in cat.skip_details] == [101]


def _assert_channel_updated_once(report: RestoreReport) -> None:
    cat = report.category(EntityType.CHANNEL)
    assert cat.updated == 1
    assert cat.skipped == 0
    assert cat.skip_details == []


# ---------------------------------------------------------------------------
# The plan read is REQUIRED (coordinator decision on the zyp63 default)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reattach", [reattach_channel_logos, reattach_epg_links])
async def test_a_call_without_the_plan_read_fails(reattach):
    """A forgotten argument must not silently turn the baseline check off.

    Same discipline as ``created_source_ids``: no default, and ``None`` must be
    passed explicitly to mean "no plan read".
    """
    with pytest.raises(TypeError, match="matched_existing_channels"):
        await reattach(
            client=_client(), report=RestoreReport(is_dry_run=False),
            remap=_remap(), archive_channels=[_LOGO_CHANNEL],
            created_source_ids=set(), mode=OVERWRITE,
        )


@pytest.mark.asyncio
async def test_an_explicit_none_writes_without_a_baseline():
    client = _client()
    report = RestoreReport(is_dry_run=False)

    await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels=None,
    )

    client.get_channel.assert_not_awaited()
    client.update_channel.assert_awaited_once_with(201, {"logo_id": 955})


# ---------------------------------------------------------------------------
# Logos
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logo_already_on_the_archived_value_is_not_rewritten():
    client = _client()
    report = _report_with_identical_channel()

    reattached = await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=955)},
    )

    assert reattached == 0
    client.update_channel.assert_not_awaited()
    client.get_channel.assert_not_awaited()
    pop = report.logo_reattach
    assert pop.existing_channels == 0
    assert pop.unchanged_channels == 1
    assert report.logo_misses == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_drifted_logo_is_rewritten_and_counted_as_a_channel_update():
    client = _client(current=_row(logo_id=7))
    report = _report_with_identical_channel()

    reattached = await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    assert reattached == 1
    client.get_channel.assert_awaited_once_with(201)
    client.update_channel.assert_awaited_once_with(201, {"logo_id": 955})
    assert report.logo_reattach.existing_channels == 1
    assert report.logo_reattach.existing_channels_named == ["FOX News"]
    _assert_channel_updated_once(report)


@pytest.mark.asyncio
async def test_logo_changed_between_plan_and_apply_is_left_and_flagged():
    """The plan read logo 7; by the write somebody set logo 8. Theirs stands."""
    client = _client(current=_row(logo_id=8))
    report = _report_with_identical_channel()

    reattached = await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    assert reattached == 0
    client.update_channel.assert_not_awaited()
    pop = report.logo_reattach
    assert pop.existing_channels == 0
    assert pop.changed_since_read_channels == 1
    assert pop.changed_since_read_channels_named == ["FOX News"]
    # Not a miss: the channel has a logo, it is just a newer one than the plan saw.
    assert report.logo_misses == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_logo_somebody_already_set_to_the_archived_value_is_not_rewritten():
    client = _client(current=_row(logo_id=955))
    report = _report_with_identical_channel()

    await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    client.update_channel.assert_not_awaited()
    assert report.logo_reattach.unchanged_channels == 1
    assert report.logo_reattach.changed_since_read_channels == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_rejected_logo_rewrite_is_a_miss_and_not_a_channel_update():
    client = _client(current=_row(logo_id=7))
    client.update_channel.side_effect = RuntimeError("400")
    report = _report_with_identical_channel()

    reattached = await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    assert reattached == 0
    assert report.logo_misses == 1
    assert report.logo_reattach.existing_channels == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_unreadable_channel_is_never_written_blind():
    client = _client()
    client.get_channel.side_effect = RuntimeError("503")
    report = _report_with_identical_channel()

    await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    client.update_channel.assert_not_awaited()
    # The archive's logo did not land, and nothing proves the operator's is
    # newer: the same counted miss a rejected write gets.
    assert report.logo_misses == 1
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_matched_channel_with_no_plan_row_is_refused_not_assumed():
    """A baseline map that lacks the channel cannot vouch for its current value."""
    client = _client(current=_row(logo_id=7))
    report = _report_with_identical_channel()

    await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={},
    )

    client.update_channel.assert_not_awaited()
    assert report.logo_misses == 1


@pytest.mark.asyncio
async def test_a_channel_this_restore_created_is_written_without_a_baseline():
    """Same-run creates are exempt, as hjtln.6 exempts same-run number writes."""
    client = _client()
    report = RestoreReport(is_dry_run=False)

    reattached = await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids={101}, mode=OVERWRITE,
        matched_existing_channels={},
    )

    assert reattached == 1
    client.get_channel.assert_not_awaited()
    client.update_channel.assert_awaited_once_with(201, {"logo_id": 955})
    assert report.logo_reattach.created_channels == 1


@pytest.mark.asyncio
async def test_preserve_reads_nothing_and_writes_nothing():
    client = _client(current=_row(logo_id=7))
    report = _report_with_identical_channel()

    await reattach_channel_logos(
        client=client, report=report, remap=_remap(),
        archive_channels=[_LOGO_CHANNEL],
        created_source_ids=set(), mode=ChannelReattachMode.PRESERVE,
        matched_existing_channels={101: _row(logo_id=7)},
    )

    client.get_channel.assert_not_awaited()
    client.update_channel.assert_not_awaited()
    assert report.logo_reattach.preserved_channels == 1
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_logo_dry_run_predicts_identical_and_drifted_from_the_plan_read():
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL, 101, 201)
    remap.add(EntityType.CHANNEL, 102, 202)
    remap.add(EntityType.LOGO, 55, 955)
    client = _client()
    report = RestoreReport(is_dry_run=True)
    cat = report.category(EntityType.CHANNEL)
    for source_id, name in ((101, "FOX News"), (102, "CNN")):
        cat.would_skip += 1
        cat.skip_details.append(
            SkipDetail(
                reason=SkipReason.ALREADY_EXISTS_IDENTICAL,
                label=name, source_export_id=source_id,
            )
        )

    await reattach_channel_logos(
        client=client, report=report, remap=remap,
        archive_channels=[
            _LOGO_CHANNEL,
            {"id": 102, "name": "CNN", "channel_number": 102, "logo_id": 55},
        ],
        created_source_ids=set(), mode=OVERWRITE, is_dry_run=True,
        matched_existing_channels={
            101: _row(logo_id=955),
            102: {"id": 202, "name": "CNN", "channel_number": 102, "logo_id": 3},
        },
    )

    # A preview reads nothing and writes nothing.
    client.get_channel.assert_not_awaited()
    client.update_channel.assert_not_awaited()
    pop = report.logo_reattach
    assert pop.unchanged_channels == 1
    assert pop.existing_channels_named == ["CNN"]
    assert cat.would_update == 1
    assert cat.would_skip == 1
    assert [d.label for d in cat.skip_details] == ["FOX News"]


# ---------------------------------------------------------------------------
# EPG links
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_epg_link_already_on_the_archived_row_is_not_rewritten():
    client = _client()
    report = _report_with_identical_channel()

    relinked = await reattach_epg_links(
        client=client, report=report, remap=_remap(),
        archive_channels=[_EPG_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={
            101: _row(epg_data_id=4001, tvg_id="fox.news.us"),
        },
    )

    assert relinked == 0
    client.update_channel.assert_not_awaited()
    client.get_channel.assert_not_awaited()
    assert report.epg_link_reattach.unchanged_channels == 1
    assert report.epg_link_reattach.existing_channels == 0
    assert report.epg_links_unrestored == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_epg_link_whose_advertised_tvg_id_drifted_is_rewritten():
    """Both halves of the link are compared, because both halves are written."""
    stale = _row(epg_data_id=4001, tvg_id="operator.edit")
    client = _client(current=dict(stale))
    report = _report_with_identical_channel()

    relinked = await reattach_epg_links(
        client=client, report=report, remap=_remap(),
        archive_channels=[_EPG_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: stale},
    )

    assert relinked == 1
    client.update_channel.assert_awaited_once_with(
        201, {"epg_data_id": 4001, "tvg_id": "fox.news.us"}
    )
    assert report.epg_link_reattach.existing_channels == 1
    _assert_channel_updated_once(report)


@pytest.mark.asyncio
async def test_epg_link_changed_between_plan_and_apply_is_left_and_flagged():
    client = _client(current=_row(epg_data_id=5555, tvg_id="fox.news.us"))
    report = _report_with_identical_channel()

    relinked = await reattach_epg_links(
        client=client, report=report, remap=_remap(),
        archive_channels=[_EPG_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={
            101: _row(epg_data_id=None, tvg_id="fox.news.us"),
        },
    )

    assert relinked == 0
    client.update_channel.assert_not_awaited()
    pop = report.epg_link_reattach
    assert pop.changed_since_read_channels == 1
    assert pop.changed_since_read_channels_named == ["FOX News"]
    assert report.epg_links_unrestored == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_rejected_epg_rewrite_is_unrestored_and_not_a_channel_update():
    client = _client(current=_row(epg_data_id=None, tvg_id="fox.news.us"))
    client.update_channel.side_effect = RuntimeError("400")
    report = _report_with_identical_channel()

    await reattach_epg_links(
        client=client, report=report, remap=_remap(),
        archive_channels=[_EPG_CHANNEL],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={
            101: _row(epg_data_id=None, tvg_id="fox.news.us"),
        },
    )

    assert report.epg_links_unrestored == 1
    assert report.epg_link_reattach.existing_channels == 0
    _assert_channel_identical(report)


@pytest.mark.asyncio
async def test_two_passes_rewriting_one_channel_count_one_channel_update():
    plan_row = _row(logo_id=7, epg_data_id=None, tvg_id="fox.news.us")
    client = _client(current=dict(plan_row))
    report = _report_with_identical_channel()
    remap = _remap()
    matched = {101: plan_row}
    archived = {**_EPG_CHANNEL, "logo_id": 55}

    await reattach_epg_links(
        client=client, report=report, remap=remap,
        archive_channels=[archived],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels=matched,
    )
    await reattach_channel_logos(
        client=client, report=report, remap=remap,
        archive_channels=[archived],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels=matched,
    )

    assert client.update_channel.await_count == 2
    _assert_channel_updated_once(report)


# ---------------------------------------------------------------------------
# Review S1: the EPG preview's Channels count matches the apply
# ---------------------------------------------------------------------------


def _channel_counts(report: RestoreReport) -> tuple[int, int]:
    """(update, skip) for CHANNEL, read from the flavour the report carries."""
    cat = report.category(EntityType.CHANNEL)
    if report.is_dry_run:
        return cat.would_update, cat.would_skip
    return cat.updated, cat.skipped


async def _epg_preview_and_apply(*, plan_row: dict, archived: dict = _EPG_CHANNEL):
    results = {}
    for dry in (True, False):
        client = _client(current=dict(plan_row))
        report = _report_with_identical_channel(is_dry_run=dry)
        await reattach_epg_links(
            client=client, report=report, remap=_remap(),
            archive_channels=[archived],
            created_source_ids=set(), mode=OVERWRITE, is_dry_run=dry,
            matched_existing_channels={101: dict(plan_row)},
        )
        results[dry] = _channel_counts(report)
    return results[True], results[False]


@pytest.mark.asyncio
async def test_epg_preview_leaves_a_converged_channel_identical_like_the_apply():
    """A converged replica must not preview as "would update" (the dgnms class)."""
    preview, applied = await _epg_preview_and_apply(
        plan_row=_row(epg_data_id=4001, tvg_id="fox.news.us"),
    )
    assert preview == (0, 1)
    assert preview == applied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plan_row",
    [
        _row(epg_data_id=None, tvg_id="fox.news.us"),
        _row(epg_data_id=4001, tvg_id="operator.edit"),
    ],
    ids=["no_link", "tvg_id_differs"],
)
async def test_epg_preview_counts_a_write_the_plan_read_proves(plan_row):
    preview, applied = await _epg_preview_and_apply(plan_row=plan_row)
    assert preview == (1, 0)
    assert preview == applied


@pytest.mark.asyncio
async def test_logo_preview_matches_the_apply_on_channel_counts():
    for plan_logo, expected in ((955, (0, 1)), (7, (1, 0))):
        counts = {}
        for dry in (True, False):
            report = _report_with_identical_channel(is_dry_run=dry)
            await reattach_channel_logos(
                client=_client(current=_row(logo_id=plan_logo)), report=report,
                remap=_remap(), archive_channels=[_LOGO_CHANNEL],
                created_source_ids=set(), mode=OVERWRITE, is_dry_run=dry,
                matched_existing_channels={101: _row(logo_id=plan_logo)},
            )
            counts[dry] = _channel_counts(report)
        assert counts[True] == counts[False] == expected


# ---------------------------------------------------------------------------
# Review N1 / N6: value comparison edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field, current, wanted, same",
    [
        ("logo_id", 7, 7, True),
        ("logo_id", 7, 8, False),
        # as_int is strict: a numeric string is not an id, so it is compared
        # raw, and a string is not the int it spells.
        ("logo_id", "7", 7, False),
        ("logo_id", True, 1, False),
        ("logo_id", None, None, True),
        ("logo_id", "abc", "xyz", False),
        ("logo_id", "abc", "abc", True),
        ("logo_id", "abc", None, False),
        ("epg_data_id", [1], [2], False),
        ("tvg_id", "", None, True),
        ("tvg_id", None, "", True),
        ("tvg_id", "a", "", False),
    ],
)
def test_value_comparison_edge_cases(field, current, wanted, same):
    from dbas.channel_reattach import _same_value

    assert _same_value(field, current, wanted) is same


@pytest.mark.asyncio
@pytest.mark.parametrize("archived, current", [("", None), (None, "")])
async def test_an_empty_and_a_null_tvg_id_converge(archived, current):
    row = _row(epg_data_id=4001, tvg_id=current)
    client = _client(current=dict(row))
    report = _report_with_identical_channel()

    await reattach_epg_links(
        client=client, report=report, remap=_remap(),
        archive_channels=[{**_EPG_CHANNEL, "tvg_id": archived}],
        created_source_ids=set(), mode=OVERWRITE,
        matched_existing_channels={101: row},
    )

    client.update_channel.assert_not_awaited()
    assert report.epg_link_reattach.unchanged_channels == 1
    _assert_channel_identical(report)


# ---------------------------------------------------------------------------
# Wiring: the sync path runs OVERWRITE every cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_converged_replica_is_not_rewritten_on_the_next_cycle(tmp_path):
    """The bead's own symptom, end to end through the real sync engine."""
    from tests.fixtures.sync_harness import (
        StatefulDispatcharrFake,
        SyncHarness,
        make_sync_target,
    )

    source = StatefulDispatcharrFake.seeded_source()
    logo = source.logos.create(
        {"name": "Hosted Logo", "url": "/data/logos/hosted.png"}
    )
    guide = source.epg_data.create({"name": "Guide", "tvg_id": "guide.synthetic"})
    for row in source.channels.rows.values():
        row["logo_id"] = logo["id"]
        row["epg_data_id"] = guide["id"]
        row["tvg_id"] = "guide.synthetic"
    dest = StatefulDispatcharrFake.empty_dest()
    dest.epg_data.create({"name": "Guide", "tvg_id": "guide.synthetic"})

    harness = SyncHarness(
        source=source, dest=dest, target=make_sync_target(sync_logos=True)
    )
    await harness.run(confirm_apply=True, ledger_dir=tmp_path)
    assert dest.channel_logo_name("CNN") == "Hosted Logo"

    writes: list[tuple[int, dict]] = []
    real_update = dest.update_channel

    async def _spy(channel_id, data):
        writes.append((channel_id, dict(data)))
        return await real_update(channel_id, data)

    dest.update_channel = _spy
    second = await harness.run(confirm_apply=True, ledger_dir=tmp_path)

    assert writes == []
    assert second.logo_reattach.unchanged_channels >= 1
    assert second.epg_link_reattach.unchanged_channels >= 1
    assert second.category(EntityType.CHANNEL).updated == 0
