"""A custom stream is never restored as a different provider stream.

Bead ``enhancedchannelmanager-mkhk1``. Reproduced on a throwaway Dispatcharr
0.35.1 pair with synthetic data: a channel whose only stream was the CUSTOM
stream ``Synthetic Local Weather`` came back from a DBAS restore onto an empty
instance holding the PROVIDER stream ``Synthetic News``. The restore reported
``outcome: success`` with no note. The post-refresh rebind ran the matcher's
Tier-4 fuzzy rung, and ``token_set_ratio`` scores the two names well above the
0.60 floor because they share the word ``synthetic``.

A custom stream is a URL the operator typed in. Its name says nothing about
which provider feed carries the same content, so a name match from a custom
stream onto a provider stream (or the reverse) attaches a different feed. A
backup does not carry stream URLs, so such a stream cannot be recreated either.
The fix, pinned here:

* the matcher's NAME tiers (2-4) only pair streams of the same kind, custom with
  custom and provider with provider. Tier 1 (exact URL) is unchanged: an equal
  address is the same feed whoever owns the row;
* an archived custom stream is recognised by ``is_custom`` or, for an archive
  written before the backup carried that flag, by its ``m3u_account`` being the
  source's locked ``custom`` account;
* a custom stream that matches nothing and has no address that can serve is not
  synthesized as a placeholder (a later refresh would otherwise rebind it by
  name). The channel is restored without it and the report names the channel
  and the stream.

Conventions: ``docs/pytest_conventions.md``. The matcher is pure and runs real;
the Dispatcharr client is an ``AsyncMock``.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

import dbas.importers.channels as channels_mod
from dbas.custom_stream_fallback import CustomStreamFallbackResult
from dbas.importers.channels import import_channels
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
)
from dbas.stream_matcher import MatchTier, archived_stream_is_custom, match_stream
from m3u_locked_account import locked_m3u_account_ids

# The live reproduction's shapes (synthetic names, invalid hosts).
_PROVIDER_NEWS = {
    "id": 5, "name": "Synthetic News", "url": "http://provider.invalid/live/1001.ts",
    "m3u_account": 2, "is_custom": False,
}
_PROVIDER_SPORTS = {
    "id": 6, "name": "Synthetic Sports HD", "url": "http://provider.invalid/live/1002.ts",
    "m3u_account": 2, "is_custom": False,
}
# What the DBAS backup archives for the custom stream: no url (never carried).
_ARCHIVED_CUSTOM = {"id": 5, "name": "Synthetic Local Weather", "m3u_account": 1, "is_custom": True}


# ---------------------------------------------------------------------------
# 1. The matcher
# ---------------------------------------------------------------------------


def test_custom_stream_does_not_fuzzy_match_a_provider_stream():
    """The live defect: Tier 4 paired the custom stream with 'Synthetic News'."""
    tier, match_id = match_stream(
        _ARCHIVED_CUSTOM, [_PROVIDER_NEWS, _PROVIDER_SPORTS], allow_fuzzy=True
    )
    assert (tier, match_id) == (MatchTier.MISS, None)


def test_custom_stream_does_not_take_a_provider_stream_of_the_same_name():
    """An exact name is still a different feed when one side is custom."""
    same_name = dict(_PROVIDER_NEWS, name="Synthetic Local Weather")
    tier, match_id = match_stream(_ARCHIVED_CUSTOM, [same_name], allow_fuzzy=True)
    assert (tier, match_id) == (MatchTier.MISS, None)


def test_provider_stream_does_not_take_a_custom_stream_of_the_same_name():
    """The rule is symmetric: a provider stream never lands on a custom one."""
    archived_provider = {"id": 1, "name": "Synthetic News", "m3u_account": 2}
    custom_candidate = {
        "id": 40, "name": "Synthetic News", "url": "http://custom.invalid/news.ts",
        "m3u_account": 1, "is_custom": True,
    }
    tier, match_id = match_stream(archived_provider, [custom_candidate], allow_fuzzy=True)
    assert (tier, match_id) == (MatchTier.MISS, None)


def test_custom_stream_still_matches_a_custom_stream_by_name():
    """Restoring onto an install that already has the custom stream reuses it."""
    existing_custom = {
        "id": 41, "name": "Synthetic Local Weather", "url": "http://custom.invalid/w.ts",
        "m3u_account": 1, "is_custom": True,
    }
    tier, match_id = match_stream(
        _ARCHIVED_CUSTOM, [_PROVIDER_NEWS, existing_custom], allow_fuzzy=True
    )
    assert match_id == 41
    assert tier in (MatchTier.EXACT_NAME_SAME_PROVIDER, MatchTier.EXACT_NORMALIZED_NAME)


def test_provider_fuzzy_match_onto_a_provider_stream_is_unchanged():
    """Name drift between provider streams still resolves on Tier 4."""
    archived = {"id": 2, "name": "Synthetic Sports FHD", "m3u_account": 2}
    tier, match_id = match_stream(archived, [_PROVIDER_SPORTS], allow_fuzzy=True)
    assert (tier, match_id) == (MatchTier.FUZZY_NORMALIZED_NAME, 6)


def test_exact_url_still_matches_across_kinds():
    """Tier 1 is the stream's identity: an equal address is the same feed."""
    archived = dict(_ARCHIVED_CUSTOM, url=_PROVIDER_NEWS["url"])
    tier, match_id = match_stream(archived, [_PROVIDER_NEWS], allow_fuzzy=True)
    assert (tier, match_id) == (MatchTier.EXACT_URL, 5)


def test_stream_is_custom_argument_overrides_the_record():
    """An archive written before the flag existed is classified by the caller."""
    legacy = {"id": 5, "name": "Synthetic Local Weather", "m3u_account": 1}
    tier, match_id = match_stream(
        legacy, [_PROVIDER_NEWS], allow_fuzzy=True, stream_is_custom=True
    )
    assert (tier, match_id) == (MatchTier.MISS, None)


@pytest.mark.parametrize(
    ("stream", "custom_account_ids", "expected"),
    [
        ({"is_custom": True, "m3u_account": 7}, frozenset(), True),
        ({"m3u_account": 1}, frozenset({1}), True),
        ({"m3u_account": 2}, frozenset({1}), False),
        ({"is_custom": False, "m3u_account": 1}, frozenset({1}), True),
        ({"name": "no account"}, frozenset({1}), False),
        ({"m3u_account": True}, frozenset({1}), False),
    ],
)
def test_archived_stream_is_custom(stream, custom_account_ids, expected):
    assert archived_stream_is_custom(stream, custom_account_ids) is expected


def test_locked_m3u_account_ids_reads_only_the_locked_rows():
    accounts = [
        {"id": 1, "name": "custom", "locked": True},
        {"id": 2, "name": "Synthetic Provider", "locked": False},
        {"id": 3, "name": "custom"},
        {"id": "4", "locked": True},
        "not a dict",
    ]
    assert locked_m3u_account_ids(accounts) == frozenset({1})


# ---------------------------------------------------------------------------
# 2. The channels importer
# ---------------------------------------------------------------------------


def _client(dest_streams):
    client = AsyncMock()
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})
    client.get_channel_profiles = AsyncMock(return_value=[])
    client.get_streams = AsyncMock(
        return_value={"results": list(dest_streams), "count": len(dest_streams)}
    )
    counter = {"n": 500}

    async def _create(payload):
        counter["n"] += 1
        return {"id": counter["n"], **payload}

    client.create_channel = AsyncMock(side_effect=_create)
    client.update_channel = AsyncMock(return_value={"success": True})
    return client


async def _import(archive_channels, client, **kwargs):
    report = RestoreReport(is_dry_run=False)
    remap = IdRemapTable()
    synth = AsyncMock(return_value=CustomStreamFallbackResult())
    with patch.object(channels_mod, "synthesize_custom_streams", synth):
        await import_channels(
            archive_channels=archive_channels,
            client=client,
            selected=True,
            report=report,
            ledger=RollbackLedger(restore_id="t"),
            remap=remap,
            **kwargs,
        )
    return report, remap, synth


@pytest.mark.asyncio
async def test_importer_does_not_attach_a_provider_stream_for_a_custom_one():
    """The live shape: the channel must NOT be given 'Synthetic News'."""
    client = _client([_PROVIDER_NEWS, _PROVIDER_SPORTS])
    channel = {"id": 1, "name": "Local Weather", "channel_number": 101,
               "streams": [dict(_ARCHIVED_CUSTOM)]}

    report, remap, synth = await _import([channel], client)

    assert remap.resolve(EntityType.CHANNEL, 1) == 501
    for call in client.update_channel.await_args_list:
        assert 5 not in call.args[1].get("streams", []), call
    # No URL-less placeholder: a later refresh would rebind it by name.
    synth.assert_not_awaited()
    assert any("Channel 'Local Weather' was restored without its custom stream "
               "'Synthetic Local Weather'" in note for note in report.notes), report.notes


@pytest.mark.asyncio
async def test_importer_recognises_a_legacy_archive_by_the_locked_account():
    """An archive without ``is_custom`` is classified by its custom account id."""
    client = _client([_PROVIDER_NEWS])
    legacy = {"id": 5, "name": "Synthetic Local Weather", "m3u_account": 1}
    channel = {"id": 1, "name": "Local Weather", "channel_number": 101, "streams": [legacy]}

    report, _remap, synth = await _import(
        [channel], client, custom_stream_account_ids=frozenset({1})
    )

    client.update_channel.assert_not_awaited()
    synth.assert_not_awaited()
    assert any("Synthetic Local Weather" in note for note in report.notes)


@pytest.mark.asyncio
async def test_importer_keeps_the_other_streams_of_the_channel():
    """Only the custom slot is dropped; the provider stream still attaches."""
    client = _client([_PROVIDER_NEWS])
    channel = {
        "id": 1, "name": "News Plus", "channel_number": 102,
        "streams": [dict(_ARCHIVED_CUSTOM),
                    {"id": 1, "name": "Synthetic News", "m3u_account": 2}],
    }

    report, _remap, synth = await _import([channel], client)

    client.update_channel.assert_awaited_once_with(501, {"streams": [5]})
    synth.assert_not_awaited()
    assert any("News Plus" in note and "restored without its custom stream "
               "'Synthetic Local Weather'" in note for note in report.notes)
    # And not as a low-confidence fuzzy pick, which is what the base did.
    assert not any("closest" in note for note in report.notes)


@pytest.mark.asyncio
async def test_importer_still_recreates_a_custom_stream_whose_address_is_carried():
    """Cross-instance sync carries the URL, so the custom stream is recreated."""
    client = _client([_PROVIDER_NEWS])
    carried = dict(_ARCHIVED_CUSTOM, url="http://custom.invalid/weather.ts")
    channel = {"id": 1, "name": "Local Weather", "channel_number": 101, "streams": [carried]}

    _report, _remap, synth = await _import([channel], client)

    synth.assert_awaited_once()
    assert synth.await_args.kwargs["orphans"] == [carried]


# ---------------------------------------------------------------------------
# 3. The post-refresh rebind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rebind_does_not_move_a_recreated_custom_stream_onto_a_provider_stream():
    """A URL-bearing custom recreation stays put; it is not fuzzy-rebound."""
    from dbas.placeholder_rebind import rebind_placeholder_streams

    client = AsyncMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.get_streams = AsyncMock(return_value={"results": [
        _PROVIDER_NEWS,
        {"id": 700, "name": "Synthetic Local Weather",
         "url": "http://custom.invalid/weather.ts", "m3u_account": 9, "is_custom": False},
    ]})
    client.get_channels = AsyncMock(return_value={"results": [
        {"id": 201, "name": "Local Weather", "streams": [700]},
    ]})
    client.update_channel = AsyncMock(return_value={"success": True})
    client.delete_stream = AsyncMock(return_value=None)

    report = RestoreReport(is_dry_run=False)
    ledger = RollbackLedger(restore_id="t")
    ledger.record_created(EntityType.STREAM, 700, "Synthetic Local Weather")
    remap = IdRemapTable()
    remap.add(EntityType.STREAM, 5, 700)
    remap.add(EntityType.CHANNEL, 1, 201)

    await rebind_placeholder_streams(
        allow_fuzzy=True,
        client=client,
        report=report,
        ledger=ledger,
        remap=remap,
        archive_channels=[{"id": 1, "name": "Local Weather", "streams": [
            {"id": 5, "name": "Synthetic Local Weather", "m3u_account": 1},
        ]}],
        custom_stream_account_ids=frozenset({1}),
    )

    client.update_channel.assert_not_awaited()
    assert report.streams_rebound == 0


# ---------------------------------------------------------------------------
# 4. The backup producer
# ---------------------------------------------------------------------------


def test_backup_records_whether_an_embedded_stream_is_custom():
    from routers.backup import _safe_embedded_stream

    out = _safe_embedded_stream({
        "id": 5, "name": "Synthetic Local Weather", "m3u_account": 1,
        "is_custom": True, "url": "http://custom.invalid/weather.ts",
    })
    assert out["is_custom"] is True
    assert "url" not in out


def test_backup_from_a_dispatcharr_without_the_field_omits_it():
    from routers.backup import _safe_embedded_stream

    assert "is_custom" not in _safe_embedded_stream({"id": 1, "name": "x", "m3u_account": 2})


# ---------------------------------------------------------------------------
# 5. Against the recorded Dispatcharr 0.35.1 shapes
# ---------------------------------------------------------------------------


def _recorded(label):
    import json
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
    shapes = json.loads(fixture.read_text())["shapes"]
    return shapes["restore_stream_kind_and_profile_selection"]["exchanges"][label]["body"]


def test_recorded_custom_stream_is_only_matched_as_custom():
    """A real custom row is a candidate for a custom archive, never a provider one."""
    custom_row = _recorded("custom_stream_in_stream_list")
    assert custom_row["is_custom"] is True and custom_row["m3u_account"] == 1

    archived_custom = {"id": 99, "name": custom_row["name"], "m3u_account": 1}
    archived_provider = {"id": 98, "name": custom_row["name"], "m3u_account": 2}
    assert match_stream(archived_custom, [custom_row], stream_is_custom=True)[1] == custom_row["id"]
    assert match_stream(archived_provider, [custom_row]) == (MatchTier.MISS, None)


def test_recorded_placeholder_shape_stays_on_the_provider_side():
    """ECM creates placeholders with an m3u_account; Dispatcharr marks them not custom.

    So a placeholder record handed back to the matcher by the refresh-driven
    rebind still matches provider streams, as it did before this fix.
    """
    placeholder = _recorded("stream_create_with_account")
    assert placeholder["is_custom"] is False
    assert placeholder["url"] is None
    provider = dict(_PROVIDER_NEWS, name=placeholder["name"])
    assert match_stream(placeholder, [provider])[1] == provider["id"]


# ---------------------------------------------------------------------------
# 4. A dropped custom stream is counted, not only noted (settled 2026-12-31)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_channel_that_keeps_other_streams_still_counts_the_dropped_custom_one():
    """The channel plays on its provider stream, but the custom one is lost: counted."""
    client = _client([_PROVIDER_NEWS])
    channel = {
        "id": 1, "name": "News Plus", "channel_number": 102,
        "streams": [dict(_ARCHIVED_CUSTOM),
                    {"id": 1, "name": "Synthetic News", "m3u_account": 2}],
    }

    report, _remap, _synth = await _import([channel], client)

    assert report.custom_streams_unrestored == 1
    assert [d.model_dump() for d in report.custom_stream_unrestored_details] == [
        {"channel": "News Plus", "stream": "Synthetic Local Weather"}
    ]


@pytest.mark.asyncio
async def test_a_channel_left_with_no_stream_counts_the_custom_one_too():
    client = _client([_PROVIDER_NEWS, _PROVIDER_SPORTS])
    channel = {"id": 1, "name": "Local Weather", "channel_number": 101,
               "streams": [dict(_ARCHIVED_CUSTOM)]}

    report, _remap, _synth = await _import([channel], client)

    assert report.custom_streams_unrestored == 1
    assert report.custom_stream_unrestored_details[0].channel == "Local Weather"


@pytest.mark.asyncio
async def test_a_custom_stream_that_matches_a_custom_stream_is_not_counted():
    custom_here = {"id": 7, "name": "Synthetic Local Weather", "m3u_account": 1,
                   "is_custom": True, "url": "http://custom.example.invalid/weather"}
    client = _client([custom_here])
    channel = {"id": 1, "name": "Local Weather", "channel_number": 101,
               "streams": [dict(_ARCHIVED_CUSTOM)]}

    report, _remap, _synth = await _import([channel], client)

    assert report.custom_streams_unrestored == 0
    assert report.custom_stream_unrestored_details == []


def test_the_detail_names_the_channel_and_stream_and_nothing_else():
    """No address field: a custom stream URL can carry a login."""
    from dbas.restore_contracts import CustomStreamUnrestoredDetail

    assert set(CustomStreamUnrestoredDetail.model_fields) == {"channel", "stream"}


def test_a_dropped_custom_stream_is_a_delivery_shortfall():
    from dbas.restore_contracts import RestoreOutcome
    from dbas.restore_orchestrator import compute_outcome

    assert "custom_streams_unrestored" in RestoreReport.DELIVERY_SHORTFALL_FIELDS
    report = RestoreReport(is_dry_run=False, custom_streams_unrestored=1)
    outcome = compute_outcome(report=report, failure_occurred=False, rollback=None)
    assert outcome == RestoreOutcome.COMPLETED_WITH_FAILURES


def test_the_one_line_summary_names_the_dropped_custom_streams():
    from tasks.dbas_restore import DbasRestoreTask

    report = RestoreReport(is_dry_run=False, custom_streams_unrestored=2)
    assert "2 custom streams not restored" in DbasRestoreTask._credential_reentry_suffix(report)
    one = RestoreReport(is_dry_run=True, custom_streams_unrestored=1)
    assert "1 custom stream would not be restored" in DbasRestoreTask._credential_reentry_suffix(
        one, is_preview=True
    )
