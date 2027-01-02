"""Bead enhancedchannelmanager-njvjm (GH #1224): the engine schedules event
channels around the event.

Drives the REAL ``run_pipeline`` (real executor, real Pass 4) against a
mocked Dispatcharr client. The operator clock is frozen at 2027-01-01 12:00
America/Chicago. The rule matches "Cycling" and its Create Channel action
sets show-before 180 minutes and remove-after 30 minutes (assumed length
180, the default). Streams, all synthetic:

* 601 starts 20:00 today: before show-before (17:00), no channel yet;
* 602 starts 14:00 today: inside, a channel is created (journaled);
* 603 started 08:00 today: removal time 11:30 has passed; its channel 999,
  made by this rule earlier, is removed per Orphan Cleanup ("event ended");
* 604 was today, now says Jan 3 (postponed): its channel 998 is removed and
  comes back inside the new window (journaled both ways);
* 605 has no date: unaffected.

PO decisions (2027-01-01): before the window there is no channel at all;
ECM does not run rules at event times (warn); removal follows the rule's
Orphan Cleanup setting with a warning when it is 'none'.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_evaluator import StreamContext
from tests.fixtures.operator_clock import operator_clock

# 2027-01-01 12:00 America/Chicago.
UTC_NOW = datetime(2027, 1, 1, 18, 0)

LATER = "Cycling: Later Race | Jan 1 2027 20:00"
SOON = "Cycling: Soon Race | Jan 1 2027 14:00"
ENDED = "Cycling: Ended Stage | Jan 1 2027 08:00"
MOVED = "Cycling: Moved Race | Jan 3 2027 20:00"
DATELESS = "Cycling: Highlights"

SCHEDULE = {
    "event_show_before_minutes": 180,
    "event_remove_after_minutes": 30,
}


def _streams():
    return [
        StreamContext(stream_id=sid, stream_name=name, m3u_account_id=1,
                      m3u_account_name="Example Provider")
        for sid, name in ((601, LATER), (602, SOON), (603, ENDED),
                          (604, MOVED), (605, DATELESS))
    ]


class _Harness:
    def __init__(self):
        self.client = MagicMock()
        # Channels this rule made on an earlier run, named as the rule names
        # them so a default (0008) run finds them again with if_exists=skip.
        self.existing = [
            {"id": 999, "name": ENDED, "channel_group_id": 5,
             "channel_number": 50, "streams": [603]},
            {"id": 998, "name": MOVED, "channel_group_id": 5,
             "channel_number": 51, "streams": [604]},
        ]
        self.client.get_channels = AsyncMock(
            return_value={"count": 2, "results": [dict(c) for c in self.existing]}
        )
        self.client.get_channel_groups = AsyncMock(
            return_value=[{"id": 5, "name": "Sports"}]
        )
        self.client.update_channel = AsyncMock()
        self.client.delete_channel = AsyncMock()
        self.client.assign_channel_numbers = AsyncMock()
        self.client.get_channel_profiles = AsyncMock(return_value=[{"id": 1}])
        ids = iter(range(1000, 2000))
        self.client.create_channel = AsyncMock(side_effect=lambda data: {
            "id": next(ids), "name": data["name"],
            "channel_number": data.get("channel_number"),
            "channel_group_id": data.get("channel_group_id"),
            "streams": data.get("streams", []),
        })
        self.engine = ChannelPipelineEngine(self.client)
        self.journal_entries: list[dict] = []

    def rule(self, create_params=None, orphan_action="delete"):
        from models import ChannelPipelineRule

        rule = ChannelPipelineRule()
        rule.id = 1
        rule.name = "Cycling"
        rule.priority = 0
        rule.enabled = True
        rule.m3u_account_id = None
        rule.target_group_id = 5
        rule.stop_on_first_match = True
        rule.match_scope_target_group = False
        rule.match_scope_group_id = None
        rule.skip_struck_streams = False
        rule.sort_field = None
        rule.orphan_action = orphan_action
        rule.set_conditions([{"type": "stream_name_contains", "value": "Cycling"}])
        rule.set_actions([{
            "type": "create_channel", "name_template": "{stream_name}",
            "if_exists": "skip", **(create_params or {}),
        }])
        rule.set_managed_channel_ids([999, 998])
        return rule

    def run(self, rule, *, dry_run=False):
        self.engine._load_rules = AsyncMock(return_value=[rule])
        self.engine._fetch_streams = AsyncMock(return_value=_streams())
        execution = MagicMock(id=1, mode="dry_run" if dry_run else "execute")
        self.engine._create_execution = AsyncMock(return_value=execution)
        self.engine._save_execution = AsyncMock()
        self.engine._update_rule_stats = AsyncMock()

        def capture(entries):
            self.journal_entries.extend(entries)
            return True

        with patch("channel_pipeline_engine.get_session", return_value=MagicMock()), \
                patch("channel_pipeline_executor.journal.log_entries", side_effect=capture), \
                operator_clock(UTC_NOW, "America/Chicago"):
            return asyncio.get_event_loop().run_until_complete(
                self.engine.run_pipeline(dry_run=dry_run)
            )

    def created_names(self):
        return sorted(call.args[0]["name"] for call in self.client.create_channel.await_args_list)

    def deleted_ids(self):
        return sorted(call.args[0] for call in self.client.delete_channel.await_args_list)

    def window_journal(self):
        return [e for e in self.journal_entries
                if e["action_type"].startswith("event_window_")]


def _orphan_actions(result):
    return [
        action
        for entry in result["execution_log"]
        if str(entry.get("stream_name", "")).startswith("[Orphan]")
        for action in entry["actions_executed"]
    ]


def _log_action(result, stream_id):
    for entry in result["execution_log"]:
        if entry.get("stream_id") == stream_id:
            return entry["actions_executed"]
    raise AssertionError(f"no log entry for stream {stream_id}")


class TestRealRun:
    def test_channels_follow_the_event_schedule(self):
        h = _Harness()
        result = h.run(h.rule(SCHEDULE))

        # 602 inside the window and the dateless 605 are created; 601 is not
        # yet due; 603's and 604's old channels are removed.
        assert h.created_names() == sorted([SOON, DATELESS])
        assert h.deleted_ids() == [998, 999]

        (later,) = _log_action(result, 601)
        assert later["type"] == "event_date_window"
        assert "appears at 2027-01-01 17:00" in later["description"]

        orphan = {a["entity_id"]: a for a in _orphan_actions(result)}
        assert "event ended" in orphan[999]["description"]
        assert "moved later" in orphan[998]["description"]
        assert "2027-01-03 17:00" in orphan[998]["description"]

    def test_window_driven_creates_and_removals_are_journaled_with_the_reason(self):
        h = _Harness()
        h.run(h.rule(SCHEDULE))
        entries = h.window_journal()
        by_type = {}
        for entry in entries:
            by_type.setdefault(entry["action_type"], []).append(entry)

        (create,) = by_type["event_window_create"]
        assert create["entity_name"] == SOON
        assert create["after_value"]["stream_id"] == 602
        assert create["after_value"]["event_start"].startswith("2027-01-01T14:00")
        assert create["after_value"]["removes_at"].startswith("2027-01-01T17:30")
        assert create["category"] == "auto_creation"
        assert create["user_initiated"] is False

        removals = {e["entity_id"]: e for e in by_type["event_window_remove"]}
        assert set(removals) == {998, 999}
        assert removals[999]["after_value"]["reason"] == "event_ended"
        assert removals[998]["after_value"]["reason"] == "not_yet_open"
        assert "event ended" in removals[999]["description"]
        assert removals[999]["before_value"]["orphan_action"] == "delete"

    def test_postponed_event_comes_back_inside_its_new_window(self):
        h = _Harness()
        h.run(h.rule(SCHEDULE))
        assert 998 in h.deleted_ids()
        # Two days later, 17:30 on Jan 3: the moved race is inside again.
        h2 = _Harness()
        h2.client.get_channels = AsyncMock(return_value={"count": 0, "results": []})
        rule = h2.rule(SCHEDULE)
        rule.set_managed_channel_ids([])
        h2.engine._load_rules = AsyncMock(return_value=[rule])
        h2.engine._fetch_streams = AsyncMock(return_value=[
            StreamContext(stream_id=604, stream_name=MOVED, m3u_account_id=1,
                          m3u_account_name="Example Provider"),
        ])
        execution = MagicMock(id=2, mode="execute")
        h2.engine._create_execution = AsyncMock(return_value=execution)
        h2.engine._save_execution = AsyncMock()
        h2.engine._update_rule_stats = AsyncMock()

        def capture(entries):
            h2.journal_entries.extend(entries)
            return True

        with patch("channel_pipeline_engine.get_session", return_value=MagicMock()), \
                patch("channel_pipeline_executor.journal.log_entries", side_effect=capture), \
                operator_clock(datetime(2027, 1, 3, 23, 30), "America/Chicago"):
            asyncio.get_event_loop().run_until_complete(h2.engine.run_pipeline(dry_run=False))
        assert h2.created_names() == [MOVED]
        assert [e["action_type"] for e in h2.window_journal()] == ["event_window_create"]

    def test_move_uncategorized_follows_orphan_cleanup_with_the_reason(self):
        h = _Harness()
        result = h.run(h.rule(SCHEDULE, orphan_action="move_uncategorized"))
        assert h.deleted_ids() == []
        moved = sorted(call.args[0] for call in h.client.update_channel.await_args_list
                       if call.args[1] == {"channel_group_id": None})
        assert moved == [998, 999]
        orphan = {a["entity_id"]: a for a in _orphan_actions(result)}
        assert "event ended" in orphan[999]["description"]

    def test_orphan_cleanup_none_keeps_the_channel_and_warns(self):
        h = _Harness()
        result = h.run(h.rule(SCHEDULE, orphan_action="none"))
        assert h.deleted_ids() == []
        kept = [
            a for entry in result["execution_log"]
            for a in entry["actions_executed"]
            if a["type"] == "event_window_kept"
        ]
        assert {a["entity_id"] for a in kept} == {998, 999}
        assert all("Orphan Cleanup is None" in a["description"] for a in kept)
        assert all(e["action_type"] != "event_window_remove" for e in h.window_journal())


class TestDryRun:
    def test_dry_run_shows_appears_at_removal_reasons_and_warnings(self):
        h = _Harness()
        result = h.run(h.rule(SCHEDULE), dry_run=True)
        assert h.created_names() == []
        assert h.deleted_ids() == []
        assert h.window_journal() == []

        rows = result["dry_run_results"]
        (later,) = [r for r in rows if r["stream_id"] == 601]
        assert later["would_create"] is False
        assert "appears at 2027-01-01 17:00" in later["action"]
        assert later["event_window"]["appears_at"].startswith("2027-01-01T17:00")

        (soon,) = [r for r in rows if r["stream_id"] == 602]
        assert soon["would_create"] is True
        assert soon["event_window"]["removes_at"].startswith("2027-01-01T17:30")

        orphans = {r["stream_name"]: r for r in rows if r["stream_name"].startswith("[Orphan]")}
        assert "event ended" in orphans[f"[Orphan] {ENDED}"]["action"]
        assert "moved later" in orphans[f"[Orphan] {MOVED}"]["action"]

        warnings = [r for r in rows if r.get("event_schedule_warning")]
        assert [w["warning_code"] for w in warnings] == ["event_schedule_needs_rule_schedule"]
        assert "does not run rules at event times" in warnings[0]["action"]

    def test_dry_run_warns_when_orphan_cleanup_is_none(self):
        h = _Harness()
        result = h.run(h.rule(SCHEDULE, orphan_action="none"), dry_run=True)
        codes = [r["warning_code"] for r in result["dry_run_results"]
                 if r.get("event_schedule_warning")]
        assert codes == ["event_schedule_needs_rule_schedule",
                         "event_schedule_orphan_cleanup_none"]
        kept = [r for r in result["dry_run_results"] if r["stream_name"].startswith("[Event schedule] Cycling:")]
        assert len(kept) == 2
        assert all(r["action"].startswith("Kept") for r in kept)


class TestDefaultsReproduce0008:
    """No schedule keys: the same streams give 0008's outcome, and nothing
    the schedule adds (journal rows, warnings, verdict keys) appears."""

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real-run", "dry-run"])
    def test_default_rule_is_0008(self, dry_run):
        h = _Harness()
        result = h.run(h.rule(), dry_run=dry_run)
        # 0008: every dated stream is inside the 90-day look-ahead / 2-day
        # grace, so 601/602/605 get channels and 603/604 keep theirs.
        if not dry_run:
            assert h.created_names() == sorted([LATER, SOON, DATELESS])
        assert h.deleted_ids() == []
        assert result.get("streams_skipped_event_date", 0) == 0
        assert h.window_journal() == []
        assert _orphan_actions(result) == []
        for row in result["dry_run_results"]:
            assert "event_window" not in row
            assert not row.get("event_schedule_warning")
        assert all(
            a["type"] not in ("event_window_kept",)
            for entry in result["execution_log"] for a in entry["actions_executed"]
        )


class TestPlanDecisionIgnoresTheWindowClock:
    """MCP prepare/commit re-plans at commit and refuses a changed decision.
    The window's verdicts record the instant they judged against (``now``);
    a commit seconds after prepare must not read that as drift. Found while
    building this bead: it already broke 0008 rules whose window skipped a
    stream (here, a zero look-ahead)."""

    def _decision_hash(self, utc_now, params):
        from routers.channel_pipeline import _canonical_pipeline_decision
        from services.mutation_plan_store import canonical_hash

        h = _Harness()
        rule = h.rule(params)
        h.engine._load_rules = AsyncMock(return_value=[rule])
        h.engine._fetch_streams = AsyncMock(return_value=_streams())
        h.engine._update_rule_stats = AsyncMock()
        with patch("channel_pipeline_engine.get_session", return_value=MagicMock()), \
                operator_clock(utc_now, "America/Chicago"):
            result = asyncio.get_event_loop().run_until_complete(h.engine.run_pipeline(
                dry_run=False, record_execution=False, plan_only=True,
                skip_prerefresh=True,
            ))
        return canonical_hash(_canonical_pipeline_decision(
            {"result": result, "write_plan": {}, "snapshot": []}
        ))

    @pytest.mark.parametrize("params", [
        {"event_lookahead_minutes": 0}, SCHEDULE,
    ], ids=["0008-zero-lookahead", "scheduled"])
    def test_seconds_apart_is_the_same_decision(self, params):
        assert (self._decision_hash(datetime(2027, 1, 1, 18, 0, 0), params)
                == self._decision_hash(datetime(2027, 1, 1, 18, 0, 5), params))

    def test_a_window_boundary_crossed_is_a_different_decision(self):
        # 16:59 -> 17:01: the 20:00 race's channel opens at 17:00.
        assert (self._decision_hash(datetime(2027, 1, 1, 22, 59), SCHEDULE)
                != self._decision_hash(datetime(2027, 1, 1, 23, 1), SCHEDULE))


class TestPreparedPlanPreview:
    """MCP's dry run is a prepared plan (a real-mode, plan-only run with no
    dry_run_results); its preview carries the schedule from the run log."""

    def _plan_view(self, params, orphan_action="delete"):
        from routers.channel_pipeline import _pipeline_plan_view

        h = _Harness()
        rule = h.rule(params, orphan_action=orphan_action)
        h.engine._load_rules = AsyncMock(return_value=[rule])
        h.engine._fetch_streams = AsyncMock(return_value=_streams())
        h.engine._update_rule_stats = AsyncMock()
        with patch("channel_pipeline_engine.get_session", return_value=MagicMock()), \
                operator_clock(UTC_NOW, "America/Chicago"):
            result = asyncio.get_event_loop().run_until_complete(h.engine.run_pipeline(
                dry_run=False, record_execution=False, plan_only=True,
                skip_prerefresh=True,
            ))
        return _pipeline_plan_view(result)

    def test_preview_lists_appears_at_removal_reasons_and_warnings(self):
        rows = self._plan_view(SCHEDULE)["event_schedule"]
        texts = [r["description"] for r in rows]
        assert any(r.get("warning_code") == "event_schedule_needs_rule_schedule" for r in rows)
        assert any("appears at 2027-01-01 17:00" in t for t in texts)
        orphan = [r for r in rows if r["stream_name"].startswith("[Orphan]")]
        assert {r["event_window"]["reason"] for r in orphan} == {"event_ended", "not_yet_open"}
        assert all("now" not in r.get("event_window", {}) for r in rows)

    def test_orphan_cleanup_none_preview_lists_kept_channels(self):
        rows = self._plan_view(SCHEDULE, orphan_action="none")["event_schedule"]
        assert any(r.get("warning_code") == "event_schedule_orphan_cleanup_none" for r in rows)
        assert sum(r["description"].startswith("Kept") for r in rows) == 2

    def test_default_rule_preview_has_no_schedule(self):
        assert "event_schedule" not in self._plan_view({})


class TestRecordedDispatcharrShapes:
    """Recorded from the live proof on Dispatcharr 0.35.1 (synthetic data):
    a channel lists its streams as ids, and a provider renaming a stream
    (the event moved) keeps the stream's id, so the departure lookup finds
    the moved event's channel."""

    FIXTURE = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "fixtures" / "njvjm_dispatcharr_event_channels_recorded.json"
    )

    def _recorded(self):
        import json
        return json.loads(self.FIXTURE.read_text())

    def test_recorded_version_is_0351(self):
        assert self._recorded()["_recorded"]["dispatcharr"]["version"] == "0.35.1"

    def test_renamed_stream_keeps_its_id(self):
        data = self._recorded()
        before = data["GET /api/channels/streams/2/ (before rename)"]
        after = data["GET /api/channels/streams/2/ (after the M3U renamed it and refreshed)"]
        assert before["id"] == after["id"]
        assert before["name"] != after["name"]

    def test_departure_lookup_reads_recorded_channels(self):
        from channel_pipeline_event_window import EventDateWindow, evaluate_event_window

        data = self._recorded()
        channels = data["GET /api/channels/channels/?page_size=50"]["results"]
        moved = data["GET /api/channels/streams/2/ (after the M3U renamed it and refreshed)"]
        (channel,) = [c for c in channels if moved["id"] in c["streams"]]
        verdict = evaluate_event_window(
            moved["name"], now=datetime(2027, 1, 1, 21, 0).astimezone(),
            window=EventDateWindow(show_before_minutes=180, remove_after_minutes=30),
        )
        departures = {moved["id"]: verdict}
        assert ChannelPipelineEngine._event_window_departure(channel, departures) is verdict
        other = next(c for c in channels if moved["id"] not in c["streams"])
        assert ChannelPipelineEngine._event_window_departure(other, departures) is None
