"""A cancelled ``POST /run/commit`` does not leave its run 'running'
(bead enhancedchannelmanager-hjtln.25, path 1).

The commit handler creates the execution row, then replays the planned
writes. It marked the row failed only for ``PartialReplayError`` and a
drifted read set. When the request was cancelled part-way (the 30-second
request timeout, or event-loop teardown at shutdown), nothing marked it, and because a
running run cannot be rolled back (bead hjtln.22), the run could not be
reverted until the next restart.

Two changes, both tested here:

* ``POST /run/commit`` on both mounts is exempt from the request timeout, by
  the same ``_TIMEOUT_EXEMPT_ROUTES`` mechanism as the revert routes (bead
  hjtln.24). The timeout no longer cancels it.
* Any other cancellation (event-loop teardown at shutdown; on this
  uvicorn/Starlette stack a client disconnect does not cancel the handler)
  still ends with the row
  ``failed``. When the cancellation lands mid-replay, the row is marked once
  the replay's own compensation has finished, with the partial-replay
  evidence. While that compensation is still running the row stays
  ``running``, so a rollback cannot overlap it.

The handler is driven directly in an asyncio task so the test controls
exactly when the cancellation lands. Dispatcharr is a fake.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from models import ChannelPipelineExecution
from routers import channel_pipeline as router
from services import mutation_plan_store as store
from services import pipeline_write_plan
from services.mutation_plan_store import canonical_hash
from tests.services.test_hjtln25_replay_cancellation_compensates import (
    CREATED_ID, BlockingClient,
)

MOUNTS = ["/api/channel-pipeline", "/api/auto-creation"]
BUDGET = 0.2


def _payload():
    return {
        "request": {"m3u_account_ids": None, "rule_ids": [7]},
        "result": {"event_sync": [], "planned_review_candidates": [], "execution_log": []},
        "write_plan": {
            "writes": [
                {"method": "create_channel", "args": [{"name": "New Sports"}],
                 "kwargs": {}, "event_sync": None},
                {"method": "update_channel", "args": [7, {"name": "Renamed"}],
                 "kwargs": {}, "event_sync": None},
            ],
            "channel_preconditions": {}, "group_preconditions": {},
            "profile_preconditions": {},
        },
        "snapshot": [],
    }


class _Commit:
    """Run the real commit handler in a task, against the test database."""

    def __init__(self, test_engine, client, *, validate=None):
        self.factory = sessionmaker(bind=test_engine)
        self.client = client
        self.validate = validate
        self.task = None

    async def __aenter__(self):
        payload = _payload()
        fresh_store = store.MutationPlanStore()
        plan = fresh_store.create(
            "channel_pipeline", payload,
            canonical_hash(router._canonical_pipeline_decision(payload)),
        )
        self.plan, self.store = plan, fresh_store
        engine = type("Engine", (), {"client": self.client})()
        self.patches = [
            patch.object(store, "mutation_plan_store", fresh_store),
            patch.object(router, "_ensure_engine", AsyncMock(return_value=engine)),
            patch.object(router, "_compute_pipeline_plan_payload", AsyncMock(return_value=payload)),
            patch.object(router, "get_session", self.factory),
        ]
        if self.validate is not None:
            self.patches.append(
                patch.object(pipeline_write_plan, "validate_read_set", self.validate)
            )
        for item in self.patches:
            item.start()
        self.task = asyncio.create_task(router.commit_auto_creation_pipeline(
            router.CommitPipelinePlanRequest(
                plan_id=plan.plan_id, plan_hash=plan.payload_hash, phase="execute",
            ),
            _admin=None,
        ))
        return self

    async def __aexit__(self, *exc):
        if self.task is not None and not self.task.done():
            self.task.cancel()
        for item in reversed(self.patches):
            item.stop()
        return False

    async def cancelled(self):
        with pytest.raises(asyncio.CancelledError):
            await self.task

    def run(self):
        session = self.factory()
        try:
            return session.query(ChannelPipelineExecution).one()
        finally:
            session.close()

    async def status_becomes(self, status, attempts=200):
        for _ in range(attempts):
            if self.run().status == status:
                return self.run()
            await asyncio.sleep(0.01)
        raise AssertionError(f"run stayed {self.run().status!r}, expected {status!r}")


class TestCancelledMidReplay:

    @pytest.mark.asyncio
    async def test_the_run_is_failed_with_the_partial_replay_evidence(self, test_engine):
        client = BlockingClient()
        async with _Commit(test_engine, client) as commit:
            await asyncio.wait_for(client.update_started.wait(), 2)
            commit.task.cancel()
            await commit.cancelled()

            run = commit.run()

        assert run.status == "failed"
        assert "cancel" in run.error_message.lower()
        assert run.completed_at is not None
        # The replay's own compensation ran: the channel it created is gone.
        assert ("delete_channel", CREATED_ID) in client.calls
        evidence = run.get_execution_log()[0]
        assert evidence["type"] == "partial_replay_failure"
        assert evidence["failed_index"] == 1
        assert evidence["completed_targets"] == [f"create_channel#0->{CREATED_ID}"]

    @pytest.mark.asyncio
    async def test_a_second_cancellation_keeps_the_run_running_until_compensation_ends(
        self, test_engine,
    ):
        client = BlockingClient(block_delete=True)
        async with _Commit(test_engine, client) as commit:
            await asyncio.wait_for(client.update_started.wait(), 2)
            commit.task.cancel()
            await asyncio.wait_for(client.delete_started.wait(), 2)
            commit.task.cancel()
            await commit.cancelled()

            # Compensation is still writing Dispatcharr: the run must still
            # read as running, so hjtln.22 refuses a rollback that would
            # overlap it.
            assert commit.run().status == "running"

            client.release_delete.set()
            run = await commit.status_becomes("failed")

        assert run.get_execution_log()[0]["type"] == "partial_replay_failure"
        assert ("delete_channel", CREATED_ID) in client.calls


class TestCancelledOutsideTheReplay:

    @pytest.mark.asyncio
    async def test_cancelled_during_the_pre_replay_revalidation(self, test_engine):
        client = BlockingClient()
        calls = []
        blocked = asyncio.Event()

        async def validate(_client, _plan):
            calls.append(1)
            if len(calls) == 2:
                blocked.set()
                await asyncio.Event().wait()

        async with _Commit(test_engine, client, validate=validate) as commit:
            await asyncio.wait_for(blocked.wait(), 2)
            commit.task.cancel()
            await commit.cancelled()
            run = commit.run()

        assert run.status == "failed"
        assert "cancel" in run.error_message.lower()
        assert client.calls == []

    @pytest.mark.asyncio
    async def test_an_unexpected_error_after_the_row_exists_fails_the_run(self, test_engine):
        client = BlockingClient()
        client.release_update.set()
        with patch.object(
            pipeline_write_plan, "journal_entries_for_plan",
            side_effect=RuntimeError("boom"),
        ):
            async with _Commit(test_engine, client) as commit:
                with pytest.raises(RuntimeError):
                    await commit.task
                run = commit.run()

        assert run.status == "failed"
        assert "boom" in run.error_message


class TestTheStoredMessageSaysHowCompensationEnded:
    """DI25-5: the message is built from the compensation task's actual
    outcome, once it is done, not chosen before it finishes."""

    @staticmethod
    def _running_row(factory):
        from datetime import datetime

        session = factory()
        try:
            row = ChannelPipelineExecution(
                mode="execute", triggered_by="api", status="running",
                started_at=datetime.utcnow(),
            )
            session.add(row)
            session.commit()
            return row.id
        finally:
            session.close()

    async def _interrupt(self, test_engine, compensation_body):
        factory = sessionmaker(bind=test_engine)
        run = router._CommitRun()
        run.execution_id = self._running_row(factory)
        run.replay_outcome = pipeline_write_plan.ReplayOutcome()
        gate = asyncio.Event()

        async def compensation():
            await gate.wait()
            return await compensation_body()

        run.replay_outcome.compensation = asyncio.ensure_future(compensation())
        with patch.object(router, "get_session", factory):
            router._fail_interrupted_commit(run, asyncio.CancelledError())
            gate.set()
            try:
                await run.replay_outcome.compensation
            except BaseException:  # noqa: BLE001 - the outcome under test
                pass
            await asyncio.sleep(0)
        session = factory()
        try:
            row = session.get(ChannelPipelineExecution, run.execution_id)
            return row.status, row.error_message
        finally:
            session.close()

    @pytest.mark.asyncio
    async def test_compensation_that_finished(self, test_engine):
        async def finished():
            return pipeline_write_plan.PartialReplayError(1, [], [])

        status, message = await self._interrupt(test_engine, finished)
        assert status == "failed"
        assert "compensation ran" in message

    @pytest.mark.asyncio
    async def test_compensation_that_raised(self, test_engine):
        async def raised():
            raise RuntimeError("rollback_batch exploded")

        status, message = await self._interrupt(test_engine, raised)
        assert status == "failed"
        assert "compensation ran" not in message
        assert "compensation failed" in message

    @pytest.mark.asyncio
    async def test_compensation_that_was_cancelled(self, test_engine):
        async def cancelled():
            raise asyncio.CancelledError()

        status, message = await self._interrupt(test_engine, cancelled)
        assert status == "failed"
        assert "compensation ran" not in message
        assert "compensation was cancelled" in message

    @pytest.mark.asyncio
    async def test_no_compensation(self, test_engine):
        factory = sessionmaker(bind=test_engine)
        run = router._CommitRun()
        run.execution_id = self._running_row(factory)
        with patch.object(router, "get_session", factory):
            router._fail_interrupted_commit(run, asyncio.CancelledError())
        session = factory()
        try:
            message = session.get(ChannelPipelineExecution, run.execution_id).error_message
        finally:
            session.close()
        assert "cancelled" in message and "compensation" not in message


class TestACommitWaitsForAPreviousCompensation:
    """DI25-2: a cancelled commit releases the planned-run lock while its
    shielded compensation may still be writing Dispatcharr. A new commit must
    not replay alongside it."""

    @pytest.fixture
    def in_flight(self):
        """A compensation task from an earlier, cancelled commit."""
        release = asyncio.Event()
        task = asyncio.ensure_future(release.wait())
        pipeline_write_plan._COMPENSATION_TASKS.add(task)
        task.add_done_callback(pipeline_write_plan._COMPENSATION_TASKS.discard)
        yield release
        release.set()
        task.cancel()
        # The test's event loop may close before the task runs again; never
        # leave it in the module-level set for the next test.
        pipeline_write_plan._COMPENSATION_TASKS.discard(task)

    @pytest.mark.asyncio
    async def test_refused_with_409_before_the_plan_is_consumed(self, test_engine, in_flight):
        client = BlockingClient()
        client.release_update.set()
        async with _Commit(test_engine, client) as commit:
            with pytest.raises(HTTPException) as refused:
                await commit.task
            assert refused.value.status_code == 409
            assert "compensation is still writing" in str(refused.value.detail)
            assert client.calls == []
            session = commit.factory()
            try:
                assert session.query(ChannelPipelineExecution).count() == 0
            finally:
                session.close()
            # The plan was not consumed, so the caller can retry the same one.
            assert commit.plan.plan_id in commit.store._plans

    @pytest.mark.asyncio
    async def test_refused_under_the_lock_when_compensation_starts_while_waiting(
        self, test_engine,
    ):
        """A commit that passed the early check and was waiting for the lock
        rechecks once it holds it."""
        client = BlockingClient()
        client.release_update.set()
        release = asyncio.Event()
        task = None
        await router._MCP_PLANNED_RUN_LOCK.acquire()
        try:
            async with _Commit(test_engine, client) as commit:
                await asyncio.sleep(0.05)  # consumed, now waiting for the lock
                task = asyncio.ensure_future(release.wait())
                pipeline_write_plan._COMPENSATION_TASKS.add(task)
                task.add_done_callback(pipeline_write_plan._COMPENSATION_TASKS.discard)
                router._MCP_PLANNED_RUN_LOCK.release()
                with pytest.raises(HTTPException) as refused:
                    await commit.task
        finally:
            release.set()
            if task is not None:
                await task
            if router._MCP_PLANNED_RUN_LOCK.locked():
                router._MCP_PLANNED_RUN_LOCK.release()

        assert refused.value.status_code == 409
        assert client.calls == []


class TestTheTimeoutNoLongerCancelsIt:

    @pytest.mark.parametrize("mount", MOUNTS)
    def test_run_commit_is_exempt(self, mount):
        import main

        assert main._is_timeout_exempt("POST", f"{mount}/run/commit")

    @pytest.mark.parametrize("method, path", [
        ("GET", "/api/channel-pipeline/run/commit"),
        ("POST", "/api/channel-pipeline/run"),
        ("POST", "/api/channel-pipeline/run/commit/extra"),
        ("POST", "/api/channel-pipeline/run/commitx"),
        ("POST", "/api/channel-pipeline/rules/1/run/commit"),
        ("POST", "/api/other/run/commit"),
    ])
    def test_neighbours_stay_on_the_budget(self, method, path):
        import main

        assert not main._is_timeout_exempt(method, path)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_slow_commit_is_not_cut_off(self, async_client, monkeypatch, mount):
        import main

        monkeypatch.setattr(main, "_REQUEST_TIMEOUT_SECONDS", BUDGET)
        payload = _payload()
        fresh_store = store.MutationPlanStore()
        plan = fresh_store.create(
            "channel_pipeline", payload,
            canonical_hash(router._canonical_pipeline_decision(payload)),
        )

        async def slow_engine():
            await asyncio.sleep(BUDGET * 3)
            raise HTTPException(status_code=418, detail="reached the handler's end")

        with patch.object(store, "mutation_plan_store", fresh_store), \
             patch.object(router, "_ensure_engine", slow_engine):
            response = await async_client.post(f"{mount}/run/commit", json={
                "plan_id": plan.plan_id, "plan_hash": plan.payload_hash, "phase": "execute",
            })

        # 418 is the handler's own answer after three budgets; a cut-off
        # request would have been a 504. The control (another pipeline route
        # still gets a 504) is in test_hjtln24_rollback_timeout_exempt.py.
        assert response.status_code == 418, response.text
