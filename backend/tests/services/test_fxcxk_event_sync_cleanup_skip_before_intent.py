"""One cleanup detach that finds its stream already gone does not stop the
rest of the run's cleanup (bead enhancedchannelmanager-fxcxk).

``apply_change`` re-plans the cleanup, then reads the channel. When that read
no longer has the stream (another writer removed it after the plan's read),
there is nothing to send: it returns ``skipped`` without writing an intent,
and without the ``before`` key its other outcomes carry. The executor's
cleanup loop read ``outcome["before"]``, so the KeyError was taken for a
failed write. The stream was reported ``preserve`` with
``cleanup_cancelled_before_mutation``, the cleanup was flagged with an
error, and every later detach in the run was skipped.

Now the skip is reported as what it is (the stream was already detached),
nothing is saved for it, and the cleanup goes on.

The run is the real executor (``execute_event_sync_rule``), recorded as the
engine records it. Real SQLite file database and real engine; only
Dispatcharr is faked.
"""
import copy
import json
from datetime import datetime

import pytest

import channel_pipeline_engine as engine_module
from channel_pipeline_executor import ActionExecutor, ExecutionContext
from models import ChannelPipelineExecution, JournalEntry
from services.event_sync_resolver import SecondaryStream
from tests.services.test_event_sync_cleanup import CONFIG, NEW, OLD, attach
from tests.services.test_hjtln34_event_sync_cleanup_rollback_retry import (  # noqa: F401  (db is a fixture)
    EXECUTION, FlakyUpstream, _execution, db,
)

STREAM_3 = SecondaryStream(name=NEW, group_id=20, stream_id=3, provider_id=18)


async def executor_run(factory, upstream, secondary=(STREAM_3,)) -> dict:
    """Run 2 with the real executor, recorded the way the engine records a
    pure Event Sync run; returns the rule's summary."""
    executor = ActionExecutor(upstream, existing_channels=[copy.deepcopy(upstream.channel)],
                              existing_groups=[], execution_id=EXECUTION)
    context = ExecutionContext(dry_run=False)
    summary = await executor.execute_event_sync_rule(7, "Events", CONFIG, list(secondary), context)
    session = factory()
    execution = ChannelPipelineExecution(
        id=EXECUTION, rule_id=7, rule_name="Events", mode="execute", triggered_by="api",
        status="completed", started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        is_event_sync=True, streams_merged=context.streams_merged,
        channels_created=context.channels_created, groups_created=context.groups_created,
        channels_updated=context.channels_updated,
    )
    execution.set_created_entities(context.created_entities)
    execution.set_modified_entities(context.modified_entities)
    execution.set_event_sync_summary([summary])
    session.add(execution)
    session.commit()
    session.close()
    return summary


def run_rows(factory) -> list[tuple[str, int, str]]:
    """Run 2's own journal rows as (action, stream, state), oldest first."""
    session = factory()
    try:
        rows = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync", JournalEntry.batch_id == str(EXECUTION),
        ).order_by(JournalEntry.id)
        return [(json.loads(r.after_value)["operation"]["action"],
                 json.loads(r.after_value)["operation"]["stream_id"],
                 json.loads(r.after_value)["state"]) for r in rows]
    finally:
        session.close()


class Dispatcharr(FlakyUpstream):
    """Holds a second stale attachment, stream 4. ``before_channel_read``
    callables run, one per read, before a channel read returns: another
    writer acting between the cleanup plan's read and ECM's channel read."""

    def __init__(self):
        super().__init__()
        self.streams[4] = {"id": 4, "name": OLD, "m3u_account": 18, "channel_group": 20}
        self.before_channel_read = []

    async def get_channel(self, cid):
        if self.before_channel_read:
            self.before_channel_read.pop(0)()
        return await super().get_channel(cid)


async def _stale_pair_run(factory, upstream) -> dict:
    """An earlier run attached streams 2 and 4; the event moved on, so run 2
    plans to detach both. Stream 2 is removed by someone else just before
    ECM's first channel read."""
    await attach(upstream, "1", 2)
    await attach(upstream, "1", 4)
    upstream.channel["name"] = NEW
    assert upstream.channel["streams"] == [1, 2, 4]
    removed = []

    def remove_stream_2():
        upstream.channel["streams"] = [s for s in upstream.channel["streams"] if s != 2]
        removed.append(2)

    upstream.before_channel_read.append(remove_stream_2)
    summary = await executor_run(factory, upstream)
    assert removed == [2], "the concurrent removal never ran"
    return summary


def _decision(summary, sid) -> tuple:
    row = next(r for r in summary["cleanup"]["decisions"] if r["stream_id"] == sid)
    return row["decision"], row["reason"]


class TestTheRestOfTheCleanupRuns:

    @pytest.mark.asyncio
    async def test_the_next_detach_still_runs_and_the_skip_is_reported(self, db):
        factory, _ = db
        upstream = Dispatcharr()

        summary = await _stale_pair_run(factory, upstream)

        assert _decision(summary, 2) == ("preserve", "stream_already_detached")
        assert _decision(summary, 4) == ("detached", "no_longer_matches_current_rule")
        assert summary["cleanup"]["error"] is None
        assert summary["attach_errors"] == 0
        assert upstream.channel["streams"] == [1, 3]
        # Nothing was written for stream 2: no intent, no saved change.
        assert run_rows(factory) == [("detach", 4, "confirmed"), ("attach", 3, "confirmed")]
        assert [e["previous"]["streams"] for e in _execution(factory).get_modified_entities()] == [
            [1, 4], [1],
        ]

    @pytest.mark.asyncio
    async def test_the_run_rolls_back_without_restoring_the_stream_it_never_removed(self, db):
        # Also passes on the base, where stream 4 is never detached; it fails
        # a fix that saves the skipped stream as a change.
        factory, _ = db
        upstream = Dispatcharr()
        await _stale_pair_run(factory, upstream)

        result = await engine_module.ChannelPipelineEngine(upstream).rollback_execution(
            EXECUTION, confirm=True,
        )

        assert result["success"] is True, result
        assert upstream.channel["streams"] == [1, 4]
        assert _execution(factory).status == "rolled_back"
