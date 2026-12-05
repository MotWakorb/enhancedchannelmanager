"""A rollback whose Dispatcharr writes fail stays retryable
(bead enhancedchannelmanager-hjtln.17, DI-4 review F3).

The no-snapshot rollback marked the run ``rolled_back`` even when a channel
write failed, so the retry the operator needed was refused with "Execution
already rolled back". It reported the streams the run removed that did not
come back, but not the streams the run added that did not come off.

These tests go through the real ``rollback_execution`` and
``restore_snapshot``, with the run's journal rows written to the test
database the way the run writes them. Only Dispatcharr is faked.
"""
from datetime import datetime

import httpx
import pytest

import journal
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineSnapshot
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _commit_planned_run, _http_error, _merge_entity, _status, db,
)


def _fail_first(method, times, error):
    """Wrap a fake Dispatcharr method so its first ``times`` calls raise."""
    calls = {"count": 0}

    async def wrapper(*args):
        calls["count"] += 1
        if calls["count"] <= times:
            raise error
        return await method(*args)

    return wrapper


def _not_found(path):
    request = httpx.Request("DELETE", f"http://dispatcharr.test{path}")
    return httpx.HTTPStatusError(
        "404 Not Found", request=request, response=httpx.Response(404, request=request),
    )


BAD_GATEWAY = RuntimeError("502 Bad Gateway")


def _record_run(db, *, created=(), modified=(), snapshot_channels=None):
    """Record a committed run, with a pre-run snapshot when channels are given."""
    session = db()
    try:
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        )
        execution.set_created_entities(list(created))
        execution.set_modified_entities(list(modified))
        session.add(execution)
        session.commit()
        execution_id = execution.id
        if snapshot_channels is not None:
            snapshot = ChannelPipelineSnapshot(
                execution_id=execution_id, snapshot_time=datetime.utcnow(),
                channel_count=len(snapshot_channels),
            )
            snapshot.set_channels_data({"channels": snapshot_channels})
            session.add(snapshot)
            session.commit()
        return execution_id
    finally:
        session.close()


class NumberedDispatcharr(FakeDispatcharr):
    """The fake Dispatcharr, plus channel numbers and metadata-only writes."""

    def __init__(self, channels, existing_streams, numbers):
        super().__init__(channels, existing_streams)
        self.numbers = dict(numbers)

    async def _get(self, cid):
        channel = await super()._get(cid)
        channel["channel_number"] = self.numbers.get(cid)
        return channel

    async def _update(self, cid, payload):
        if "streams" in payload:
            await super()._update(cid, payload)
        elif cid not in self.channels:
            raise _http_error(404, "PATCH", f"/api/channels/channels/{cid}/")
        if "channel_number" in payload:
            self.numbers[cid] = payload["channel_number"]


class TestFailedChannelWriteLeavesTheRunRetryable:

    @pytest.mark.asyncio
    async def test_a_failed_write_is_not_marked_rolled_back_and_the_retry_finishes(self, db):
        # The run took 20 and 30 off and put 40 on.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)

        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert first["success"] is False
        assert first["retryable"] is True
        assert "retry" in first["error"].lower()
        assert client.channels[CHANNEL] == [10, 40]
        assert _status(db, execution_id) == "completed"

        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert second["streams_not_restored"] == []
        assert client.channels[CHANNEL] == [10, 20, 30]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_an_added_stream_that_did_not_come_off_is_reported(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        name = f"ch-{CHANNEL}"
        assert sorted(result["streams_not_restored"], key=lambda r: r["streamId"]) == [
            {"channelId": CHANNEL, "channelName": name, "streamId": 20, "reason": "restore_failed"},
            {"channelId": CHANNEL, "channelName": name, "streamId": 30, "reason": "restore_failed"},
            {"channelId": CHANNEL, "channelName": name, "streamId": 40, "reason": "remove_failed"},
        ]

    @pytest.mark.asyncio
    async def test_an_unreadable_channel_reports_every_added_stream(self, db):
        # The channel could not be read, so whether 40 and 41 are still on it
        # is unknown: both are reported, as the run left them.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40, 41]], before_streams=[10],
            modified_entities=_merge_entity([10]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40, 41]}, existing_streams={10, 40, 41})
        client.get_channel.side_effect = _fail_first(client._get, 1, BAD_GATEWAY)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert sorted((r["streamId"], r["reason"]) for r in result["streams_not_restored"]) == [
            (40, "remove_failed"), (41, "remove_failed"),
        ]
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_stream_deleted_upstream_alone_still_finishes_the_rollback(self, db):
        # A retry cannot bring back a stream Dispatcharr deleted, so it does
        # not hold the run open.
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert [r["reason"] for r in result["streams_not_restored"]] == ["stream_deleted"]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_retry_after_a_full_success_is_refused(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        engine = ChannelPipelineEngine(client)
        assert (await engine.rollback_execution(execution_id))["success"] is True
        writes = client.update_channel.await_count

        again = await engine.rollback_execution(execution_id)

        assert again == {"success": False, "error": "Execution already rolled back"}
        assert client.update_channel.await_count == writes


class TestCreatedAndModifiedEntityFailures:

    @pytest.mark.asyncio
    async def test_a_created_channel_that_failed_to_delete_is_reported_and_retried(self, db):
        created = [{"type": "channel", "id": 900, "name": "New Sports"}]
        execution_id = _record_run(db, created=created)
        client = FakeDispatcharr({900: []}, existing_streams=set())
        client.delete_channel.side_effect = _fail_first(client._delete, 1, BAD_GATEWAY)

        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert first["success"] is False
        assert first["entities_removed"] == 0
        assert first["entities_not_reverted"] == [{
            "entityType": "channel", "entityId": 900, "entityName": "New Sports",
            "reason": "delete_failed",
        }]
        assert _status(db, execution_id) == "completed"

        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert second["entities_removed"] == 1
        assert 900 not in client.channels
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_retry_counts_an_already_deleted_channel_as_removed(self, db):
        # The first attempt deleted channel 900 and failed on group 77. On the
        # retry Dispatcharr 404s the channel delete: it is already gone, which
        # is the state the rollback wants, so it is not a failure.
        created = [
            {"type": "group", "id": 77, "name": "New Group"},
            {"type": "channel", "id": 900, "name": "New Sports"},
        ]
        execution_id = _record_run(db, created=created)
        client = FakeDispatcharr({}, existing_streams=set())
        client.delete_channel.side_effect = _not_found("/api/channels/channels/900/")

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert result["entities_not_reverted"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_failed_modified_channel_restore_is_reported_and_retried(self, db):
        modified = [{"type": "channel", "id": 7, "name": "New Name",
                     "previous": {"name": "Old Name"}}]
        execution_id = _record_run(db, modified=modified)
        client = FakeDispatcharr({7: []}, existing_streams=set())
        renamed = []

        async def rename(cid, payload):
            renamed.append((cid, payload))

        client.update_channel.side_effect = _fail_first(rename, 1, BAD_GATEWAY)

        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert first["success"] is False
        assert first["entities_not_reverted"] == [{
            "entityType": "channel", "entityId": 7, "entityName": "New Name",
            "reason": "restore_failed",
        }]
        assert _status(db, execution_id) == "completed"

        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert renamed == [(7, {"name": "Old Name"})]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_number_the_first_attempt_restored_is_not_reported_on_the_retry(self, db):
        # The first attempt put channel 7 back on 50 and failed to delete
        # channel 900. The retry finds 7 on its pre-run number: nothing was
        # left as found, so nothing is reported.
        execution_id = _record_run(
            db,
            created=[{"type": "channel", "id": 900, "name": "New Sports"}],
            modified=[{"type": "channel", "id": 7, "name": "ch-7",
                       "previous": {"channel_number": 50},
                       "written": {"channel_number": 2001}}],
        )
        client = NumberedDispatcharr({7: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001})
        client.delete_channel.side_effect = _fail_first(client._delete, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)
        assert first["success"] is False
        assert client.numbers[7] == 50

        second = await engine.rollback_execution(execution_id)

        assert second["success"] is True
        assert second["skipped_number_restores"] == []
        assert client.numbers[7] == 50
        assert _status(db, execution_id) == "rolled_back"


class TestSnapshotPathPartialFailure:

    @pytest.mark.asyncio
    async def test_a_created_channel_that_failed_to_delete_holds_the_restore_open(self, db):
        execution_id = _record_run(
            db, created=[{"type": "channel", "id": 900, "name": "New Sports"}],
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40], 900: []}, existing_streams={10, 20, 40})
        client.delete_channel.side_effect = _fail_first(client._delete, 1, BAD_GATEWAY)

        first = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert first["success"] is False
        assert first["removed_channels"] == 0
        assert [(f["id"], f["name"]) for f in first["failed_channels"]] == [(900, "New Sports")]
        assert _status(db, execution_id) == "completed"

        second = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert second["success"] is True
        assert second["removed_channels"] == 1
        assert client.channels == {CHANNEL: [10, 20]}
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_failed_channel_write_holds_the_restore_open_until_the_retry(self, db):
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]}],
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)
        assert first["success"] is False
        assert _status(db, execution_id) == "completed"

        second = await engine.rollback_execution(execution_id, confirm=True)
        assert second["success"] is True
        assert client.channels[CHANNEL] == [10, 20]
        assert _status(db, execution_id) == "rolled_back"

        third = await engine.rollback_execution(execution_id, confirm=True)
        assert third == {"success": False, "error": "Execution already rolled back"}

    @pytest.mark.asyncio
    async def test_a_failed_surgical_unmerge_holds_the_run_open_until_the_retry(self, db):
        # An event_sync attach run whose journal covers it rolls back through
        # the surgical unmerge, not the snapshot full-replace.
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
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)

        assert first["success"] is False
        assert first["surgical_unmerge"] is True
        assert [(r["streamId"], r["reason"]) for r in first["streams_not_restored"]] == [
            (40, "remove_failed"),
        ]
        assert _status(db, execution_id) == "completed"

        second = await engine.rollback_execution(execution_id, confirm=True)

        assert second["success"] is True
        assert client.channels[CHANNEL] == [10]
        assert _status(db, execution_id) == "rolled_back"


def _renumbered_twice(db):
    """A run that numbered channel 7 twice: 7 -> 120 -> 130 (DI-6 review F-1)."""
    return _record_run(db, modified=[
        {"type": "channel", "id": 7, "name": "ch-7",
         "previous": {"channel_number": 7}, "written": {"channel_number": 120}},
        {"type": "channel", "id": 7, "name": "ch-7",
         "previous": {"channel_number": 120}, "written": {"channel_number": 130}},
    ])


class TestNumberChainRetry:

    @pytest.mark.asyncio
    async def test_a_retry_resumes_a_number_chain_the_first_attempt_left_halfway(self, db):
        # Attempt 1 puts 130 back to 120, then the write of 120 back to 7
        # fails. The retry finds 120, a number the run itself wrote, and
        # carries on to 7.
        execution_id = _renumbered_twice(db)
        client = NumberedDispatcharr({7: []}, existing_streams=set(), numbers={7: 130})
        writes = {"count": 0}

        async def second_write_fails(cid, payload):
            writes["count"] += 1
            if writes["count"] == 2:
                raise BAD_GATEWAY
            return await NumberedDispatcharr._update(client, cid, payload)

        client.update_channel.side_effect = second_write_fails
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)
        assert first["success"] is False
        assert client.numbers[7] == 120

        second = await engine.rollback_execution(execution_id)

        assert client.numbers[7] == 7
        assert second["success"] is True
        assert second["skipped_number_restores"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_number_the_run_never_wrote_is_restored_and_reported(self, db):
        """Changed by bead rmjpm: this number was left as found (555)."""
        execution_id = _renumbered_twice(db)
        client = NumberedDispatcharr({7: []}, existing_streams=set(), numbers={7: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[7] == 7
        assert result["skipped_number_restores"] == []
        assert [(o["field"], o["replacedValue"], o["restoredValue"], o["reason"])
                for o in result["overwritten_field_changes"]] == [
            ("channel_number", 555, 7, "changed_since_run"),
        ]
        assert _status(db, execution_id) == "rolled_back"


class TestPermanentFailuresDoNotHoldTheRunOpen:

    @pytest.mark.asyncio
    async def test_a_channel_deleted_since_the_run_lets_the_journal_rollback_finish(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({}, existing_streams={10, 20, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert [(r["streamId"], r["reason"]) for r in result["streams_not_restored"]] == [
            (20, "channel_deleted"),
        ]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_channel_deleted_since_the_run_lets_the_entity_restore_finish(self, db):
        execution_id = _record_run(db, modified=[
            {"type": "channel", "id": 7, "name": "New", "previous": {"name": "Old"}},
        ])
        client = FakeDispatcharr({}, existing_streams=set())

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        # Changed by bead rmjpm: the field restore reads the channel first,
        # so the deleted channel is reported per field in
        # skipped_field_restores (it was an entities_not_reverted line from
        # the blind write's 404). Either way it does not hold the run open.
        assert result["entities_not_reverted"] == []
        assert result["skipped_field_restores"] == [{
            "channelId": 7, "channelName": "New", "field": "name",
            "previousValue": "Old", "reason": "channel_deleted",
        }]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_rejected_write_is_reported_with_its_status_and_does_not_hold_the_run(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _http_error(422)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert sorted(
            (r["streamId"], r["reason"], r["statusCode"]) for r in result["streams_not_restored"]
        ) == [(20, "rejected", 422), (40, "remove_rejected", 422)]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.parametrize("status", [409, 429, 502])
    @pytest.mark.asyncio
    async def test_a_conflict_throttle_or_server_error_is_still_retryable(self, db, status):
        execution_id = _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _fail_first(client._update, 1, _http_error(status))
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)

        assert first["success"] is False
        assert first["retryable"] is True
        assert sorted((r["streamId"], r["reason"]) for r in first["streams_not_restored"]) == [
            (20, "restore_failed"), (40, "remove_failed"),
        ]
        assert _status(db, execution_id) == "completed"

        second = await engine.rollback_execution(execution_id)
        assert second["success"] is True
        assert client.channels[CHANNEL] == [10, 20]

    @pytest.mark.parametrize("status", [401, 403, 409, 502])
    @pytest.mark.asyncio
    async def test_a_retryable_entity_restore_failure_still_holds_the_run(self, db, status):
        execution_id = _record_run(db, modified=[
            {"type": "channel", "id": 7, "name": "New", "previous": {"name": "Old"}},
        ])
        client = FakeDispatcharr({7: []}, existing_streams=set())
        client.update_channel.side_effect = _http_error(status)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert result["retryable"] is True
        assert [e["reason"] for e in result["entities_not_reverted"]] == ["restore_failed"]
        assert _status(db, execution_id) == "completed"


class TestStreamDeletedDuringTheRollback:
    """Confirmation review F-A: Dispatcharr refuses a whole stream-list PATCH
    with 400 when one stream in it no longer exists."""

    @staticmethod
    def _run_that_swapped_20_for_40(db):
        return _commit_planned_run(
            db, writes=[[10, 40]], before_streams=[10, 20],
            modified_entities=_merge_entity([10, 20]),
        )

    @pytest.mark.asyncio
    async def test_a_stream_deleted_after_the_lookup_is_left_out_and_the_write_retried(self, db):
        execution_id = self._run_that_swapped_20_for_40(db)
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        lookups = {"count": 0}

        async def lookup_then_delete_20(ids):
            lookups["count"] += 1
            found = await FakeDispatcharr._by_ids(client, ids)
            # A refresh deletes stream 20 right after the first lookup.
            client.existing_streams.discard(20)
            return found

        client.get_streams_by_ids.side_effect = lookup_then_delete_20

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [10]
        assert lookups["count"] == 2
        assert result["success"] is True
        assert [(r["streamId"], r["reason"]) for r in result["streams_not_restored"]] == [
            (20, "stream_deleted"),
        ]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_400_that_survives_the_second_lookup_stays_retryable(self, db):
        execution_id = self._run_that_swapped_20_for_40(db)
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 40})
        client.update_channel.side_effect = _http_error(400)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        # Nothing vanished, so the identical write is not sent again.
        assert client.update_channel.await_count == 1
        assert client.get_streams_by_ids.await_count == 2
        assert result["success"] is False
        assert result["retryable"] is True
        assert sorted((r["streamId"], r["reason"]) for r in result["streams_not_restored"]) == [
            (20, "restore_failed"), (40, "remove_failed"),
        ]
        assert _status(db, execution_id) == "completed"
