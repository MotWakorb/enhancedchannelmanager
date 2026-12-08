"""Journal retention keeps the rows an incomplete rollback's retry reads
(bead enhancedchannelmanager-hjtln.35).

A retry of a Channel Pipeline rollback reads the run's ``merge_stream`` and
``remove_stream`` journal rows (``batch_id`` = the execution id). Without them
it cannot tell which streams the run added or removed, and refuses
(``journal_purged``). Bead hjtln.19 kept a flagged run's saved entities and
snapshot past retention; the journal rows were still deleted after
``journal_days``, and at startup after 30 days.

Now both journal purges (``CleanupTask`` and the startup maintenance) skip
those rows while the run is flagged ``rollback_incomplete`` or a rollback of it
is in flight. Every other row of the run, and every row of an unflagged run,
ages out as before; once the flag clears, the rows age out on the next pass.

These tests go through the real ``CleanupTask``, ``_perform_maintenance`` and
``rollback_execution`` on a real SQLite database. Only Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import update
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
import database
import journal
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, JournalEntry
from tasks.cleanup import CleanupTask
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _commit_planned_run, _merge_entity, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _fail_first,
)

OLD = 120  # days: past the 90-day journal_days default and the 30-day startup purge


def _run(session, *, flagged):
    started = datetime.utcnow() - timedelta(days=OLD)
    execution = ChannelPipelineExecution(
        mode="execute", triggered_by="api", status="completed",
        started_at=started, completed_at=started,
    )
    if flagged:
        execution.mark_rollback_incomplete(streams_not_restored=[{
            "channelId": CHANNEL, "channelName": "ch-3", "streamId": 40,
            "reason": "remove_failed",
        }])
    session.add(execution)
    session.commit()
    return execution.id


def _journal(session, execution_id, action_type, *, batch_id=None, age_days=OLD):
    entry = JournalEntry(
        timestamp=datetime.utcnow() - timedelta(days=age_days),
        category="auto_creation", action_type=action_type, entity_id=CHANNEL,
        entity_name="ch-3", description=action_type,
        before_value='{"stream_ids": [10]}', after_value='{"stream_ids": [10, 40]}',
        user_initiated=False,
        batch_id=str(execution_id) if batch_id is None else batch_id,
    )
    session.add(entry)
    session.commit()
    return entry.id


def _run_with_journal(session, *, flagged):
    """A run past retention with the two rows a retry reads and one it does not."""
    execution_id = _run(session, flagged=flagged)
    rows = {
        action: _journal(session, execution_id, action)
        for action in ("merge_stream", "remove_stream", "update_channel")
    }
    return execution_id, rows


def _surviving(factory):
    session = factory()
    try:
        return {row.id for row in session.query(JournalEntry.id).all()}
    finally:
        session.close()


async def _cleanup(session):
    task = CleanupTask()
    task.vacuum_db = False
    settings = SimpleNamespace(auto_creation_snapshot_days=30, auto_creation_snapshot_max=50)
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=settings):
        return await task.execute()


@pytest.fixture
def factory(test_engine):
    return sessionmaker(bind=test_engine, expire_on_commit=False)


class TestCleanupTaskJournalRetention:

    @pytest.mark.asyncio
    async def test_a_flagged_run_keeps_the_rows_its_retry_reads(self, factory):
        flagged_id, rows = _run_with_journal(factory(), flagged=True)

        result = await _cleanup(factory())

        survivors = _surviving(factory)
        assert rows["merge_stream"] in survivors
        assert rows["remove_stream"] in survivors
        # The retry never reads the run's other rows: they age out.
        assert rows["update_channel"] not in survivors
        assert result.details["deleted"]["journal_entries"] == 1

    @pytest.mark.asyncio
    async def test_an_unflagged_run_loses_its_rows_as_before(self, factory):
        _, rows = _run_with_journal(factory(), flagged=False)
        recent = _journal(factory(), 999, "merge_stream", age_days=1)

        result = await _cleanup(factory())

        survivors = _surviving(factory)
        assert survivors.isdisjoint(rows.values())
        assert recent in survivors
        assert result.details["deleted"]["journal_entries"] == 3

    @pytest.mark.asyncio
    async def test_old_rows_without_a_batch_still_age_out(self, factory):
        _run_with_journal(factory(), flagged=True)
        session = factory()
        loose = JournalEntry(
            timestamp=datetime.utcnow() - timedelta(days=OLD), category="channel",
            action_type="merge_stream", entity_name="x", description="x", batch_id=None,
        )
        session.add(loose)
        session.commit()
        loose_id = loose.id
        session.close()

        await _cleanup(factory())

        assert loose_id not in _surviving(factory)

    @pytest.mark.asyncio
    async def test_the_rows_age_out_once_the_flag_clears(self, factory):
        flagged_id, rows = _run_with_journal(factory(), flagged=True)
        await _cleanup(factory())
        assert rows["merge_stream"] in _surviving(factory)

        session = factory()
        session.get(ChannelPipelineExecution, flagged_id).clear_rollback_incomplete()
        session.commit()
        session.close()

        again = await _cleanup(factory())

        survivors = _surviving(factory)
        assert rows["merge_stream"] not in survivors
        assert rows["remove_stream"] not in survivors
        assert again.details["deleted"]["journal_entries"] == 2

    @pytest.mark.asyncio
    async def test_a_run_being_rolled_back_keeps_its_rows_meanwhile(self, factory):
        # Same race as hjtln.19 review F3: a run past retention whose first
        # rollback is waiting on Dispatcharr is not flagged yet. If the purge
        # took its rows now, the rollback could flag a run whose retry has
        # nothing left to read.
        run_id, rows = _run_with_journal(factory(), flagged=False)

        channel_pipeline_engine._REVERTS_IN_PROGRESS.add(run_id)
        try:
            await _cleanup(factory())
        finally:
            channel_pipeline_engine._REVERTS_IN_PROGRESS.discard(run_id)

        survivors = _surviving(factory)
        assert rows["merge_stream"] in survivors
        assert rows["remove_stream"] in survivors
        assert rows["update_channel"] not in survivors

        await _cleanup(factory())

        assert _surviving(factory).isdisjoint(rows.values())


class TestManualJournalPurge:
    """The Journal tab's Purge Old Entries (``DELETE /api/journal/purge``)."""

    @pytest.mark.asyncio
    async def test_the_purge_route_keeps_a_flagged_runs_retry_rows(self, async_client, test_session):
        _, flagged_rows = _run_with_journal(test_session, flagged=True)
        _, plain_rows = _run_with_journal(test_session, flagged=False)
        before = test_session.query(JournalEntry).count()

        response = await async_client.delete("/api/journal/purge", params={"days": 90})

        assert response.status_code == 200
        test_session.expire_all()
        survivors = {row.id for row in test_session.query(JournalEntry.id).all()}
        assert flagged_rows["merge_stream"] in survivors
        assert flagged_rows["remove_stream"] in survivors
        assert flagged_rows["update_channel"] not in survivors
        assert survivors.isdisjoint(plain_rows.values())
        # The reported count is the rows actually deleted, not the rows
        # past the cutoff.
        assert response.json()["deleted"] == before - len(survivors) == 4

    def test_a_run_being_rolled_back_keeps_its_rows_meanwhile(self, factory):
        run_id, rows = _run_with_journal(factory(), flagged=False)

        channel_pipeline_engine._REVERTS_IN_PROGRESS.add(run_id)
        try:
            with patch("journal.get_session", return_value=factory()):
                deleted = journal.purge_old_entries(days=90)
        finally:
            channel_pipeline_engine._REVERTS_IN_PROGRESS.discard(run_id)

        assert deleted == 1
        survivors = _surviving(factory)
        assert rows["merge_stream"] in survivors
        assert rows["remove_stream"] in survivors
        assert rows["update_channel"] not in survivors


class TestStartupMaintenanceJournalPurge:

    def test_a_flagged_run_keeps_the_rows_its_retry_reads(self, factory, test_engine):
        _, flagged_rows = _run_with_journal(factory(), flagged=True)
        _, plain_rows = _run_with_journal(factory(), flagged=False)

        database._perform_maintenance(test_engine)

        survivors = _surviving(factory)
        assert flagged_rows["merge_stream"] in survivors
        assert flagged_rows["remove_stream"] in survivors
        assert flagged_rows["update_channel"] not in survivors
        assert survivors.isdisjoint(plain_rows.values())


class TestRetryAfterAPurgePass:

    @pytest.mark.asyncio
    async def test_the_retry_finishes_after_both_purges_ran(self, db, test_engine):
        # A real incomplete rollback flags the run; the run and its journal
        # then age past retention; both purges run; the retry still finds
        # the journal and finishes the rollback.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)
        first = await engine.rollback_execution(execution_id)
        assert first["retryable"] is True

        old = datetime.utcnow() - timedelta(days=OLD)
        session = db()
        session.execute(update(JournalEntry).values(timestamp=old))
        session.execute(
            update(ChannelPipelineExecution)
            .where(ChannelPipelineExecution.id == execution_id)
            .values(started_at=old, completed_at=old)
        )
        session.commit()
        session.close()

        await _cleanup(db())
        database._perform_maintenance(test_engine)

        retry = await engine.rollback_execution(execution_id)

        assert retry["success"] is True, retry
        assert "journal_purged" not in retry
        assert _status(db, execution_id) == "rolled_back"
        assert client.channels[CHANNEL] == [10, 20, 30]
        session = db()
        try:
            assert session.get(ChannelPipelineExecution, execution_id).rollback_incomplete is False
        finally:
            session.close()

        # The flag is cleared: the next pass takes the rows like any others.
        await _cleanup(db())
        session = db()
        try:
            left = session.query(JournalEntry).filter(
                JournalEntry.batch_id == str(execution_id),
                JournalEntry.timestamp < datetime.utcnow() - timedelta(days=90),
            ).count()
        finally:
            session.close()
        assert left == 0
