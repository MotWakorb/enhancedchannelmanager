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
from unittest.mock import AsyncMock, patch

import httpx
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


def _http_error(status, method="PATCH", path=f"/api/channels/channels/{CHANNEL}/"):
    """The error the real client raises: ``raise_for_status`` on a 4xx/5xx."""
    request = httpx.Request(method, f"http://dispatcharr.test{path}")
    return httpx.HTTPStatusError(
        f"{status} error", request=request, response=httpx.Response(status, request=request),
    )


class FakeDispatcharr:
    def __init__(self, channels, existing_streams):
        self.channels = {cid: list(streams) for cid, streams in channels.items()}
        self.existing_streams = set(existing_streams)
        self.update_channel = AsyncMock(side_effect=self._update)
        self.get_channel = AsyncMock(side_effect=self._get)
        self.get_streams_by_ids = AsyncMock(side_effect=self._by_ids)
        self.delete_channel = AsyncMock(side_effect=self._delete)
        self.delete_channel_group = AsyncMock()
        # The one-row channel-list read a rollback makes before it trusts a
        # 404 (beads hjtln.36 and hjtln.39): this Dispatcharr is reachable.
        self.get_channels = AsyncMock(side_effect=self._list)

    async def _list(self, page=1, page_size=100, **_):
        ids = sorted(self.channels)[:page_size]
        return {
            "count": len(self.channels), "next": None, "previous": None,
            "results": [{"id": cid} for cid in ids],
        }

    async def _delete(self, cid):
        self.channels.pop(cid, None)

    async def _get(self, cid):
        if cid not in self.channels:
            raise _http_error(404, "GET", f"/api/channels/channels/{cid}/")
        return {"id": cid, "name": f"ch-{cid}", "streams": list(self.channels[cid])}

    async def _update(self, cid, payload):
        if cid not in self.channels:
            # Dispatcharr 404s a write to an unknown or deleted channel.
            raise _http_error(404, "PATCH", f"/api/channels/channels/{cid}/")
        missing = [s for s in payload.get("streams", []) if s not in self.existing_streams]
        if missing:
            # Dispatcharr rejects the whole PATCH on an unknown stream pk.
            raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
        self.channels[cid] = list(payload["streams"])

    async def _by_ids(self, ids):
        return [{"id": s, "name": f"s{s}"} for s in ids if s in self.existing_streams]


def _commit_planned_run(db, writes, before_streams, modified_entities, created_entities=()):
    """Record a committed planned run with no snapshot, journaled as
    /run/commit journals it."""
    session = db()
    try:
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        )
        execution.set_created_entities(list(created_entities))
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
        place is unknown: it goes back at the end (a trade-off)."""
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


class TestReviewFindings:
    """Data-integrity review of hjtln.9 (REQUEST CHANGES, F1/F2/F4/F6)."""

    @pytest.mark.asyncio
    async def test_f1_every_journal_page_is_read(self, db):
        """1001 merge rows overflow one 1000-row page; get_entries pages
        newest first, so page 1 alone drops the oldest row: the merge that
        added 5000, which a later write then removed. Read alone, the remove
        row looks like a removal of a pre-run stream and 5000 is put back."""
        added = list(range(5000, 6001))  # 1001 streams
        execution_id = _commit_planned_run(
            db, writes=[[1] + added, [1] + added[1:]], before_streams=[1],
            modified_entities=_merge_entity([1]),
        )
        client = FakeDispatcharr({CHANNEL: [1] + added[1:]}, existing_streams=set([1] + added))

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [1]
        assert result["streams_not_restored"] == []

    @pytest.mark.asyncio
    async def test_f1_a_journal_that_cannot_be_read_in_full_refuses(self, db):
        """A page that comes back short of ``count`` leaves the set unknown."""
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        real = journal.get_entries

        def short(*args, **kwargs):
            page = real(*args, **kwargs)
            return {**page, "count": page["count"] + 1}

        with patch.object(journal, "get_entries", side_effect=short):
            result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert "journal" in result["error"].lower()
        client.update_channel.assert_not_awaited()
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_f2_an_unreadable_journal_refuses_before_any_write(self, db):
        """Trade-off: refuse, leaving the run re-runnable,
        rather than mark it rolled back with its removals unknown."""
        execution_id = _commit_planned_run(
            db, writes=[[10, 30]], before_streams=[10, 20, 30],
            modified_entities=[{"type": "stream", "id": 20, "name": "s20",
                                "previous": {"streams": [10, 20, 30]}}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 30]}, existing_streams={10, 20, 30})
        real = journal.get_entries

        def flaky(*args, **kwargs):
            if kwargs.get("action_type") == "remove_stream":
                raise RuntimeError("db locked")
            return real(*args, **kwargs)

        with patch.object(journal, "get_entries", side_effect=flaky):
            result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert "journal" in result["error"].lower()
        client.update_channel.assert_not_awaited()
        client.delete_channel.assert_not_awaited()
        assert _status(db, execution_id) == "completed"

        # Once the journal reads again, the same rollback succeeds.
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert result["success"] is True
        assert client.channels[CHANNEL] == [10, 20, 30]

    @pytest.mark.asyncio
    async def test_f4_merge_remove_merge_of_one_new_stream_is_undone(self, db):
        """Stream 11 was not on the channel before the run; the run added it,
        removed it, and added it again. Net: added, so rollback removes it.
        Replayed out of write order (newest-first query order) the add and
        the remove cancel and 11 is left on the channel."""
        execution_id = _commit_planned_run(
            db, writes=[[10, 11], [10], [10, 11]], before_streams=[10],
            modified_entities=_merge_entity([10]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 11]}, existing_streams={10, 11})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10]

    @pytest.mark.asyncio
    async def test_f6_a_channel_the_rollback_deleted_is_not_reported(self, db):
        """The run created channel 3 and later detached a stream from it.
        The rollback deletes the channel, so there is nothing to put back
        and no restore_failed to report."""
        execution_id = _commit_planned_run(
            db, writes=[[10]], before_streams=[10, 15],
            modified_entities=_merge_entity([10, 15]),
            created_entities=[{"type": "channel", "id": CHANNEL, "name": f"ch-{CHANNEL}"}],
        )
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10, 15})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        client.delete_channel.assert_awaited_once_with(CHANNEL)
        assert result["streams_not_restored"] == []
        client.get_streams_by_ids.assert_not_awaited()


def test_the_remove_row_records_the_order_it_removed_from():
    plan = PipelineWritePlan(
        writes=[PlannedWrite("update_channel", [CHANNEL, {"streams": [30, 10]}], {})],
        channel_preconditions={str(CHANNEL): {"id": CHANNEL, "streams": [30, 20, 10]}},
    )
    rows = [r for r in journal_entries_for_plan(plan, {}, 1) if r["action_type"] == "remove_stream"]
    assert [r["before_value"] for r in rows] == [{"stream_id": 20, "stream_ids": [30, 20, 10]}]
