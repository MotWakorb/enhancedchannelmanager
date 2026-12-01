"""Rolling back a planned run puts back the streams it removed
(bead enhancedchannelmanager-hjtln.9).

A prepare/commit run journals each stream it detaches from a channel as a
``remove_stream`` row (``services.pipeline_write_plan.journal_entries_for_plan``),
but the journal-driven rollback read only ``merge_stream`` rows. Rolling such
a run back (once its pre-run snapshot is gone, e.g. pruned by retention) took
off the streams it had added and never put back the ones it had removed, then
marked the run rolled back. A run that only removed streams restored nothing.

These tests go through the real ``rollback_execution`` with the journal rows
written by the real ``journal_entries_for_plan`` / ``journal.log_entries`` into
the test database. Only Dispatcharr is faked.
"""
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import sessionmaker

import database
import journal
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution
from services.pipeline_write_plan import (
    PipelineWritePlan, PlannedWrite, journal_entries_for_plan,
)

CHANNEL = 3


@pytest.fixture
def db(test_engine, monkeypatch):
    factory = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "_SessionLocal", factory)
    return factory


class FakeDispatcharr:
    def __init__(self, channels, existing_streams):
        self.channels = {cid: list(streams) for cid, streams in channels.items()}
        self.existing_streams = set(existing_streams)
        self.update_channel = AsyncMock(side_effect=self._update)
        self.get_channel = AsyncMock(side_effect=self._get)
        self.get_streams_by_ids = AsyncMock(side_effect=self._by_ids)
        self.delete_channel = AsyncMock()
        self.delete_channel_group = AsyncMock()

    async def _get(self, cid):
        return {"id": cid, "name": f"ch-{cid}", "streams": list(self.channels[cid])}

    async def _update(self, cid, payload):
        missing = [s for s in payload.get("streams", []) if s not in self.existing_streams]
        if missing:
            # Dispatcharr rejects the whole PATCH on an unknown stream pk.
            raise RuntimeError(f'400 {{"streams": ["Invalid pk \\"{missing[0]}\\""]}}')
        self.channels[cid] = list(payload["streams"])

    async def _by_ids(self, ids):
        return [{"id": s, "name": f"s{s}"} for s in ids if s in self.existing_streams]


def _commit_planned_run(db, writes, before_streams, modified_entities):
    """Record a committed planned run with no snapshot, journaled as
    /run/commit journals it."""
    session = db()
    try:
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        )
        execution.set_created_entities([])
        execution.set_modified_entities(modified_entities)
        session.add(execution)
        session.commit()
        execution_id = execution.id
    finally:
        session.close()

    plan = PipelineWritePlan(
        writes=[PlannedWrite("update_channel", [CHANNEL, {"streams": w}], {}) for w in writes],
        channel_preconditions={str(CHANNEL): {
            "id": CHANNEL, "name": f"ch-{CHANNEL}", "streams": before_streams,
        }},
    )
    assert journal.log_entries(journal_entries_for_plan(plan, {}, execution_id))
    return execution_id


def _merge_entity(previous):
    return [{"type": "channel", "id": CHANNEL, "name": f"ch-{CHANNEL}",
             "previous": {"streams": previous}}]


def _status(db, execution_id):
    session = db()
    try:
        return session.get(ChannelPipelineExecution, execution_id).status
    finally:
        session.close()


class TestRollbackReaddsRemovedStreams:

    @pytest.mark.asyncio
    async def test_a_run_that_swapped_a_stream_gets_the_removed_one_back_in_place(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 30, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        # 50 was added by somebody else after the run and must survive.
        client = FakeDispatcharr({CHANNEL: [10, 30, 40, 50]}, existing_streams={10, 20, 30, 40, 50})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10, 20, 30, 50]
        assert result["streams_not_restored"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_run_that_only_removed_streams_puts_them_back(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 30]], before_streams=[10, 20, 25, 30],
            modified_entities=[
                {"type": "stream", "id": 20, "name": "s20", "previous": {"streams": [10, 20, 25, 30]}},
                {"type": "stream", "id": 25, "name": "s25", "previous": {"streams": [10, 20, 25, 30]}},
            ],
        )
        client = FakeDispatcharr({CHANNEL: [10, 30]}, existing_streams={10, 20, 25, 30})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10, 20, 25, 30]
        assert result["entities_restored"] == 1

    @pytest.mark.asyncio
    async def test_a_removed_first_stream_goes_back_first(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 30, 40]], before_streams=[20, 10, 30],
            modified_entities=_merge_entity([20, 10, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 30, 40]}, existing_streams={10, 20, 30, 40})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [20, 10, 30]

    @pytest.mark.asyncio
    async def test_a_stream_deleted_upstream_is_reported_not_fatal(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        # Stream 30 was deleted from Dispatcharr after the run.
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10, 20]
        assert result["streams_not_restored"] == [{
            "channelId": CHANNEL, "channelName": f"ch-{CHANNEL}",
            "streamId": 30, "reason": "stream_deleted",
        }]
        client.get_streams_by_ids.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_stream_the_run_added_then_removed_is_not_added(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 11, 12], [10, 12]], before_streams=[10],
            modified_entities=_merge_entity([10]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 12]}, existing_streams={10, 11, 12})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [10]

    @pytest.mark.asyncio
    async def test_a_stream_the_run_removed_then_added_back_is_kept(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10], [10, 11, 12]], before_streams=[10, 11],
            modified_entities=_merge_entity([10, 11]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 11, 12]}, existing_streams={10, 11, 12})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [10, 11]

    @pytest.mark.asyncio
    async def test_a_row_journaled_before_the_order_was_recorded_is_appended(self, db):
        """Rows written before this fix carry only the removed id, so its
        place is unknown: it goes back at the end (DEFAULTED)."""
        execution_id = _commit_planned_run(
            db, writes=[[10, 30, 40]], before_streams=[10, 30],
            modified_entities=_merge_entity([10, 30]),
        )
        assert journal.log_entries([{
            "category": "auto_creation", "action_type": "remove_stream",
            "entity_id": CHANNEL, "entity_name": f"ch-{CHANNEL}",
            "description": "legacy row", "before_value": {"stream_id": 20},
            "after_value": {"stream_ids": [10, 30, 40]}, "user_initiated": False,
            "mutation_source": "auto_creation", "batch_id": str(execution_id),
        }])
        client = FakeDispatcharr({CHANNEL: [10, 30, 40]}, existing_streams={10, 20, 30, 40})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [10, 30, 20]


def test_the_remove_row_records_the_order_it_removed_from():
    plan = PipelineWritePlan(
        writes=[PlannedWrite("update_channel", [CHANNEL, {"streams": [30, 10]}], {})],
        channel_preconditions={str(CHANNEL): {"id": CHANNEL, "streams": [30, 20, 10]}},
    )
    rows = [r for r in journal_entries_for_plan(plan, {}, 1) if r["action_type"] == "remove_stream"]
    assert [r["before_value"] for r in rows] == [{"stream_id": 20, "stream_ids": [30, 20, 10]}]
