"""A snapshot restore does not hold a run open for a group Dispatcharr will
never delete (bead enhancedchannelmanager-ew4p6).

Dispatcharr 0.33+ refuses ``DELETE /api/channels/groups/{id}/`` with 400
``{"error": "Cannot delete group with M3U account associations"}`` while an
M3U account links the group (beads iu79c, 3smia). The snapshot restore listed
that refusal in ``failed_channels``, and every ``failed_channels`` entry holds
the run open for a retry, so the run could never be finished: no retry can
unlink the group.

The no-snapshot rollback already treats the refusal as final. The snapshot
restore now does too: the group is reported in ``entities_not_reverted``, in
the shape the rollback uses (``reason: "rejected"``, ``statusCode``,
``refusal: "m3u_account_linked"``), and the run completes. Any other failed
delete of a run-created entity stays in ``failed_channels`` and still holds
the run open.

Through the real ``restore_snapshot``, with only Dispatcharr faked.
"""
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _fail_first, _record_run,
)
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _status, db,
)

GROUP_ID = 77
GROUP = {"type": "group", "id": GROUP_ID, "name": "Sports"}
ASSOCIATION_BODY = {"error": "Cannot delete group with M3U account associations"}
OTHER_BODY = {"error": "Refused by http://user:hunter2@provider.invalid/list"}
SNAPSHOT = [{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}]
LEFT_GROUP = {
    "entityType": "group", "entityId": GROUP_ID, "entityName": "Sports",
    "reason": "rejected", "statusCode": 400, "refusal": "m3u_account_linked",
}


def _group_refusal(body, status=400) -> httpx.HTTPStatusError:
    request = httpx.Request(
        "DELETE", f"http://dispatcharr.test/api/channels/groups/{GROUP_ID}/"
    )
    response = httpx.Response(status, request=request, json=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


def _rollback_record(db, execution_id):
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return execution.rollback_incomplete, execution.get_rollback_not_reverted()
    finally:
        session.close()


class TestTheM3uRefusalIsFinal:

    @pytest.mark.asyncio
    async def test_the_run_completes_and_names_the_group_left_in_place(self, db):
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == [LEFT_GROUP]
        assert result["restored_channels"] == 1
        assert _status(db, execution_id) == "rolled_back"
        assert _rollback_record(db, execution_id) == (False, None)

    @pytest.mark.asyncio
    async def test_a_retry_is_not_needed_and_is_refused_as_already_done(self, db):
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)
        engine = ChannelPipelineEngine(client)

        await engine.restore_snapshot(execution_id)
        again = await engine.restore_snapshot(execution_id)

        assert again["success"] is False
        assert "already" in again["error"].lower()
        assert client.delete_channel_group.await_count == 1

    @pytest.mark.asyncio
    async def test_a_run_held_open_by_another_failure_records_the_group_too(self, db):
        """The record of an incomplete restore lists the group beside the
        failure that holds the run open; the retry that fixes that failure
        finishes the run even though the group is still refused."""
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)
        client.update_channel.side_effect = _fail_first(client._update, 1, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.restore_snapshot(execution_id)

        assert first["success"] is False
        assert [f["id"] for f in first["failed_channels"]] == [CHANNEL]
        assert first["entities_not_reverted"] == [LEFT_GROUP]
        assert _status(db, execution_id) == "completed"
        incomplete, left = _rollback_record(db, execution_id)
        assert incomplete is True
        assert left["entities_not_reverted"] == [LEFT_GROUP]
        assert [f["id"] for f in left["failed_channels"]] == [CHANNEL]

        retry = await engine.restore_snapshot(execution_id)

        assert retry["success"] is True
        assert retry["entities_not_reverted"] == [LEFT_GROUP]
        assert _status(db, execution_id) == "rolled_back"
        assert _rollback_record(db, execution_id) == (False, None)

    @pytest.mark.asyncio
    async def test_no_upstream_text_reaches_the_result(self, db):
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert "Cannot delete group" not in json.dumps(result)


class TestTheJournalNamesTheGroup:

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("path", "prefix"), [
        ("restore-snapshot", "Restored snapshot for 'Sports Rule'"),
        ("rollback", "Rolled back 'Sports Rule' via snapshot restore"),
    ])
    async def test_the_journal_line_names_the_group_left_in_place(
        self, async_client, path, prefix,
    ):
        engine_result = {
            "success": True, "execution_id": 1, "rule_name": "Sports Rule",
            "removed_channels": 0, "restored_channels": 1,
            "skipped_channels": [], "dropped_references": [],
            "failed_channels": [], "entities_not_reverted": [LEFT_GROUP],
        }
        engine = AsyncMock()
        engine.restore_snapshot.return_value = engine_result
        engine.rollback_execution.return_value = engine_result
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal") as journal:
            response = await async_client.post(
                f"/api/auto-creation/executions/1/{path}?confirm=true"
            )

        assert response.status_code == 200
        assert response.json()["entities_not_reverted"] == [LEFT_GROUP]
        assert journal.log_entry.call_args.kwargs["description"] == (
            f"{prefix}: removed 0 created channel(s), restored 1 channel(s), "
            f"left 1 created item(s) in place that Dispatcharr refused to delete "
            f"(group {GROUP_ID}: linked to an M3U account)"
        )


class TestOtherFailures:
    """Since bead 9bnrd any permanent refusal is final too (see
    test_9bnrd_*); only the M3U-link one carries ``refusal``."""

    @pytest.mark.asyncio
    async def test_another_400_is_final_but_carries_no_reason(self, db):
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(OTHER_BODY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == [{
            key: value for key, value in LEFT_GROUP.items() if key != "refusal"
        }]
        assert _status(db, execution_id) == "rolled_back"
        assert "hunter2" not in json.dumps(result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        _group_refusal(ASSOCIATION_BODY, status=500),
        BAD_GATEWAY,
    ], ids=["association-text-on-a-500", "network"])
    async def test_the_group_holds_the_run_open(self, db, error):
        execution_id = _record_run(db, created=[GROUP], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = error

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["failed_channels"] == [{
            "id": GROUP_ID, "name": "Sports",
            "error": f"Failed to delete the group {GROUP_ID} this run created",
        }]
        assert result["entities_not_reverted"] == []
        assert _status(db, execution_id) == "completed"
        assert _rollback_record(db, execution_id)[0] is True
        assert "hunter2" not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_a_channel_refused_with_the_group_text_gets_no_group_reason(self, db):
        """The reason is the group delete's; a channel delete refused with the
        same body is a plain permanent refusal."""
        channel = {"type": "channel", "id": 900, "name": "New Sports"}
        execution_id = _record_run(db, created=[channel], snapshot_channels=SNAPSHOT)
        client = FakeDispatcharr({CHANNEL: [10], 900: []}, existing_streams={10})
        request = httpx.Request("DELETE", "http://dispatcharr.test/api/channels/channels/900/")
        client.delete_channel.side_effect = httpx.HTTPStatusError(
            "400 Bad Request", request=request,
            response=httpx.Response(400, request=request, json=ASSOCIATION_BODY),
        )

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == [{
            "entityType": "channel", "entityId": 900, "entityName": "New Sports",
            "reason": "rejected", "statusCode": 400,
        }]
        assert _status(db, execution_id) == "rolled_back"
