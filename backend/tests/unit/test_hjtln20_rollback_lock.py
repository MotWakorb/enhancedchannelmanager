"""One rollback per execution at a time (bead enhancedchannelmanager-hjtln.20).

Each rollback attempt reads the run's ``modified_entities`` when it starts
and, on the no-snapshot path, saves them back with a ``number_restored`` mark
on every number record whose restore landed (bead hjtln.17). Nothing stopped
two rollbacks of the same run from overlapping: the later commit replaced the
earlier attempt's marks with its own stale copy, and both attempts wrote
channel numbers to Dispatcharr at the same time.

A rollback or snapshot restore now claims its execution first. A second
attempt on the same execution, while the first is still running, is refused
before it reads anything or writes to Dispatcharr; the routes answer it with
HTTP 409. Since bead hjtln.26, a revert of a different execution is refused
too, with its own 409.

These tests go through the real ``rollback_execution`` and
``restore_snapshot`` against the test database. Only Dispatcharr is faked,
and an ``asyncio.Event`` holds the first attempt mid-flight.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import channel_pipeline_engine
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, NumberedDispatcharr, _record_run,
)

#: How long a test waits for an attempt to reach or leave its hold point.
WAIT = 5


def _number_record(cid, previous, written):
    return {"type": "channel", "id": cid, "name": f"ch-{cid}",
            "previous": {"channel_number": previous},
            "written": {"channel_number": written}}


class Gate:
    """Holds each call that reaches it until the test releases that call."""

    def __init__(self, holds=1):
        self.reached = [asyncio.Event() for _ in range(holds)]
        self.release = [asyncio.Event() for _ in range(holds)]
        self.calls = 0

    async def hold(self):
        index = self.calls
        self.calls += 1
        if index < len(self.reached):
            self.reached[index].set()
            await self.release[index].wait()


def _gated(method, gate, when=lambda *args: True):
    """Wrap a fake Dispatcharr method so matching calls wait at ``gate``."""

    async def wrapper(*args):
        if when(*args):
            await gate.hold()
        return await method(*args)

    return wrapper


def _writes(client):
    """Every Dispatcharr write the fake has been asked to make so far."""
    return (
        client.update_channel.await_count
        + client.delete_channel.await_count
        + client.delete_channel_group.await_count
    )


async def _reached_or_done(event, task):
    """Wait until ``event`` is set or ``task`` finishes, whichever is first."""
    waiter = asyncio.create_task(event.wait())
    try:
        await asyncio.wait({waiter, task}, timeout=WAIT, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()


def _stored_marks(db, execution_id):
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return {
            entity["id"]: bool(entity.get("number_restored"))
            for entity in json.loads(execution.modified_entities)
        }
    finally:
        session.close()


def _renumbered_run(db):
    """Channel 7 numbered 50 -> 2001 and a channel 900 the run created."""
    return _record_run(
        db,
        created=[{"type": "channel", "id": 900, "name": "New Sports"}],
        modified=[_number_record(7, 50, 2001)],
    )


class TestASecondRollbackOfTheSameRunIsRefused:

    @pytest.mark.asyncio
    async def test_the_second_attempt_is_refused_and_writes_nothing(self, db):
        execution_id = _renumbered_run(db)
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        gate = Gate()
        client.delete_channel.side_effect = _gated(client._delete, gate)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.rollback_execution(execution_id))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)
        writes_before = _writes(client)

        second = await asyncio.wait_for(engine.rollback_execution(execution_id), WAIT)

        assert second["success"] is False
        assert second["rollback_in_progress"] is True
        assert "already in progress" in second["error"]
        assert _writes(client) == writes_before
        assert client.numbers[7] == 2001

        gate.release[0].set()
        result = await asyncio.wait_for(first, WAIT)

        assert result["success"] is True
        assert client.numbers[7] == 50
        assert 900 not in client.channels
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_restore_and_a_rollback_of_the_same_run_do_not_overlap(self, db):
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        gate = Gate()
        client.update_channel.side_effect = _gated(client._update, gate)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.restore_snapshot(execution_id))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)
        writes_before = _writes(client)

        rollback = await asyncio.wait_for(
            engine.rollback_execution(execution_id, confirm=True), WAIT,
        )
        restore = await asyncio.wait_for(engine.restore_snapshot(execution_id), WAIT)

        assert rollback["rollback_in_progress"] is True
        assert restore["rollback_in_progress"] is True
        assert _writes(client) == writes_before

        gate.release[0].set()
        assert (await asyncio.wait_for(first, WAIT))["success"] is True
        assert client.channels[CHANNEL] == [10, 20]

    @pytest.mark.asyncio
    async def test_a_confirmed_rollback_of_a_snapshot_run_is_not_refused_by_itself(self, db):
        # rollback_execution hands a snapshot run to restore_snapshot, which
        # must not see the rollback's own claim as a second attempt.
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id, confirm=True)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10, 20]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_restore_of_a_cleanup_run_is_not_refused_by_itself(self, db, monkeypatch):
        # restore_snapshot hands an event_sync cleanup run to the rollback,
        # which must not see the restore's own claim as a second attempt.
        import services.event_sync_cleanup as cleanup

        execution_id = _record_run(
            db, modified=[{"type": "channel", "id": CHANNEL, "previous": {"streams": [10]}}],
        )
        session = db()
        try:
            execution = session.get(ChannelPipelineExecution, execution_id)
            execution.set_event_sync_summary([{"cleanup": {"decisions": []}}])
            session.commit()
        finally:
            session.close()
        rollback_batch = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(cleanup, "rollback_batch", rollback_batch)

        result = await ChannelPipelineEngine(FakeDispatcharr({}, set())).restore_snapshot(execution_id)

        assert result["success"] is True
        rollback_batch.assert_awaited_once()
        assert _status(db, execution_id) == "rolled_back"


class TestSimultaneousStarts:
    """Both attempts start in the same event-loop turn (review DI20-1).

    The overlap tests above start the second attempt only after the first is
    parked, so they cannot tell an atomic claim from a check and an add with
    an ``await`` between them. Here ``gather`` starts both before either
    reaches Dispatcharr, and each fake write really suspends, so the first
    attempt cannot finish before the second one starts.
    """

    @staticmethod
    def _suspending_client():
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        deletes, updates = client._delete, client._update

        async def delete(cid):
            await asyncio.sleep(0)
            return await deletes(cid)

        async def update(cid, payload):
            await asyncio.sleep(0)
            return await updates(cid, payload)

        client.delete_channel.side_effect = delete
        client.update_channel.side_effect = update
        return client

    @pytest.mark.asyncio
    async def test_two_rollbacks_started_together_one_is_refused(self, db):
        execution_id = _renumbered_run(db)
        client = self._suspending_client()
        engine = ChannelPipelineEngine(client)

        results = await asyncio.wait_for(asyncio.gather(
            engine.rollback_execution(execution_id),
            engine.rollback_execution(execution_id),
        ), WAIT)

        refused = [r for r in results if r.get("rollback_in_progress")]
        assert len(refused) == 1
        assert [r["success"] for r in results if r not in refused] == [True]
        # One attempt's writes only: delete 900 once, restore 7's number once.
        assert client.delete_channel.await_count == 1
        assert client.update_channel.await_count == 1
        assert client.numbers[7] == 50
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_two_restores_started_together_one_is_refused(self, db):
        execution_id = _record_run(
            db,
            created=[{"type": "channel", "id": 900, "name": "New Sports"}],
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40], 900: []}, existing_streams={10, 20, 40})
        deletes, updates = client._delete, client._update

        async def delete(cid):
            await asyncio.sleep(0)
            return await deletes(cid)

        async def update(cid, payload):
            await asyncio.sleep(0)
            return await updates(cid, payload)

        client.delete_channel.side_effect = delete
        client.update_channel.side_effect = update
        engine = ChannelPipelineEngine(client)

        results = await asyncio.wait_for(asyncio.gather(
            engine.restore_snapshot(execution_id),
            engine.restore_snapshot(execution_id),
        ), WAIT)

        refused = [r for r in results if r.get("rollback_in_progress")]
        assert len(refused) == 1
        assert client.delete_channel.await_count == 1
        assert client.update_channel.await_count == 1
        assert client.channels == {CHANNEL: [10, 20]}
        assert _status(db, execution_id) == "rolled_back"


class TestTheFirstAttemptsMarksSurvive:

    @pytest.mark.asyncio
    async def test_an_overlapping_attempt_does_not_overwrite_the_number_restored_marks(self, db):
        # Both attempts end incomplete (channel 900 will not delete), so both
        # save their marks. Attempt 1 restores 8 and 7; its write to 9 fails.
        # Without the claim, attempt 2 reads the run before attempt 1 saves,
        # restores 9, finds 8 and 7 already moved, and saves last: its copy
        # has no marks for 8 and 7.
        execution_id = _record_run(
            db,
            created=[{"type": "channel", "id": 900, "name": "New Sports"}],
            modified=[_number_record(7, 50, 2001), _number_record(8, 60, 2002),
                      _number_record(9, 70, 2003)],
        )
        client = NumberedDispatcharr({7: [], 8: [], 9: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001, 8: 2002, 9: 2003})

        async def delete_fails(cid):
            raise BAD_GATEWAY

        client.delete_channel.side_effect = delete_fails
        nine_writes = {"count": 0}

        async def update(cid, payload):
            if cid == 9:
                nine_writes["count"] += 1
                if nine_writes["count"] == 1:
                    raise BAD_GATEWAY
            return await NumberedDispatcharr._update(client, cid, payload)

        client.update_channel.side_effect = update
        gate = Gate(holds=2)
        client.get_channel.side_effect = _gated(client._get, gate, when=lambda cid: cid == 7)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.rollback_execution(execution_id))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)
        second = asyncio.create_task(engine.rollback_execution(execution_id))
        await _reached_or_done(gate.reached[1], second)

        gate.release[0].set()
        first_result = await asyncio.wait_for(first, WAIT)
        gate.release[1].set()
        await asyncio.wait_for(second, WAIT)

        assert first_result["retryable"] is True
        assert client.numbers[7] == 50
        assert client.numbers[8] == 60
        assert _stored_marks(db, execution_id) == {7: True, 8: True, 9: False}


class TestARollbackOfAnotherRunWaits:
    """Contract changed by bead hjtln.26 (pipeline-wide mutex): reverts of
    different executions used to run side by side; now the second is refused
    with its own 409 and retried after the first finishes."""

    @pytest.mark.asyncio
    async def test_a_rollback_of_another_run_is_refused_while_the_first_is_held(self, db):
        held_run = _renumbered_run(db)
        other_run = _record_run(db, modified=[_number_record(8, 60, 2002)])
        client = NumberedDispatcharr({7: [], 8: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001, 8: 2002})
        gate = Gate()
        client.delete_channel.side_effect = _gated(client._delete, gate)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.rollback_execution(held_run))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)

        other = await asyncio.wait_for(engine.rollback_execution(other_run), WAIT)

        assert other["success"] is False
        assert other["other_revert_in_progress"] is True
        assert client.numbers[8] == 2002
        assert _status(db, other_run) == "completed"
        assert not first.done()

        gate.release[0].set()
        assert (await asyncio.wait_for(first, WAIT))["success"] is True
        retry = await asyncio.wait_for(engine.rollback_execution(other_run), WAIT)
        assert retry["success"] is True
        assert client.numbers[8] == 60


class TestTheClaimIsReleased:

    @pytest.mark.asyncio
    async def test_a_cancelled_rollback_releases_the_run_for_a_retry(self, db):
        execution_id = _renumbered_run(db)
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        gate = Gate()
        client.delete_channel.side_effect = _gated(client._delete, gate)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.rollback_execution(execution_id))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        retry = await asyncio.wait_for(engine.rollback_execution(execution_id), WAIT)

        assert retry["success"] is True
        assert client.numbers[7] == 50
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_rollback_that_raises_releases_the_run_for_a_retry(self, db, monkeypatch):
        execution_id = _renumbered_run(db)
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        engine = ChannelPipelineEngine(client)
        real_get_session = channel_pipeline_engine.get_session
        calls = {"count": 0}

        def get_session_fails_once():
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("database is locked")
            return real_get_session()

        monkeypatch.setattr(channel_pipeline_engine, "get_session", get_session_fails_once)

        with pytest.raises(RuntimeError):
            await engine.rollback_execution(execution_id)

        retry = await asyncio.wait_for(engine.rollback_execution(execution_id), WAIT)

        assert retry["success"] is True
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_no_claim_is_left_behind(self, db):
        execution_id = _renumbered_run(db)
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        gate = Gate()
        client.delete_channel.side_effect = _gated(client._delete, gate)
        engine = ChannelPipelineEngine(client)

        first = asyncio.create_task(engine.rollback_execution(execution_id))
        await asyncio.wait_for(gate.reached[0].wait(), WAIT)
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == {execution_id}

        refused = await engine.rollback_execution(execution_id)
        assert refused["rollback_in_progress"] is True
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == {execution_id}

        gate.release[0].set()
        await asyncio.wait_for(first, WAIT)
        missing = await engine.rollback_execution(execution_id + 1000)

        assert missing == {"success": False, "error": "Execution not found"}
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()


class TestTheRoutesAnswer409:

    @pytest.mark.asyncio
    async def test_a_second_rollback_request_gets_409_and_writes_nothing(
        self, async_client, test_engine,
    ):
        from sqlalchemy.orm import sessionmaker

        factory = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
        execution_id = _renumbered_run(factory)
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        gate = Gate()
        client.delete_channel.side_effect = _gated(client._delete, gate)
        engine = ChannelPipelineEngine(client)
        url = f"/api/channel-pipeline/executions/{execution_id}/rollback"

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal"):
            first = asyncio.create_task(async_client.post(url))
            await asyncio.wait_for(gate.reached[0].wait(), WAIT)
            writes_before = _writes(client)

            second = await asyncio.wait_for(async_client.post(url), WAIT)

            assert second.status_code == 409
            assert "already in progress" in second.json()["detail"]
            assert _writes(client) == writes_before

            gate.release[0].set()
            response = await asyncio.wait_for(first, WAIT)

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert client.numbers[7] == 50

    @pytest.mark.asyncio
    async def test_a_restore_snapshot_request_during_a_rollback_gets_409(self, async_client):
        mock_engine = AsyncMock()
        mock_engine.restore_snapshot.return_value = {
            "success": False,
            "rollback_in_progress": True,
            "error": "A rollback of execution 1 is already in progress.",
        }
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=mock_engine), \
             patch("routers.channel_pipeline.journal", MagicMock()) as journal:
            response = await async_client.post(
                "/api/channel-pipeline/executions/1/restore-snapshot?confirm=true"
            )

        assert response.status_code == 409
        assert "already in progress" in response.json()["detail"]
        journal.log_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_rollback_request_during_a_rollback_is_not_journaled(self, async_client):
        mock_engine = AsyncMock()
        mock_engine.rollback_execution.return_value = {
            "success": False,
            "rollback_in_progress": True,
            "error": "A rollback of execution 1 is already in progress.",
        }
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=mock_engine), \
             patch("routers.channel_pipeline.journal", MagicMock()) as journal:
            response = await async_client.post("/api/channel-pipeline/executions/1/rollback")

        assert response.status_code == 409
        assert "already in progress" in response.json()["detail"]
        journal.log_entry.assert_not_called()
