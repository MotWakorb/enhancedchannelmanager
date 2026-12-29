"""Event Sync: keep the auto-sync master stream at position 1 (bead g73sm, GH #1156).

Pass 3.5 (``ChannelPipelineEngine._reorder_channel_streams``) sorts the
streams on every master channel an Event Sync rule touched. Without a pin, a
secondary that probes a few kbps better than the Dispatcharr auto-sync
stream moves to position 1, which breaks Dispatcharr's dummy EPG (its regex
reads the first stream's name) and ECM's own ``parse_master_from_stream``
identity (``build_master_name_to_id`` reads the first stream).

``pin_master_stream_first`` keeps the master stream first and sorts only the
secondaries below it. The master stream is identified the way Dispatcharr's
auto-sync identifies its own memberships (``apps/m3u/tasks.py``: channel
``auto_created_by`` == stream ``m3u_account`` AND stream ``channel_group`` ==
the synced M3U group), NOT from ``source_stream``: in Dispatcharr 0.28.2
``ChannelSerializer.get_source_stream`` returns the lowest-order stream, i.e.
whatever is currently first, so it cannot tell a master from a secondary
that an earlier sort already moved to the top.

When the master cannot be identified as exactly one attached stream, the
channel's reorder is skipped (fail safe) rather than sorting everything.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_executor import ActionExecutor
from config import DispatcharrSettings
from channel_pipeline_schema import (
    effective_pin_master_stream_first,
    validate_event_sync_config,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

MASTER_GROUP = 10
OWNER = 1          # the master channel's auto_created_by account
SECONDARY_A = 2    # preferred provider (highest priority)
SECONDARY_B = 3

MASTER_SID = 9001
SEC_HIGH = 7001    # provider 2, priority 10
SEC_MID = 7002     # provider 3, priority 5

PRIORITIES = {str(OWNER): 1, str(SECONDARY_A): 10, str(SECONDARY_B): 5}

# Stream metadata Dispatcharr's /streams/by-ids/ returns (recorded shape:
# integer m3u_account and channel_group).
STREAMS = {
    MASTER_SID: {"id": MASTER_SID, "name": "Snowball Derby @ Dec 4 10:30 AM",
                 "m3u_account": OWNER, "channel_group": MASTER_GROUP},
    SEC_HIGH: {"id": SEC_HIGH, "name": "(FLSP 049) | racing: Snowball Derby",
               "m3u_account": SECONDARY_A, "channel_group": 20},
    SEC_MID: {"id": SEC_MID, "name": "FLO 03: Snowball Derby",
              "m3u_account": SECONDARY_B, "channel_group": 30},
}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _config(**overrides) -> dict:
    config = {
        "master_group_id": MASTER_GROUP,
        "secondary_group_ids": [20, 30],
        "enabled": True,
    }
    config.update(overrides)
    return config


def _rule(config: dict | None, *, sort_field="provider_order",
          sort_order="desc", event_sync=True, rid=1) -> MagicMock:
    rule = MagicMock(id=rid)
    rule.name = "Event Rule" if event_sync else "Standard Rule"
    rule.is_event_sync.return_value = event_sync
    rule.get_event_sync_config.return_value = config if event_sync else None
    rule.stream_sort_field = sort_field
    rule.stream_sort_order = sort_order
    rule.quality_tie_break_order = "desc"
    rule.quality_m3u_tie_break_enabled = True
    return rule


def _channel(streams: list, **overrides) -> dict:
    channel = {
        "id": 100,
        "name": "Snowball Derby",
        "channel_group_id": 50,
        "auto_created": True,
        "auto_created_by": OWNER,
        "streams": list(streams),
    }
    channel.update(overrides)
    return channel


def _settings():
    return DispatcharrSettings(
        m3u_account_priorities=PRIORITIES,
        stream_sort_priority=["m3u_priority"],
        stream_sort_enabled={"m3u_priority": True},
    )


def _engine(channels: list, streams: dict | None = None, *, fetch_error=None):
    streams = STREAMS if streams is None else streams
    client = MagicMock()
    client.update_channel = AsyncMock(return_value={})

    async def by_ids(ids):
        if fetch_error is not None:
            raise fetch_error
        return [copy.deepcopy(streams[i]) for i in ids if i in streams]

    client.get_streams_by_ids = AsyncMock(side_effect=by_ids)
    engine = ChannelPipelineEngine(client)
    engine._existing_channels = channels
    return engine, client


def _reorder(engine, rule, *, dry_run=False, stream_m3u_map=None):
    results = {"execution_log": [], "dry_run_results": []}
    if stream_m3u_map is None:
        stream_m3u_map = {sid: s["m3u_account"] for sid, s in STREAMS.items()}
    _run(engine._reorder_channel_streams(
        [rule], {rule.id: [100]}, results, dry_run=dry_run,
        settings=_settings(), stream_m3u_map=stream_m3u_map,
    ))
    return results


def _descriptions(results) -> list[str]:
    return [
        a["description"]
        for entry in results["execution_log"]
        for a in entry["actions_executed"]
    ]


# =============================================================================
# Config: validation + effective value with defaults
# =============================================================================


class TestConfig:
    def test_absent_key_is_not_default_filled(self):
        """The effective default follows parse_master_from_stream, so the
        key must stay ABSENT through validation — filling it would freeze
        today's derived value and stop it following the parse flag."""
        config = _config()
        assert validate_event_sync_config(config) == []
        assert "pin_master_stream_first" not in config

    @pytest.mark.parametrize("value", [True, False])
    def test_explicit_bool_is_accepted_verbatim(self, value):
        config = _config(pin_master_stream_first=value)
        assert validate_event_sync_config(config) == []
        assert config["pin_master_stream_first"] is value

    @pytest.mark.parametrize("bad", ["true", 1, 0, None, [], {}])
    def test_non_bool_is_rejected_with_teaching_error(self, bad):
        errors = validate_event_sync_config(
            _config(pin_master_stream_first=bad))
        assert any("pin_master_stream_first" in e for e in errors)

    @pytest.mark.parametrize("config, expected", [
        ({}, False),
        ({"parse_master_from_stream": False}, False),
        ({"parse_master_from_stream": True}, True),
        ({"parse_master_from_stream": True, "pin_master_stream_first": False},
         False),
        ({"parse_master_from_stream": False, "pin_master_stream_first": True},
         True),
        ({"pin_master_stream_first": True}, True),
        (None, False),
        ("garbage", False),
    ])
    def test_effective_value_default_derivation(self, config, expected):
        assert effective_pin_master_stream_first(config) is expected


# =============================================================================
# Pass 3.5 behaviour
# =============================================================================


class TestPinnedReorder:
    def test_master_stays_first_when_secondaries_outscore_it(self):
        """Provider Order desc ranks the owner (priority 1) LAST; with the
        pin it stays first and the secondaries sort among themselves."""
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))

        results = _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )
        assert channel["streams"] == [MASTER_SID, SEC_HIGH, SEC_MID]
        assert any("auto-sync master stream kept first" in d
                   for d in _descriptions(results))

    def test_heals_a_channel_whose_master_was_already_sorted_away(self):
        """A secondary an EARLIER unpinned sort put at position 1 is what
        Dispatcharr's source_stream now reports; identification by account
        + group still finds the real master and moves it back to the top."""
        channel = _channel(
            [SEC_MID, MASTER_SID, SEC_HIGH],
            source_stream={"id": SEC_MID, "name": "FLO 03",
                           "account_id": SECONDARY_B, "account_name": "B"},
        )
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )

    def test_custom_stream_without_account_does_not_block_the_pin(self):
        """A stream read from Dispatcharr with no M3U account (a custom
        stream) is known and is never the auto-sync stream."""
        streams = {**STREAMS, 5001: {"id": 5001, "name": "custom",
                                     "m3u_account": None,
                                     "channel_group": None,
                                     "is_custom": True}}
        channel = _channel([5001, MASTER_SID, SEC_HIGH])
        engine, client = _engine([channel], streams)
        engine._stream_stats_cache = {
            sid: {"stream_name": s["name"]} for sid, s in streams.items()
        }
        rule = _rule(_config(pin_master_stream_first=True),
                     sort_field="stream_name", sort_order="asc")

        _reorder(engine, rule, stream_m3u_map={})

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, 5001]},
        )

    def test_already_sorted_combined_list_is_skipped(self):
        channel = _channel([MASTER_SID, SEC_HIGH, SEC_MID])
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))

        results = _reorder(engine, rule)

        client.update_channel.assert_not_awaited()
        assert any("already sorted" in d for d in _descriptions(results))

    @pytest.mark.parametrize("sort_field, sort_order", [
        ("provider_order", "desc"),
        ("provider_order", "asc"),
        ("stream_name", "asc"),
        ("stream_name", "desc"),
        ("stream_name_natural", "asc"),
        ("quality", "desc"),
        ("smart_sort", "asc"),
    ])
    def test_every_sort_mode_keeps_master_first(self, sort_field, sort_order):
        channel = _channel([SEC_MID, SEC_HIGH, MASTER_SID])
        engine, client = _engine([channel])
        # Seed names so name-based modes have something to sort by.
        engine._stream_stats_cache = {
            sid: {"stream_name": s["name"]} for sid, s in STREAMS.items()
        }
        rule = _rule(_config(pin_master_stream_first=True),
                     sort_field=sort_field, sort_order=sort_order)

        _reorder(engine, rule)

        written = [
            c.args[1]["streams"] for c in client.update_channel.await_args_list
        ]
        final = written[-1] if written else channel["streams"]
        assert final[0] == MASTER_SID
        assert sorted(final[1:]) == sorted([SEC_HIGH, SEC_MID])

    def test_dry_run_reports_the_pinned_reorder_without_writing(self):
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))

        results = _reorder(engine, rule, dry_run=True)

        client.update_channel.assert_not_awaited()
        actions = [r["action"] for r in results["dry_run_results"]]
        assert len(actions) == 1
        assert "Would reorder 3 streams" in actions[0]
        assert "auto-sync master stream kept first" in actions[0]

    def test_identity_lookup_is_one_bulk_read_per_rule(self):
        channels = [
            _channel([MASTER_SID, SEC_MID, SEC_HIGH]),
            _channel([9002, SEC_MID], id=101, name="Other Event"),
        ]
        streams = {**STREAMS, 9002: {"id": 9002, "name": "m2",
                                     "m3u_account": OWNER,
                                     "channel_group": MASTER_GROUP}}
        engine, client = _engine(channels, streams)
        rule = _rule(_config(pin_master_stream_first=True))
        results = {"execution_log": [], "dry_run_results": []}

        _run(engine._reorder_channel_streams(
            [rule], {rule.id: [100, 101]}, results, dry_run=False,
            settings=_settings(),
            stream_m3u_map={**{s: v["m3u_account"] for s, v in STREAMS.items()},
                            9002: OWNER},
        ))

        assert client.get_streams_by_ids.await_count == 1
        assert sorted(client.get_streams_by_ids.await_args.args[0]) == sorted(
            [MASTER_SID, SEC_MID, SEC_HIGH, 9002])
        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )

    def test_recorded_dispatcharr_shapes_identify_the_master(self):
        """Parses the recorded 0.28.2 channel shape (test_channels_importer
        / test_event_sync_cleanup) and the recorded /streams/by-ids/ stream
        shape: stream 39491 is account 17's stream in M3U group 82, and the
        channel is auto_created_by 17."""
        recorded_channel = json.loads('''{"id":12411,"channel_number":50.0,
          "name":"FloRacing 24/7 (FloRacing 247)","channel_group_id":3195,
          "streams":[],"uuid":"08f14609-a078-4af9-9af1-81b1c7d3fff3",
          "auto_created":true,"auto_created_by":17,
          "auto_created_by_name":"Infinity",
          "source_stream":{"id":39491,"name":"FloRacing 24/7 (FloRacing 247)",
          "account_id":17,"account_name":"Infinity"}}''')
        recorded_stream = json.loads(
            (FIXTURES / "dispatcharr_stream_provider_channel_number.json")
            .read_text())
        assert recorded_stream["m3u_account"] == 17
        master_group = recorded_stream["channel_group"]

        secondary = {"id": 7001, "name": "zz secondary", "m3u_account": 18,
                     "channel_group": 999}
        recorded_channel["streams"] = [7001, recorded_stream["id"]]
        engine, client = _engine(
            [recorded_channel],
            {recorded_stream["id"]: recorded_stream, 7001: secondary},
        )
        rule = _rule(_config(master_group_id=master_group,
                             pin_master_stream_first=True),
                     sort_field="stream_name", sort_order="asc")
        results = {"execution_log": [], "dry_run_results": []}

        _run(engine._reorder_channel_streams(
            [rule], {rule.id: [12411]}, results, dry_run=False,
            settings=_settings(), stream_m3u_map={},
        ))

        client.update_channel.assert_awaited_once_with(
            12411, {"streams": [recorded_stream["id"], 7001]},
        )

    def test_override_source_group_streams_identify_the_master(self):
        """Master configured as a Channel Group Override TARGET: the
        auto-sync streams keep their SOURCE group, so the engine accepts
        the override sources recorded for the rule by the attach phase."""
        streams = copy.deepcopy(STREAMS)
        streams[MASTER_SID]["channel_group"] = 82   # override source group
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel], streams)
        rule = _rule(_config(pin_master_stream_first=True))
        engine._event_sync_master_stream_group_ids[rule.id] = {
            MASTER_GROUP, 82,
        }

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )


class TestFailSafeSkips:
    """Master not identifiable as exactly one attached stream -> the
    channel's order is left untouched, never sorted wholesale."""

    def _assert_untouched(self, client, channel, before, results, reason):
        client.update_channel.assert_not_awaited()
        assert channel["streams"] == before
        descriptions = _descriptions(results)
        assert any(
            "auto-sync master stream" in d and "order left unchanged" in d
            and reason in d
            for d in descriptions
        ), descriptions

    def test_channel_without_auto_created_by(self):
        before = [SEC_MID, MASTER_SID, SEC_HIGH]
        channel = _channel(before, auto_created_by=None)
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule)
        self._assert_untouched(client, channel, before, results,
                               "not a Dispatcharr auto-synced channel")

    def test_master_stream_not_attached(self):
        before = [SEC_MID, SEC_HIGH]
        channel = _channel(before)
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule)
        self._assert_untouched(client, channel, before, results,
                               "no attached stream")

    def test_ambiguous_two_owner_streams_in_master_group(self):
        streams = {**STREAMS, 9002: {"id": 9002, "name": "dup",
                                     "m3u_account": OWNER,
                                     "channel_group": MASTER_GROUP}}
        before = [SEC_MID, MASTER_SID, 9002, SEC_HIGH]
        channel = _channel(before)
        engine, client = _engine([channel], streams)
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule, stream_m3u_map={
            **{s: v["m3u_account"] for s, v in STREAMS.items()}, 9002: OWNER})
        self._assert_untouched(client, channel, before, results, "2 attached")

    def test_owner_stream_in_a_different_group_is_not_the_master(self):
        """An owner-account stream outside the master group (e.g. attached
        by hand from another of the owner's groups) is not a candidate."""
        streams = copy.deepcopy(STREAMS)
        streams[MASTER_SID]["channel_group"] = 77
        before = [SEC_MID, MASTER_SID, SEC_HIGH]
        channel = _channel(before)
        engine, client = _engine([channel], streams)
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule)
        self._assert_untouched(client, channel, before, results,
                               "no attached stream")

    def test_stream_metadata_read_failure(self):
        before = [SEC_MID, MASTER_SID, SEC_HIGH]
        channel = _channel(before)
        engine, client = _engine([channel],
                                 fetch_error=RuntimeError("boom"))
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule)
        self._assert_untouched(client, channel, before, results,
                               "unknown")

    def test_source_stream_alone_is_not_trusted(self):
        """source_stream is Dispatcharr's CURRENT first stream; with no
        account/group metadata it must not be pinned."""
        before = [MASTER_SID, SEC_MID, SEC_HIGH]
        channel = _channel(
            before,
            source_stream={"id": MASTER_SID, "name": "x",
                           "account_id": OWNER, "account_name": "A"},
        )
        engine, client = _engine([channel], streams={})
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule, stream_m3u_map={})
        self._assert_untouched(client, channel, before, results, "unknown")

    def test_dry_run_skip_writes_nothing_and_reports(self):
        before = [SEC_MID, SEC_HIGH]
        channel = _channel(before)
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule, dry_run=True)
        rows = results["dry_run_results"]
        assert len(rows) == 1
        assert rows[0]["would_modify"] is False
        assert rows[0]["would_create"] is False
        assert rows[0]["action"].startswith(
            "Would leave order unchanged in 'Snowball Derby': auto-sync "
            "master stream not identifiable (no attached stream")
        self._assert_untouched(client, channel, before, results,
                               "no attached stream")

    def test_auto_created_false_with_owner_account_is_skipped(self):
        """auto_created_by alone is not enough: the channel must be a
        Dispatcharr auto-created channel."""
        before = [SEC_MID, MASTER_SID, SEC_HIGH]
        channel = _channel(before, auto_created=False)
        engine, client = _engine([channel])
        rule = _rule(_config(pin_master_stream_first=True))
        results = _reorder(engine, rule)
        self._assert_untouched(client, channel, before, results,
                               "not a Dispatcharr auto-synced channel")


class TestRunScopedState:
    def test_pin_inputs_are_reset_at_the_start_of_every_run(self):
        """The engine is a long-lived object; stream identity read in one
        run must never decide the next run's pin (stale account/group)."""
        engine, _client = _engine([])
        engine._stream_identity = {MASTER_SID: (OWNER, MASTER_GROUP)}
        engine._event_sync_master_stream_group_ids = {1: {MASTER_GROUP}}
        seen = {}

        async def stop(*_args, **_kwargs):
            seen["identity"] = dict(engine._stream_identity)
            seen["groups"] = dict(engine._event_sync_master_stream_group_ids)
            raise RuntimeError("stop after reset")

        engine._load_existing_data = stop
        with pytest.raises(RuntimeError, match="stop after reset"):
            _run(engine.run_pipeline(dry_run=True, record_execution=False))

        assert seen == {"identity": {}, "groups": {}}


class TestDeprioritizedDescription:
    def test_pinned_failed_master_is_not_reported_deprioritized(self):
        """Smart Sort on a live run lists deprioritized streams in the
        reorder description; the pinned master stays first, so it must not
        be counted there even when its probe failed."""
        channel = _channel([SEC_MID, MASTER_SID, SEC_HIGH])
        engine, client = _engine([channel])
        engine._smart_sort_stats_cache = {
            MASTER_SID: {"stream_name": "master", "probe_status": "failed"},
            SEC_HIGH: {"stream_name": "high", "probe_status": "success",
                       "resolution": "1920x1080"},
            SEC_MID: {"stream_name": "mid", "probe_status": "success",
                      "resolution": "1280x720"},
        }
        settings = DispatcharrSettings(
            m3u_account_priorities=PRIORITIES,
            stream_sort_priority=["m3u_priority"],
            stream_sort_enabled={"m3u_priority": True},
            deprioritize_failed_streams=True,
        )
        rule = _rule(_config(pin_master_stream_first=True),
                     sort_field="smart_sort", sort_order="asc")
        results = {"execution_log": [], "dry_run_results": []}

        _run(engine._reorder_channel_streams(
            [rule], {rule.id: [100]}, results, dry_run=False,
            settings=settings,
            stream_m3u_map={sid: s["m3u_account"] for sid, s in STREAMS.items()},
        ))

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )
        reorder = [d for d in _descriptions(results) if d.startswith("Reordered")]
        assert len(reorder) == 1
        assert "deprioritized" not in reorder[0], reorder[0]


class TestToggleAndDefault:
    def test_toggle_off_keeps_todays_behaviour(self):
        """Explicit false wins over parse_master_from_stream: every stream
        is sorted, master included, and no identity read happens."""
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(_config(parse_master_from_stream=True,
                             pin_master_stream_first=False))

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [SEC_HIGH, SEC_MID, MASTER_SID]},
        )
        client.get_streams_by_ids.assert_not_awaited()

    def test_absent_key_with_parse_master_from_stream_pins(self):
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(_config(parse_master_from_stream=True))

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [MASTER_SID, SEC_HIGH, SEC_MID]},
        )

    def test_absent_key_without_parse_master_from_stream_sorts_all(self):
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(_config())

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [SEC_HIGH, SEC_MID, MASTER_SID]},
        )
        client.get_streams_by_ids.assert_not_awaited()

    def test_non_event_sync_rule_is_unaffected(self):
        """A standard rule never pins, even on an auto-created channel."""
        channel = _channel([MASTER_SID, SEC_MID, SEC_HIGH])
        engine, client = _engine([channel])
        rule = _rule(None, event_sync=False)

        _reorder(engine, rule)

        client.update_channel.assert_awaited_once_with(
            100, {"streams": [SEC_HIGH, SEC_MID, MASTER_SID]},
        )
        client.get_streams_by_ids.assert_not_awaited()


# =============================================================================
# Attach phase records the master stream groups (Channel Group Override)
# =============================================================================


class TestAttachPhaseRecordsMasterStreamGroups:
    def _run_attach(self, group_settings: dict, master_group_id: int):
        channels = [_channel([MASTER_SID])]
        client = MagicMock()
        client.get_m3u_accounts = AsyncMock(return_value=[])
        client._channel_group_name_for_id = AsyncMock(return_value="EVENTS")
        client.get_streams = AsyncMock(return_value={
            "count": 0, "results": [], "next": None,
        })
        client.get_all_m3u_group_settings = AsyncMock(
            return_value=group_settings)
        client.update_channel = AsyncMock(return_value={})
        engine = ChannelPipelineEngine(client)
        engine._existing_channels = channels
        executor = ActionExecutor(
            client, existing_channels=channels, existing_groups=[],
            execution_id=77,
        )
        rule = _rule(_config(master_group_id=master_group_id,
                             pin_master_stream_first=True))
        results = {
            "streams_merged": 0, "streams_skipped": 0,
            "modified_entities": [], "execution_log": [],
            "dry_run_results": [], "rule_match_counts": {},
        }
        _run(engine._run_event_sync_rules(
            [rule], executor, results, dry_run=True,
            triggered_by="manual", channels_touched_ids=set(),
            rule_channel_order_streams={}, stream_m3u_map={},
        ))
        return engine._event_sync_master_stream_group_ids[rule.id]

    def test_plain_master_group_is_its_own_stream_group(self):
        assert self._run_attach({}, MASTER_GROUP) == {MASTER_GROUP}

    def test_override_target_master_accepts_its_source_groups(self):
        settings = {
            82: {"auto_channel_sync": True,
                 "custom_properties": {"group_override": MASTER_GROUP}},
            83: {"auto_channel_sync": True,
                 "custom_properties": {"group_override": 999}},
        }
        assert self._run_attach(settings, MASTER_GROUP) == {MASTER_GROUP, 82}
