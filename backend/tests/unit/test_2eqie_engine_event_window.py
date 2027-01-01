"""Bead enhancedchannelmanager-2eqie (GH #1223): the engine applies the
Create Channel event date window in Pass 2, identically in a dry run and a
real run, and the execution log says why a stream was skipped.

Reported scenario, synthetic names: a rule "stream name contains Cycling"
with a Create Channel action. Today (operator timezone America/Chicago) is
2026-12-14, the day the issue was filed.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_evaluator import StreamContext
from channel_pipeline_executor import ActionResult
from tests.fixtures.operator_clock import operator_clock

# 2026-12-14 15:30 in America/Chicago.
UTC_NOW = datetime(2026, 12, 14, 21, 30)

PAST = "Cycling: Example Tour @ Aug 26 14:45 PM :EX NL 10"
TODAY = "Cycling: Example Stage 5 | Dec 14 2026"
DATELESS = "Cycling: Example Highlights"
FAR = "ExampleBikes 43: 2027 Example Cycling Classic - Men's | Sun Jun 6 2027 12:56AM ET"
NAMES = {1: PAST, 2: TODAY, 3: DATELESS, 4: FAR}


def _streams():
    return [
        StreamContext(stream_id=sid, stream_name=name, m3u_account_id=1,
                      m3u_account_name="Example Provider")
        for sid, name in NAMES.items()
    ]


def _rule(create_params: dict | None = None):
    rule = MagicMock()
    rule.id = 7
    rule.name = "Cycling"
    rule.priority = 0
    rule.m3u_account_id = None
    rule.target_group_id = 5
    rule.enabled = True
    rule.stop_on_first_match = True
    rule.skip_struck_streams = False
    rule.sort_field = None
    rule.sort_order = "asc"
    rule.sort_regex = None
    rule.orphan_action = "none"
    rule.managed_channel_ids = None
    rule.get_managed_channel_ids.return_value = []
    rule.get_conditions.return_value = [
        {"type": "stream_name_contains", "value": "Cycling"}
    ]
    rule.get_actions.return_value = [
        {"type": "create_channel", "name_template": "{stream_name}",
         "if_exists": "skip", **(create_params or {})},
    ]
    rule.get_normalization_group_ids.return_value = []
    rule.match_scope_target_group = False
    return rule


def _run(rule, *, dry_run: bool):
    """Run Pass 1/2 with a recording executor; return (results, executed ids)."""
    client = MagicMock()
    client.assign_channel_numbers = AsyncMock()
    client.get_channels = AsyncMock(return_value={"count": 0, "results": []})
    engine = ChannelPipelineEngine(client)
    engine._existing_channels = []
    engine._existing_groups = [{"id": 5, "name": "Sports"}]
    executed: list[int] = []

    async def fake_execute(action, stream_ctx, exec_ctx, *args, **kwargs):
        executed.append(stream_ctx.stream_id)
        exec_ctx.channels_created += 1
        return ActionResult(
            success=True, action_type="create_channel",
            description=f"{'Would create' if dry_run else 'Created'} channel "
                        f"'{stream_ctx.stream_name}'",
            entity_type="channel", entity_id=None,
            entity_name=stream_ctx.stream_name, created=True,
        )

    execution = MagicMock()
    execution.id = 1
    with patch("channel_pipeline_engine.get_session", return_value=MagicMock()), \
            patch("channel_pipeline_engine.ActionExecutor") as exec_cls, \
            operator_clock(UTC_NOW, "America/Chicago"):
        executor = MagicMock()
        executor.execute = AsyncMock(side_effect=fake_execute)
        executor.verify_epg_assignments = AsyncMock(return_value=(0, 0, 0))
        executor.prune_merge_streams = AsyncMock()
        executor.reorder_streams_on_channels = AsyncMock(return_value=0)
        executor._channel_by_id = {}
        executor._created_channels = {}
        exec_cls.return_value = executor
        engine._refresh_dummy_epg_and_retry = AsyncMock()
        engine._reconcile_orphans = AsyncMock()
        engine._update_rule_stats = AsyncMock()
        results = asyncio.get_event_loop().run_until_complete(
            engine._process_streams(_streams(), [rule], execution, dry_run=dry_run)
        )
    return results, executed


def _log_by_stream(results):
    return {entry["stream_id"]: entry for entry in results["execution_log"]
            if entry.get("stream_id") is not None}


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "real-run"])
def test_past_and_far_future_events_create_nothing(dry_run):
    results, executed = _run(_rule(), dry_run=dry_run)

    assert sorted(executed) == [2, 3]
    assert results["streams_skipped_event_date"] == 2
    assert results["streams_skipped"] == 2
    assert results["streams_matched"] == 2
    assert results["channels_created"] == 2

    log = _log_by_stream(results)
    for sid, status, needle in ((1, "after_window", "in the past"),
                                (4, "before_window", "90 day(s) ahead")):
        (action,) = log[sid]["actions_executed"]
        assert action["type"] == "event_date_window"
        assert action["success"] is True
        assert action["description"].startswith("Skipped: event date")
        assert needle in action["description"]
        assert action["event_window"]["status"] == status
        assert action["event_window"]["event_start"] is not None
        # The rule still won the stream. A real run strips the per-stream
        # rule trace by design (bd-sjdsq BoundedExecutionLog); a dry run keeps it.
        if dry_run:
            assert log[sid]["rules_evaluated"][0]["was_winner"] is True


def test_dry_run_and_real_run_skip_the_same_streams():
    dry, dry_executed = _run(_rule(), dry_run=True)
    real, real_executed = _run(_rule(), dry_run=False)
    assert dry_executed == real_executed
    assert (_log_by_stream(dry)[1]["actions_executed"]
            == _log_by_stream(real)[1]["actions_executed"])


def test_dry_run_results_list_the_skip():
    results, _ = _run(_rule(), dry_run=True)
    skips = [r for r in results["dry_run_results"] if r["stream_id"] in (1, 4)]
    assert len(skips) == 2
    assert all(r["would_create"] is False for r in skips)
    assert all(r["action"].startswith("Skipped: event date") for r in skips)


def test_rule_lookahead_admits_the_far_event():
    _results, executed = _run(
        _rule({"event_lookahead_minutes": 365 * 1440}), dry_run=True
    )
    assert sorted(executed) == [2, 3, 4]


def test_rule_can_turn_the_window_off():
    results, executed = _run(_rule({"event_date_window": False}), dry_run=False)
    assert sorted(executed) == [1, 2, 3, 4]
    assert results.get("streams_skipped_event_date", 0) == 0


def test_rule_without_create_channel_is_not_gated():
    rule = _rule()
    rule.get_actions.return_value = [{"type": "log_match"}]
    _results, executed = _run(rule, dry_run=True)
    assert sorted(executed) == [1, 2, 3, 4]
