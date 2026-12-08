"""An incomplete Channel Pipeline rollback is recorded on the execution
(bead enhancedchannelmanager-hjtln.19).

Since bead hjtln.17 a rollback whose Dispatcharr writes fail leaves the run
``completed`` (or ``completed_with_errors``) so it can be retried, and says so
in the response. Nothing else kept that fact: once the notice was gone only the
journal row showed it, and the ``auto_creation_blob_days`` purge nulled the
saved entities a retry needs.

Now the execution carries ``rollback_incomplete`` and ``rollback_not_reverted``
(the response's ``streams_not_restored``, ``entities_not_reverted`` and
``failed_channels`` lists). A retry that finishes clears both and marks the run
rolled back; a partial retry replaces the lists with what is still left; a
leftover no retry can fix never sets or keeps the flag. The blob purge, and the
pre-run snapshot prune, skip a flagged run until the flag is cleared.

These tests go through the real ``rollback_execution``, ``restore_snapshot``
and ``CleanupTask``, on a real SQLite database. Only Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
import journal
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineSnapshot, JournalEntry
from tasks.cleanup import CleanupTask
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _commit_planned_run, _merge_entity, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _fail_first, _record_run,
)


def _flag(db, execution_id):
    """The persisted (rollback_incomplete, rollback_not_reverted) pair."""
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return execution.rollback_incomplete, execution.get_rollback_not_reverted()
    finally:
        session.close()


def _left(response):
    """The three lists a response reports, as the execution stores them."""
    return {
        "streams_not_restored": response.get("streams_not_restored", []),
        "entities_not_reverted": response.get("entities_not_reverted", []),
        "failed_channels": response.get("failed_channels", []),
    }


def _fail_calls(method, failing):
    """Wrap a fake Dispatcharr method so the calls numbered in ``failing``
    (1-based) raise a retryable error."""
    calls = {"count": 0}

    async def wrapper(*args):
        calls["count"] += 1
        if calls["count"] in failing:
            raise BAD_GATEWAY
        return await method(*args)

    return wrapper


# ---------------------------------------------------------------------------
# Journal-driven rollback (no snapshot)
# ---------------------------------------------------------------------------


class TestJournalDrivenRollback:

    @pytest.mark.asyncio
    async def test_a_failed_write_sets_the_flag_with_what_was_left(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["retryable"] is True
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert left == _left(result)
        assert {(r["streamId"], r["reason"]) for r in left["streams_not_restored"]} == {
            (20, "restore_failed"), (30, "restore_failed"), (40, "remove_failed"),
        }
        # No new status: the run keeps the one it had.
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_successful_retry_clears_the_flag_and_marks_the_run_rolled_back(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)
        await engine.rollback_execution(execution_id)
        assert _flag(db, execution_id)[0] is True

        retry = await engine.rollback_execution(execution_id)

        assert retry["success"] is True
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_partial_retry_replaces_the_list_with_what_is_still_left(self, db):
        created = [
            {"type": "channel", "id": 900, "name": "New A"},
            {"type": "channel", "id": 901, "name": "New B"},
        ]
        execution_id = _record_run(db, created=created)
        client = FakeDispatcharr({900: [], 901: []}, existing_streams=set())
        # Deleted in reverse order: 901, 900. Attempt 1 fails both; attempt 2
        # deletes 901 (call 3) and fails 900 (call 4); attempt 3 deletes 900.
        client.delete_channel.side_effect = _fail_calls(client._delete, {1, 2, 4})
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert sorted(e["entityId"] for e in left["entities_not_reverted"]) == [900, 901]
        assert left == _left(first)

        second = await engine.rollback_execution(execution_id)
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [(e["entityId"], e["reason"]) for e in left["entities_not_reverted"]] == [
            (900, "delete_failed"),
        ]
        assert left == _left(second)
        assert _status(db, execution_id) == "completed"

        third = await engine.rollback_execution(execution_id)
        assert third["success"] is True
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_permanent_leftover_alone_never_sets_the_flag(self, db):
        # A stream Dispatcharr deleted cannot be put back by a retry; the run
        # is marked rolled back and is not flagged.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert [r["reason"] for r in result["streams_not_restored"]] == ["stream_deleted"]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_retry_left_with_only_permanent_leftovers_clears_the_flag(self, db):
        # Attempt 1: a 502 holds the run open. Before the retry the channel is
        # deleted in Dispatcharr, which no retry can change: the retry closes
        # the run and the flag goes with it.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)
        await engine.rollback_execution(execution_id)
        assert _flag(db, execution_id)[0] is True

        client.channels.pop(CHANNEL)
        retry = await engine.rollback_execution(execution_id)

        assert retry["success"] is True
        assert [r["reason"] for r in retry["streams_not_restored"]] == ["channel_deleted"]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_refused_retry_leaves_the_flag_as_it_was(self, db, monkeypatch):
        # The journal cannot be read: nothing is written, nothing is known,
        # so the record of the earlier attempt stays.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)
        await engine.rollback_execution(execution_id)
        before = _flag(db, execution_id)
        assert before[0] is True

        monkeypatch.setattr(engine, "_journal_stream_changes", lambda _eid: None)
        refused = await engine.rollback_execution(execution_id)

        assert refused["success"] is False
        assert _flag(db, execution_id) == before


    @pytest.mark.asyncio
    async def test_a_retry_replaces_the_stream_list_it_no_longer_reports(self, db):
        # Review F1: attempt 1 fails the stream write and the delete of the
        # created channel; attempt 2 lands the streams but not the delete.
        # The stored streams must be replaced by attempt 2's (none), not
        # carried over or appended to.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
            created_entities=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40], 900: []}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        client.delete_channel.side_effect = _fail_first(client._delete, 2, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)
        assert len(_flag(db, execution_id)[1]["streams_not_restored"]) == 3
        assert first["retryable"] is True

        second = await engine.rollback_execution(execution_id)

        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert second["streams_not_restored"] == []
        assert left["streams_not_restored"] == []
        assert [e["entityId"] for e in left["entities_not_reverted"]] == [900]
        assert left == _left(second)

    @pytest.mark.asyncio
    async def test_a_retry_after_the_journal_was_purged_keeps_the_flag(self, db):
        # Review F5: the journal is the only record of the streams a merged
        # run added. Once the cleanup task has deleted it, a retry would fall
        # back to the recorded stream lists, find nothing left to report and
        # clear the record of what was left. It refuses instead.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)
        await engine.rollback_execution(execution_id)
        before = _flag(db, execution_id)
        assert before[0] is True
        session = db()
        try:
            session.query(JournalEntry).filter(
                JournalEntry.batch_id == str(execution_id)
            ).delete(synchronize_session=False)
            session.commit()
        finally:
            session.close()
        writes = client.update_channel.await_count

        retry = await engine.rollback_execution(execution_id)

        assert retry["success"] is False
        assert retry["journal_purged"] is True
        assert "journal" in retry["error"].lower()
        assert _flag(db, execution_id) == before
        assert _status(db, execution_id) == "completed"
        assert client.update_channel.await_count == writes


# ---------------------------------------------------------------------------
# Surgical event_sync revert (snapshot present, journal covers the run)
# ---------------------------------------------------------------------------


def _event_sync_run(db):
    execution_id = _record_run(
        db,
        modified=[{"type": "channel", "id": CHANNEL, "name": "ch-3",
                   "previous": {"streams": [10]}}],
        snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}],
    )
    assert journal.log_entry(
        category="event_sync", action_type="merge_stream", entity_name="ch-3",
        description="attach", entity_id=CHANNEL,
        before_value={"stream_ids": [10]}, after_value={"stream_ids": [10, 40]},
        batch_id=str(execution_id),
    )
    return execution_id


class TestSurgicalEventSyncRevert:

    @pytest.mark.asyncio
    async def test_a_failed_unmerge_sets_the_flag_and_the_retry_clears_it(self, db):
        execution_id = _event_sync_run(db)
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)

        assert first["surgical_unmerge"] is True
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert left == _left(first)
        assert [(r["streamId"], r["reason"]) for r in left["streams_not_restored"]] == [
            (40, "remove_failed"),
        ]

        second = await engine.rollback_execution(execution_id, confirm=True)

        assert second["success"] is True
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


    @pytest.mark.asyncio
    async def test_a_partial_retry_replaces_the_stream_list(self, db):
        # Review F1: two channels; attempt 1 fails both unmerges, attempt 2
        # fails only channel 5. The stored list is attempt 2's.
        execution_id = _record_run(
            db,
            modified=[
                {"type": "channel", "id": 3, "name": "ch-3", "previous": {"streams": [10]}},
                {"type": "channel", "id": 5, "name": "ch-5", "previous": {"streams": [11]}},
            ],
            snapshot_channels=[
                {"id": 3, "name": "ch-3", "stream_ids": [10]},
                {"id": 5, "name": "ch-5", "stream_ids": [11]},
            ],
        )
        for cid, before, after in ((3, [10], [10, 40]), (5, [11], [11, 41])):
            assert journal.log_entry(
                category="event_sync", action_type="merge_stream", entity_name=f"ch-{cid}",
                description="attach", entity_id=cid,
                before_value={"stream_ids": before}, after_value={"stream_ids": after},
                batch_id=str(execution_id),
            )
        client = FakeDispatcharr({3: [10, 40], 5: [11, 41]}, existing_streams={10, 11, 40, 41})
        failing = {3, 5}

        async def update(cid, payload):
            if cid in failing:
                raise BAD_GATEWAY
            return await client._update(cid, payload)

        client.update_channel.side_effect = update
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)
        assert first["surgical_unmerge"] is True
        assert sorted(r["streamId"] for r in _flag(db, execution_id)[1]["streams_not_restored"]) == [40, 41]

        failing.discard(3)
        second = await engine.rollback_execution(execution_id, confirm=True)

        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [(r["channelId"], r["streamId"]) for r in left["streams_not_restored"]] == [(5, 41)]
        assert left == _left(second)
        assert client.channels[3] == [10]


# ---------------------------------------------------------------------------
# Snapshot restore: failed_channels
# ---------------------------------------------------------------------------


class TestSnapshotRestoreFailedChannels:

    @pytest.mark.asyncio
    async def test_a_failed_channel_write_sets_the_flag_and_the_retry_clears_it(self, db):
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)

        assert first["success"] is False
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert left == _left(first)
        assert [(f["id"], f["name"]) for f in left["failed_channels"]] == [(CHANNEL, "ch-3")]

        second = await engine.rollback_execution(execution_id, confirm=True)

        assert second["success"] is True
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_partial_restore_retry_replaces_the_list(self, db):
        execution_id = _record_run(
            db,
            created=[{"type": "channel", "id": 900, "name": "New Sports"}],
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40], 900: []}, existing_streams={10, 20, 40})
        # Attempt 1: the delete and the write both fail. Attempt 2: the delete
        # lands, the write fails again.
        client.delete_channel.side_effect = _fail_first(client._delete, 1, BAD_GATEWAY)
        client.update_channel.side_effect = _fail_first(client._update, 2, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        await engine.restore_snapshot(execution_id)
        assert sorted(f["id"] for f in _flag(db, execution_id)[1]["failed_channels"]) == [
            CHANNEL, 900,
        ]

        second = await engine.restore_snapshot(execution_id)

        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [f["id"] for f in left["failed_channels"]] == [CHANNEL]
        assert left == _left(second)

        third = await engine.restore_snapshot(execution_id)
        assert third["success"] is True
        assert _flag(db, execution_id) == (False, None)


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


class TestToDict:

    def test_an_unflagged_run_reads_false_and_none(self):
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(),
        )
        data = execution.to_dict()
        assert data["rollback_incomplete"] is False
        assert data["rollback_not_reverted"] is None

    def test_a_flagged_run_carries_its_lists(self):
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(),
        )
        stream = {"channelId": 3, "channelName": "ch-3", "streamId": 40,
                  "reason": "remove_failed"}
        execution.mark_rollback_incomplete(streams_not_restored=[stream])
        data = execution.to_dict()
        assert data["rollback_incomplete"] is True
        assert data["rollback_not_reverted"] == {
            "streams_not_restored": [stream],
            "entities_not_reverted": [],
            "failed_channels": [],
        }
        execution.clear_rollback_incomplete()
        assert execution.to_dict()["rollback_incomplete"] is False
        assert execution.to_dict()["rollback_not_reverted"] is None


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def _old_run(session, *, flagged, age_days=40):
    started = datetime.utcnow() - timedelta(days=age_days)
    execution = ChannelPipelineExecution(
        mode="execute", triggered_by="api", status="completed",
        started_at=started, completed_at=started,
        execution_log='[{"stream": "s"}]',
        created_entities='[{"type": "channel", "id": 900}]',
        modified_entities='[{"type": "channel", "id": 3, "previous": {"streams": [10]}}]',
    )
    if flagged:
        execution.mark_rollback_incomplete(entities_not_reverted=[{
            "entityType": "channel", "entityId": 900, "entityName": "New",
            "reason": "delete_failed",
        }])
    session.add(execution)
    session.commit()
    return execution.id


def _snapshot(session, execution_id, *, age_days):
    snapshot = ChannelPipelineSnapshot(
        execution_id=execution_id,
        snapshot_time=datetime.utcnow() - timedelta(days=age_days),
        channel_count=1,
    )
    snapshot.set_channels_data({"channels": [{"id": 3, "stream_ids": [10]}]})
    session.add(snapshot)
    session.commit()
    return snapshot.id


def _settings(days=30, max_count=50):
    return SimpleNamespace(auto_creation_snapshot_days=days, auto_creation_snapshot_max=max_count)


async def _cleanup(session, settings=None):
    task = CleanupTask()
    task.vacuum_db = False
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=settings or _settings()):
        return await task.execute()


class TestRetentionSkipsFlaggedRuns:

    @pytest.mark.asyncio
    async def test_the_blob_purge_skips_a_flagged_run_and_resumes_once_cleared(self, test_engine):
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        session = factory()
        flagged_id = _old_run(session, flagged=True)
        plain_id = _old_run(session, flagged=False)

        result = await _cleanup(factory())

        assert result.details["deleted"]["auto_creation_blobs_pruned"] == 1
        check = factory()
        flagged = check.get(ChannelPipelineExecution, flagged_id)
        assert flagged.created_entities is not None
        assert flagged.modified_entities is not None
        assert flagged.execution_log is not None
        assert flagged.rollback_incomplete is True
        assert check.get(ChannelPipelineExecution, plain_id).created_entities is None
        # The rollback completes: the flag is cleared, and the next purge
        # takes the run's saved entities as it would any other old run.
        flagged.clear_rollback_incomplete()
        check.commit()
        check.close()

        again = await _cleanup(factory())

        assert again.details["deleted"]["auto_creation_blobs_pruned"] == 1
        check = factory()
        cleared = check.get(ChannelPipelineExecution, flagged_id)
        assert cleared.created_entities is None
        assert cleared.modified_entities is None
        check.close()

    @pytest.mark.asyncio
    async def test_the_snapshot_age_prune_skips_a_flagged_run(self, test_engine):
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        session = factory()
        flagged_snap = _snapshot(session, _old_run(session, flagged=True), age_days=40)
        plain_snap = _snapshot(session, _old_run(session, flagged=False), age_days=40)

        await _cleanup(factory())

        check = factory()
        survivors = {row.id for row in check.query(ChannelPipelineSnapshot.id).all()}
        check.close()
        assert flagged_snap in survivors
        assert plain_snap not in survivors

    @pytest.mark.asyncio
    async def test_the_snapshot_count_cap_skips_a_flagged_run(self, test_engine):
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        session = factory()
        # The flagged run's snapshot is the oldest of three; the cap keeps two.
        flagged_snap = _snapshot(session, _old_run(session, flagged=True, age_days=3), age_days=3)
        newer = [
            _snapshot(session, _old_run(session, flagged=False, age_days=age), age_days=age)
            for age in (2, 1)
        ]

        await _cleanup(factory(), _settings(days=30, max_count=2))

        check = factory()
        survivors = {row.id for row in check.query(ChannelPipelineSnapshot.id).all()}
        check.close()
        # Kept: the flagged one, plus the newest two of the rest.
        assert survivors == {flagged_snap, *newer}

    @pytest.mark.asyncio
    async def test_a_run_being_rolled_back_is_not_purged_meanwhile(self, test_engine):
        # Review F3: a run just past the blob age whose first rollback is
        # waiting on Dispatcharr is not flagged yet. The purge and the
        # snapshot prune skip it while the rollback holds its claim, so the
        # rollback cannot flag a run whose saved changes are gone.
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        session = factory()
        run_id = _old_run(session, flagged=False)
        snap_id = _snapshot(session, run_id, age_days=40)

        channel_pipeline_engine._REVERTS_IN_PROGRESS.add(run_id)
        try:
            result = await _cleanup(factory())
        finally:
            channel_pipeline_engine._REVERTS_IN_PROGRESS.discard(run_id)

        assert result.details["deleted"]["auto_creation_blobs_pruned"] == 0
        check = factory()
        assert check.get(ChannelPipelineExecution, run_id).created_entities is not None
        assert check.get(ChannelPipelineSnapshot, snap_id) is not None
        check.close()

        again = await _cleanup(factory())

        assert again.details["deleted"]["auto_creation_blobs_pruned"] == 1
        check = factory()
        assert check.get(ChannelPipelineExecution, run_id).created_entities is None
        assert check.get(ChannelPipelineSnapshot, snap_id) is None
        check.close()
