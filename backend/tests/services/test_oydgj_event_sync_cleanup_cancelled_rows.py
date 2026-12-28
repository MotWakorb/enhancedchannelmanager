"""A cancelled change in an Event Sync cleanup run's journal is not undone by
the rollback, and is counted the same way everywhere (bead
enhancedchannelmanager-oydgj).

A cleanup write commits a journal intent, re-reads the channel and stream,
and only then sends its PATCH. When that re-read shows the write is no longer
wanted or safe, the intent is marked ``cancelled``: nothing was sent. Before
this bead:

* the rollback treated a ``cancelled`` row like an unconfirmed one. It
  stopped there and listed it ``unresolvable``, so the rest of the run was
  never rolled back, and a retry stopped at the same row;
* the rollback counted ``cancelled`` rows against the run's saved changes.
  The executor does not save a cancelled attach, so the rollback of a run
  with one refused with ``cleanup_history_incomplete_or_expired``;
* the executor saved a detach that was cancelled because the stream was
  already off the channel, and reported it ``detached``.

Now a cancelled row is skipped and listed nowhere, and none of the saved
changes, the run summary's count and the journal count include it.

The run is the real executor (``execute_event_sync_rule``), recorded as the
engine records it, so the journal rows and saved changes are the ones a real
run writes. Real SQLite file database, real engine, CleanupTask and route;
only Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import update

import channel_pipeline_engine as engine_module
from models import ChannelPipelineExecution, JournalEntry
from services import event_sync_cleanup as cleanup
from tests.services.test_event_sync_cleanup import NEW, attach
from tests.services.test_fxcxk_event_sync_cleanup_skip_before_intent import executor_run, run_rows
from tests.services.test_hjtln34_event_sync_cleanup_rollback_retry import (  # noqa: F401  (db is a fixture)
    EXECUTION, FlakyUpstream, _cleanup_task, _execution, db,
)

AGE = 45  # days: past auto_creation_blob_days (30), inside journal_days (90)


def after_intent(monkeypatch, action: str, change) -> list:
    """Another writer changes Dispatcharr right after the run commits its
    ``action`` intent, before the run re-reads the channel. Returns a list
    that records each time it acted."""
    real = cleanup.write_intent
    acted = []

    def write_intent(operation, batch_id, *args, **kwargs):
        entry_id = real(operation, batch_id, *args, **kwargs)
        if str(batch_id) == str(EXECUTION) and operation["action"] == action and not acted:
            change()
            acted.append(operation["stream_id"])
        return entry_id

    monkeypatch.setattr(cleanup, "write_intent", write_intent)
    return acted


async def _prior_attach(upstream) -> None:
    await attach(upstream)  # an earlier run attached stream 2
    upstream.channel["name"] = NEW  # the event moved on: stream 2 is stale


#: Each way a real run cancels a change, the run's rows it leaves, the
#: channel after the run, and the channel after its rollback.
SCENARIOS = {
    # Someone else attached stream 3 between the intent and the re-read.
    "attach_already_done": dict(
        action="attach", rows=[("detach", 2, "confirmed"), ("attach", 3, "cancelled")],
        after_run=[1, 3], after_rollback=[1, 3, 2],
    ),
    # Stream 3 moved to another account between the intent and the re-read.
    "attach_refused": dict(
        action="attach", rows=[("detach", 2, "confirmed"), ("attach", 3, "cancelled")],
        after_run=[1], after_rollback=[1, 2],
    ),
    # Someone else removed stream 2 between the intent and the re-read.
    "detach_already_done": dict(
        action="detach", rows=[("detach", 2, "cancelled"), ("attach", 3, "confirmed")],
        after_run=[1, 3], after_rollback=[1],
    ),
}


def _concurrent_change(name: str, upstream):
    if name == "attach_already_done":
        return lambda: upstream.channel.update(streams=[*upstream.channel["streams"], 3])
    if name == "attach_refused":
        return lambda: upstream.streams[3].update(m3u_account=19)
    return lambda: upstream.channel.update(streams=[s for s in upstream.channel["streams"] if s != 2])


@pytest.fixture(params=sorted(SCENARIOS))
def cancelled_run(request, db, monkeypatch):
    """A real run 2 that cancelled one change; yields (factory, upstream,
    scenario, summary)."""
    factory, _ = db
    name = request.param
    scenario = SCENARIOS[name]
    upstream = FlakyUpstream()

    async def build():
        await _prior_attach(upstream)
        acted = after_intent(monkeypatch, scenario["action"], _concurrent_change(name, upstream))
        summary = await executor_run(factory, upstream)
        # The wrapper stays: it acts once, and only on run 2's own intents.
        assert acted, "the concurrent change never ran"
        return summary

    return factory, upstream, name, scenario, build


async def _built(cancelled_run):
    factory, upstream, name, scenario, build = cancelled_run
    summary = await build()
    assert run_rows(factory) == scenario["rows"], name
    assert upstream.channel["streams"] == scenario["after_run"], name
    return factory, upstream, name, scenario, summary


async def _rollback(upstream):
    return await engine_module.ChannelPipelineEngine(upstream).rollback_execution(
        EXECUTION, confirm=True,
    )


def _confirmed(factory) -> int:
    return sum(1 for _, _, state in run_rows(factory) if state == "confirmed")


class TestTheCountsAgree:

    @pytest.mark.asyncio
    async def test_saved_changes_and_run_summary_count_only_the_confirmed_rows(self, cancelled_run):
        factory, _, name, _, summary = await _built(cancelled_run)
        execution = _execution(factory)

        record_count, missing = engine_module.ChannelPipelineEngine._cleanup_changes_from_record(execution)

        assert missing is None, name
        assert len(execution.get_modified_entities()) == _confirmed(factory), name
        assert record_count == _confirmed(factory), name

    @pytest.mark.asyncio
    async def test_a_detach_cancelled_after_its_intent_is_not_reported_detached(self, db, monkeypatch):
        factory, _ = db
        upstream = FlakyUpstream()
        await _prior_attach(upstream)
        after_intent(monkeypatch, "detach", _concurrent_change("detach_already_done", upstream))

        summary = await executor_run(factory, upstream)

        row = next(r for r in summary["cleanup"]["decisions"] if r["stream_id"] == 2)
        assert row["decision"] == "preserve"
        assert row["reason"] == "stream_already_detached"
        assert summary["cleanup"]["error"] is None
        assert summary["attach_errors"] == 0


class TestTheRollbackSkipsACancelledChange:

    @pytest.mark.asyncio
    async def test_it_rolls_back_the_rest_and_leaves_the_cancelled_row(self, cancelled_run):
        factory, upstream, name, scenario, _ = await _built(cancelled_run)

        result = await _rollback(upstream)

        assert result["success"] is True, (name, result)
        assert upstream.channel["streams"] == scenario["after_rollback"], name
        assert _execution(factory).status == "rolled_back"
        # The cancelled row stays cancelled: nothing was sent, nothing undone.
        assert [state for _, _, state in run_rows(factory)] == [
            "cancelled" if state == "cancelled" else "reverted" for _, _, state in scenario["rows"]
        ], name

    @pytest.mark.asyncio
    async def test_it_is_rebuilt_after_the_blob_purge(self, cancelled_run):
        factory, upstream, name, scenario, _ = await _built(cancelled_run)
        old = datetime.utcnow() - timedelta(days=AGE)
        session = factory()
        session.execute(update(JournalEntry).values(timestamp=old))
        session.execute(update(ChannelPipelineExecution)
                        .where(ChannelPipelineExecution.id == EXECUTION)
                        .values(started_at=old, completed_at=old))
        session.commit()
        session.close()
        await _cleanup_task(factory)
        assert _execution(factory).get_modified_entities() == []

        result = await _rollback(upstream)

        assert result["success"] is True, (name, result)
        assert upstream.channel["streams"] == scenario["after_rollback"], name

    @pytest.mark.asyncio
    async def test_a_failed_attempt_does_not_list_the_cancelled_change(self, cancelled_run):
        factory, upstream, name, scenario, _ = await _built(cancelled_run)
        upstream.refuse = 1

        first = await _rollback(upstream)

        assert first["success"] is False, name
        assert first["retryable"] is True, name
        listed = [(line["streamId"], line["reason"]) for line in first["streams_not_restored"]]
        expected = [(sid, "remove_failed" if action == "attach" else "restore_failed")
                    for action, sid, state in reversed(scenario["rows"]) if state == "confirmed"]
        assert listed == expected, name
        assert _execution(factory).get_rollback_not_reverted()["streams_not_restored"] == \
            first["streams_not_restored"]

        retry = await _rollback(upstream)

        assert retry["success"] is True, (name, retry)
        assert upstream.channel["streams"] == scenario["after_rollback"], name

    @pytest.mark.asyncio
    async def test_a_run_whose_only_change_was_cancelled_has_nothing_to_undo(self, db, monkeypatch):
        # Not "history missing or expired": the journal is there, and says
        # the run sent nothing.
        factory, _ = db
        upstream = FlakyUpstream()
        upstream.channel["name"] = NEW  # nothing the rule owns: no detach
        acted = after_intent(monkeypatch, "attach", _concurrent_change("attach_already_done", upstream))
        await executor_run(factory, upstream)
        assert acted
        assert run_rows(factory) == [("attach", 3, "cancelled")]
        writes = len(upstream.writes)

        result = await _rollback(upstream)

        assert result["success"] is True, result
        assert len(upstream.writes) == writes
        assert upstream.channel["streams"] == [1, 3]
        assert _execution(factory).status == "rolled_back"

    @pytest.mark.asyncio
    async def test_the_replay_compensation_skips_it_too(self, cancelled_run):
        # rollback_batch without resolve_uncertain or a count, as the
        # prepared-plan replay compensation calls it.
        factory, upstream, name, scenario, _ = await _built(cancelled_run)

        result = await cleanup.rollback_batch(upstream, str(EXECUTION))

        assert result["success"] is True, (name, result)
        assert upstream.channel["streams"] == scenario["after_rollback"], name


class TestTheRoute:

    @pytest.mark.asyncio
    async def test_the_rollback_answers_200_and_marks_the_run_rolled_back(self, cancelled_run, async_client):
        factory, upstream, name, scenario, _ = await _built(cancelled_run)
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 200, (name, response.text)
        assert response.json()["success"] is True
        assert _execution(factory).status == "rolled_back"
        assert upstream.channel["streams"] == scenario["after_rollback"], name
