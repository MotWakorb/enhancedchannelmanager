"""The first Event Sync cleanup rollback after the auto_creation_blob_days
purge is rebuilt from the journal (bead enhancedchannelmanager-zj4jf).

The CleanupTask nulls a run's saved changes (``modified_entities``) after
``auto_creation_blob_days`` (30) unless a rollback of it is incomplete. The
journal rows stay until ``journal_days`` (90). The Event Sync cleanup
rollback counts the journal against the saved changes, so its first attempt
inside that window answered "expired" although every change it undoes, and
each stream's pre-run membership, is in the journal: the inverse reads only
the row's operation (channel, its uuid, stream, account, action) and a
fresh read of the channel.

The saved changes also proved the run made no change the journal cannot
undo. After the purge the run record still proves it: the run is a pure
Event Sync run (``is_event_sync``), it created and updated nothing else
(``channels_created``, ``groups_created``, ``channels_updated``), and the
persisted ``event_sync_summary`` records every confirmed change (attaches,
cross-checked against ``streams_merged``, and detaches). When any of that
does not hold, the rollback still refuses, and says what is missing.

Real SQLite file database, real engine, CleanupTask and route; only
Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import update

import channel_pipeline_engine as engine_module
from models import ChannelPipelineExecution, JournalEntry
from tests.services.test_hjtln34_event_sync_cleanup_rollback_retry import (  # noqa: F401  (db is a fixture)
    EXECUTION, FlakyUpstream, _cleanup_run, _cleanup_task, _execution, db,
)

AGE = 45  # days: past auto_creation_blob_days (30), inside journal_days (90)


def _summary(attached=1, detached=1):
    decisions = [{"channel_id": 100, "stream_id": 1, "decision": "preserve",
                  "reason": "same_account_protected"}]
    decisions += [{"channel_id": 100, "stream_id": 2, "decision": "detached",
                   "reason": "no_longer_matches_current_rule"}] * detached
    return [{"rule_id": 7, "attached": attached, "cleanup": {"decisions": decisions}}]


async def _purged_run(factory, **record) -> FlakyUpstream:
    """Run 2 (detached stream 2, attached stream 3), recorded as the real
    engine records it, then aged past auto_creation_blob_days and purged by
    the real CleanupTask."""
    upstream = FlakyUpstream()
    await _cleanup_run(factory, upstream)
    session = factory()
    execution = session.get(ChannelPipelineExecution, EXECUTION)
    execution.is_event_sync = record.pop("is_event_sync", True)
    execution.streams_merged = record.pop("streams_merged", 1)
    execution.set_event_sync_summary(record.pop("summary", _summary()))
    for column, value in record.items():
        setattr(execution, column, value)
    old = datetime.utcnow() - timedelta(days=AGE)
    execution.started_at = execution.completed_at = old
    session.execute(update(JournalEntry).values(timestamp=old))
    session.commit()
    session.close()

    await _cleanup_task(factory)

    execution = _execution(factory)
    assert execution.get_modified_entities() == []
    assert execution.get_event_sync_summary()
    return upstream


async def _rollback(upstream):
    return await engine_module.ChannelPipelineEngine(upstream).rollback_execution(
        EXECUTION, confirm=True,
    )


class TestTheRollbackIsRebuiltFromTheJournal:

    @pytest.mark.asyncio
    async def test_the_first_attempt_after_the_purge_rolls_the_run_back(self, db):
        factory, _ = db
        upstream = await _purged_run(factory)

        result = await _rollback(upstream)

        assert result["success"] is True, result
        assert upstream.channel["streams"] == [1, 2]
        assert _execution(factory).status == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_failed_rebuilt_attempt_is_flagged_and_its_retry_finishes(self, db):
        factory, _ = db
        upstream = await _purged_run(factory)
        upstream.refuse = 1

        first = await _rollback(upstream)

        assert first["success"] is False
        assert first["retryable"] is True
        assert _execution(factory).rollback_incomplete is True

        retry = await _rollback(upstream)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 2]


class TestItStillRefusesWhatTheRecordCannotProve:

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("record", "missing"), [
        ({"is_event_sync": False}, "also ran standard rules"),
        ({"channels_created": 1}, "created 1 channel(s) and 0 group(s)"),
        ({"channels_updated": 2}, "changed 2 channel setting(s) other than streams"),
        ({"streams_merged": 3}, "1 attach(es) do not match the run's 3 stream merge(s)"),
        ({"summary": _summary(detached=2)},
         "the run summary records 3 Event Sync change(s), but the journal holds 2"),
    ], ids=["mixed_run", "created", "updated", "merge_count", "journal_short"])
    async def test_it_says_what_is_missing_and_changes_nothing(self, db, record, missing):
        factory, _ = db
        upstream = await _purged_run(factory, **record)
        writes = len(upstream.writes)

        result = await _rollback(upstream)

        assert result["success"] is False
        assert result["cleanup_error"] == "cleanup_history_incomplete_or_expired"
        assert "auto_creation_blob_days" in result["error"]
        assert missing in result["error"]
        assert "Nothing was changed" in result["error"]
        assert len(upstream.writes) == writes
        assert _execution(factory).status == "completed"

    @pytest.mark.asyncio
    async def test_the_route_answers_400_with_the_reason(self, db, async_client):
        factory, _ = db
        upstream = await _purged_run(factory, is_event_sync=False)
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 400, response.text
        assert "also ran standard rules" in response.json()["detail"]
