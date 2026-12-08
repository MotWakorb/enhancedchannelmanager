"""A snapshot channel deleted since the run no longer holds the restore open
(bead enhancedchannelmanager-hjtln.36).

A Channel Pipeline snapshot restore writes each snapshot channel back to its
pre-run state. When Dispatcharr answered 404 for one of them (the channel was
deleted after the run), the restore listed it in ``failed_channels`` and kept
the run open, flagged ``rollback_incomplete`` (bead hjtln.19). No retry can
ever bring that channel back, so the run stayed flagged for good, and the
retention exemptions of beads hjtln.19 and hjtln.35 kept its saved entities,
snapshot and journal rows forever.

Now a channel Dispatcharr confirms is gone (HTTP 404, the rule the no-snapshot
rollback already uses for ``channel_deleted``) is reported in
``skipped_channels`` with reason ``channel_deleted`` and does not hold the run
open. Any other failure (a 5xx, a network error, 408/409/425/429, a refused
write) still lands in ``failed_channels`` and keeps the run retryable.

These tests go through the real ``restore_snapshot``, ``rollback_execution``
and ``CleanupTask`` on a real SQLite database. Only Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineSnapshot, JournalEntry
from tasks.cleanup import CleanupTask
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _http_error, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _fail_first, _record_run,
)

GONE = 11


def _flag(db, execution_id):
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return execution.rollback_incomplete, execution.get_rollback_not_reverted()
    finally:
        session.close()


def _snapshot_channels():
    return [
        {"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]},
        {"id": GONE, "name": "Gone Sports", "stream_ids": [30]},
    ]


def _fail_channel(method, channel_id, error):
    """Wrap the fake's update so writes to ``channel_id`` raise ``error``."""
    async def wrapper(cid, payload):
        if cid == channel_id:
            raise error
        return await method(cid, payload)

    return wrapper


SKIPPED_GONE = {
    "id": GONE, "name": "Gone Sports", "reason": "channel_deleted", "statusCode": 404,
}


class TestADeletedChannelLetsTheRestoreComplete:

    @pytest.mark.asyncio
    async def test_a_deleted_channel_is_skipped_and_the_run_is_rolled_back(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        # GONE is not in Dispatcharr any more: the fake 404s its write.
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert result["restored_channels"] == 1
        assert result["failed_channels"] == []
        assert result["skipped_channels"] == [SKIPPED_GONE]
        assert client.channels[CHANNEL] == [10, 20]
        assert _status(db, execution_id) == "rolled_back"
        assert _flag(db, execution_id) == (False, None)

    @pytest.mark.asyncio
    async def test_a_flagged_run_whose_only_leftover_is_now_deleted_clears_the_flag(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        # Attempt 1: GONE's write hits a 502, so the run is flagged.
        client.update_channel.side_effect = _fail_channel(client._update, GONE, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)

        assert first["success"] is False
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [f["id"] for f in left["failed_channels"]] == [GONE]

        # Somebody deletes GONE before the retry: nothing is left to restore.
        del client.channels[GONE]
        client.update_channel.side_effect = client._update

        second = await engine.rollback_execution(execution_id, confirm=True)

        assert second["success"] is True
        assert second["failed_channels"] == []
        assert second["skipped_channels"] == [SKIPPED_GONE]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


class TestOnlyAConfirmedDeletionIsSkipped:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        BAD_GATEWAY,
        _http_error(500),
        _http_error(503),
        _http_error(408),
        _http_error(409),
        _http_error(425),
        _http_error(429),
        _http_error(401),
        _http_error(403),
    ], ids=["network", "500", "503", "408", "409", "425", "429", "401", "403"])
    async def test_a_transient_error_still_holds_the_run_open(self, db, error):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        client.update_channel.side_effect = _fail_channel(client._update, GONE, error)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["skipped_channels"] == []
        assert [(f["id"], f["name"]) for f in result["failed_channels"]] == [(GONE, "Gone Sports")]
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [f["id"] for f in left["failed_channels"]] == [GONE]
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_refused_write_is_still_a_failure(self, db):
        # A vanished stream id makes Dispatcharr refuse the write (400): the
        # channel exists, so it is a real leftover, not a deleted channel.
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 99]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["skipped_channels"] == []
        assert [f["id"] for f in result["failed_channels"]] == [CHANNEL]
        assert _flag(db, execution_id)[0] is True


class TestMixedDeletedAndFailingChannels:

    @pytest.mark.asyncio
    async def test_the_failing_channel_holds_the_run_and_the_deleted_one_is_skipped(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        # GONE is deleted; CHANNEL's write hits a 502.
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_channel(client._update, CHANNEL, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.restore_snapshot(execution_id)

        assert first["success"] is False
        assert [(f["id"], f["name"]) for f in first["failed_channels"]] == [(CHANNEL, "ch-3")]
        assert first["skipped_channels"] == [SKIPPED_GONE]
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        # The record keeps what a retry can still revert, nothing else.
        assert [f["id"] for f in left["failed_channels"]] == [CHANNEL]
        assert _status(db, execution_id) == "completed"

        # The retry lands CHANNEL; GONE is skipped again and the run closes.
        client.update_channel.side_effect = client._update
        second = await engine.restore_snapshot(execution_id)

        assert second["success"] is True
        assert second["skipped_channels"] == [SKIPPED_GONE]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


# ---------------------------------------------------------------------------
# Retention is released once the flag clears
# ---------------------------------------------------------------------------


OLD = 120  # days: past journal_days (90), auto_creation_blob_days (30) and the snapshot age (30)


def _old_run_with_snapshot_and_journal(factory):
    session = factory()
    try:
        started = datetime.utcnow() - timedelta(days=OLD)
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=started, completed_at=started,
            execution_log='[{"stream": "s"}]',
        )
        execution.set_created_entities([])
        execution.set_modified_entities([
            {"type": "channel", "id": CHANNEL, "previous": {"streams": [10, 20]}},
        ])
        session.add(execution)
        session.commit()
        execution_id = execution.id
        snapshot = ChannelPipelineSnapshot(
            execution_id=execution_id,
            snapshot_time=started,
            channel_count=2,
        )
        snapshot.set_channels_data({"channels": _snapshot_channels()})
        session.add(snapshot)
        rows = []
        for action in ("merge_stream", "remove_stream"):
            entry = JournalEntry(
                timestamp=started, category="auto_creation", action_type=action,
                entity_id=CHANNEL, entity_name="ch-3", description=action,
                user_initiated=False, batch_id=str(execution_id),
            )
            session.add(entry)
            session.flush()
            rows.append(entry.id)
        session.commit()
        return execution_id, snapshot.id, rows
    finally:
        session.close()


async def _cleanup(session):
    task = CleanupTask()
    task.vacuum_db = False
    settings = SimpleNamespace(auto_creation_snapshot_days=30, auto_creation_snapshot_max=50)
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=settings):
        return await task.execute()


def _retained(factory, execution_id, snapshot_id, rows):
    session = factory()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return {
            "blobs": execution.modified_entities is not None,
            "snapshot": session.get(ChannelPipelineSnapshot, snapshot_id) is not None,
            "journal_rows": session.query(JournalEntry.id).filter(
                JournalEntry.id.in_(rows)
            ).count(),
        }
    finally:
        session.close()


class TestRetentionIsReleased:

    @pytest.mark.asyncio
    async def test_cleanup_purges_the_run_once_a_deleted_channel_lets_the_restore_finish(
        self, db, test_engine,
    ):
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        execution_id, snapshot_id, rows = _old_run_with_snapshot_and_journal(factory)
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        client.update_channel.side_effect = _fail_channel(client._update, GONE, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        # A transient failure flags the run: cleanup keeps everything.
        await engine.restore_snapshot(execution_id)
        assert _flag(db, execution_id)[0] is True
        await _cleanup(factory())
        assert _retained(factory, execution_id, snapshot_id, rows) == {
            "blobs": True, "snapshot": True, "journal_rows": 2,
        }

        # GONE is deleted; the retry skips it and finishes.
        del client.channels[GONE]
        client.update_channel.side_effect = client._update
        retry = await engine.restore_snapshot(execution_id)
        assert retry["success"] is True
        assert _flag(db, execution_id) == (False, None)

        # Nothing exempts the run now: the next cleanup purges its saved
        # entities, its snapshot and its journal rows.
        await _cleanup(factory())
        assert _retained(factory, execution_id, snapshot_id, rows) == {
            "blobs": False, "snapshot": False, "journal_rows": 0,
        }
