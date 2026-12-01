"""No rollback or snapshot restore of a run that is still running
(bead enhancedchannelmanager-hjtln.22).

``rollback_execution`` and ``restore_snapshot`` accepted an execution whose
status was still ``running``. The revert then overlapped the run it was
reverting: it read the run's entities while the run was still working, and
both wrote channels to Dispatcharr at the same time. When the run finished,
its finalization overwrote the ``rolled_back`` status with ``completed``.

A revert now goes ahead only once the run has a terminal status. While the
run is ``running`` (or ``pending``) it is refused before any Dispatcharr
read or write, and the routes answer HTTP 409.

A run that died without finalizing does not stay un-revertable: at startup,
task_engine's crash reconciliation (``_abandon_orphaned_auto_creation_executions``)
moves every row left ``running`` to the terminal ``abandoned``, and an
abandoned run can be rolled back.

These tests go through the real ``rollback_execution`` and
``restore_snapshot`` against the test database. Only Dispatcharr is faked.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import _record_run

#: The statuses ChannelPipelineExecution documents as terminal (models.py).
TERMINAL = ["completed", "completed_with_errors", "failed", "capped", "abandoned"]
#: The statuses it documents as transient: the run has not finished.
TRANSIENT = ["running", "pending"]


def _set_status(db, execution_id, status):
    session = db()
    try:
        session.get(ChannelPipelineExecution, execution_id).status = status
        session.commit()
    finally:
        session.close()


def _entities(db, execution_id):
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return execution.created_entities, execution.modified_entities
    finally:
        session.close()


def _writes(client):
    return (
        client.update_channel.await_count
        + client.delete_channel.await_count
        + client.delete_channel_group.await_count
    )


def _dispatcharr_calls(client):
    return _writes(client) + client.get_channel.await_count + client.get_streams_by_ids.await_count


def _legacy_run(db, status):
    """A run with no snapshot: it created channel 900 and merged stream 40
    into channel 3."""
    execution_id = _record_run(
        db,
        created=[{"type": "channel", "id": 900, "name": "New Sports"}],
        modified=[{"type": "channel", "id": CHANNEL, "name": "ch-3",
                   "previous": {"streams": [10]}}],
    )
    _set_status(db, execution_id, status)
    return execution_id


def _snapshot_run(db, status):
    execution_id = _record_run(
        db,
        created=[{"type": "channel", "id": 900, "name": "New Sports"}],
        snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
    )
    _set_status(db, execution_id, status)
    return execution_id


def _client():
    return FakeDispatcharr({CHANNEL: [10, 40], 900: []}, existing_streams={10, 20, 40})


class TestARunStillRunningIsNotReverted:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", TRANSIENT)
    async def test_rollback_is_refused_and_touches_nothing(self, db, status):
        execution_id = _legacy_run(db, status)
        before = _entities(db, execution_id)
        client = _client()

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert result["run_in_progress"] is True
        assert f"execution {execution_id} is still running" in result["error"].lower()
        # Not the hjtln.20 "another rollback" refusal.
        assert "rollback_in_progress" not in result
        assert "already in progress" not in result["error"]
        assert _dispatcharr_calls(client) == 0
        assert client.channels == {CHANNEL: [10, 40], 900: []}
        assert _status(db, execution_id) == status
        assert _entities(db, execution_id) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", TRANSIENT)
    async def test_snapshot_restore_is_refused_and_touches_nothing(self, db, status):
        execution_id = _snapshot_run(db, status)
        client = _client()

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["run_in_progress"] is True
        assert f"execution {execution_id} is still running" in result["error"].lower()
        assert _dispatcharr_calls(client) == 0
        assert client.channels == {CHANNEL: [10, 40], 900: []}
        assert _status(db, execution_id) == status

    @pytest.mark.asyncio
    async def test_a_confirmed_rollback_of_a_snapshot_run_is_refused(self, db):
        execution_id = _snapshot_run(db, "running")
        client = _client()

        result = await ChannelPipelineEngine(client).rollback_execution(
            execution_id, confirm=True,
        )

        assert result["run_in_progress"] is True
        assert _dispatcharr_calls(client) == 0
        assert _status(db, execution_id) == "running"

    @pytest.mark.asyncio
    async def test_a_running_event_sync_cleanup_run_is_refused(self, db, monkeypatch):
        import services.event_sync_cleanup as cleanup

        execution_id = _record_run(
            db, modified=[{"type": "channel", "id": CHANNEL, "previous": {"streams": [10]}}],
        )
        session = db()
        try:
            execution = session.get(ChannelPipelineExecution, execution_id)
            execution.set_event_sync_summary([{"cleanup": {"decisions": []}}])
            execution.status = "running"
            session.commit()
        finally:
            session.close()
        rollback_batch = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(cleanup, "rollback_batch", rollback_batch)

        for revert in (
            ChannelPipelineEngine(_client()).rollback_execution,
            ChannelPipelineEngine(_client()).restore_snapshot,
        ):
            result = await revert(execution_id)
            assert result.get("run_in_progress") is True

        rollback_batch.assert_not_awaited()
        assert _status(db, execution_id) == "running"

    @pytest.mark.asyncio
    async def test_the_refusal_leaves_no_revert_claim_behind(self, db):
        execution_id = _legacy_run(db, "running")

        await ChannelPipelineEngine(_client()).rollback_execution(execution_id)
        await ChannelPipelineEngine(_client()).restore_snapshot(execution_id)

        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()


class TestAFinishedRunIsReverted:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", TERMINAL)
    async def test_rollback_goes_ahead(self, db, status):
        execution_id = _legacy_run(db, status)
        client = _client()

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert 900 not in client.channels
        assert client.channels[CHANNEL] == [10]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", TERMINAL)
    async def test_snapshot_restore_goes_ahead(self, db, status):
        execution_id = _snapshot_run(db, status)
        client = _client()

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert client.channels == {CHANNEL: [10, 20]}
        assert _status(db, execution_id) == "rolled_back"


class TestARunThatDiedIsRevertableAfterRestart:
    """A crash leaves the row ``running``; startup reconciliation abandons it."""

    @pytest.mark.asyncio
    async def test_the_startup_reconciliation_makes_it_revertable(self, db):
        from task_engine import _abandon_orphaned_auto_creation_executions

        execution_id = _legacy_run(db, "running")
        refused = await ChannelPipelineEngine(_client()).rollback_execution(execution_id)
        assert refused["run_in_progress"] is True

        session = db()
        try:
            with patch("config.save_settings"), patch(
                "config.get_settings",
                return_value=MagicMock(auto_creation_run_on_refresh_disabled=False),
            ):
                assert _abandon_orphaned_auto_creation_executions(session=session) == 1
        finally:
            session.close()
        client = _client()

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert 900 not in client.channels
        assert _status(db, execution_id) == "rolled_back"


def _reap(db):
    """Run the startup reconciliation; return (count, save_settings mock)."""
    from task_engine import _abandon_orphaned_auto_creation_executions

    session = db()
    try:
        with patch("config.save_settings") as save, patch(
            "config.get_settings",
            return_value=MagicMock(auto_creation_run_on_refresh_disabled=False),
        ):
            count = _abandon_orphaned_auto_creation_executions(session=session)
        return count, save
    finally:
        session.close()


class TestAPendingRowIsReapedToo:
    """Review DI22-2: ``pending`` is refused like ``running``, so the startup
    reconciliation must also move it to ``abandoned``, or it would be
    un-revertable for good."""

    @pytest.mark.asyncio
    async def test_a_pending_row_is_abandoned_at_startup_and_can_be_rolled_back(self, db):
        execution_id = _legacy_run(db, "pending")

        count, _ = _reap(db)

        assert count == 1
        assert _status(db, execution_id) == "abandoned"
        client = _client()
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert result["success"] is True
        assert 900 not in client.channels
        assert _status(db, execution_id) == "rolled_back"

    def test_a_pending_only_orphan_does_not_trip_the_breaker(self, db):
        # A pending row never started a run, so it is no sign of a crash
        # mid-run (the OOM kill the breaker exists for).
        _legacy_run(db, "pending")

        _, save = _reap(db)

        save.assert_not_called()

    def test_a_running_orphan_still_trips_the_breaker(self, db):
        _legacy_run(db, "pending")
        _legacy_run(db, "running")

        count, save = _reap(db)

        assert count == 2
        save.assert_called_once()
        assert save.call_args.args[0].auto_creation_run_on_refresh_disabled is True

    def test_finished_rows_are_left_alone(self, db):
        ids = {status: _legacy_run(db, status) for status in TERMINAL}

        count, save = _reap(db)

        assert count == 0
        save.assert_not_called()
        assert {status: _status(db, eid) for status, eid in ids.items()} == {
            status: status for status in TERMINAL
        }


class TestTheRoutesAnswer409:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", ["/api/channel-pipeline", "/api/auto-creation"])
    @pytest.mark.parametrize("action", ["rollback?confirm=true", "restore-snapshot?confirm=true"])
    async def test_a_revert_of_a_running_run_gets_409(
        self, async_client, test_engine, mount, action,
    ):
        factory = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
        execution_id = _snapshot_run(factory, "running")
        client = _client()
        engine = ChannelPipelineEngine(client)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()) as journal:
            response = await async_client.post(
                f"{mount}/executions/{execution_id}/{action}"
            )

        assert response.status_code == 409
        assert f"execution {execution_id} is still running" in response.json()["detail"].lower()
        assert _dispatcharr_calls(client) == 0
        journal.log_entry.assert_not_called()
        assert _status(factory, execution_id) == "running"
