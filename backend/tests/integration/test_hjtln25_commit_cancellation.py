"""A cancelled ``POST /run/commit`` does not leave its run 'running'
(bead enhancedchannelmanager-hjtln.25, path 1).

The commit handler creates the execution row, then replays the planned
writes. It marked the row failed only for ``PartialReplayError`` and a
drifted read set. When the request was cancelled part-way (the 30-second
request timeout, or a client disconnect), nothing marked it, and because a
running run cannot be rolled back (bead hjtln.22), the run could not be
reverted until the next restart.

Two changes, both tested here:

* ``POST /run/commit`` on both mounts is exempt from the request timeout, by
  the same ``_TIMEOUT_EXEMPT_ROUTES`` mechanism as the revert routes (bead
  hjtln.24). The timeout no longer cancels it.
* Any other cancellation (a client disconnect) still ends with the row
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
