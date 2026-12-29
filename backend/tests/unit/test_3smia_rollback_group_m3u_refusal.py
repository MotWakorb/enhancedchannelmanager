"""A rollback names the group Dispatcharr would not delete, and why
(bead enhancedchannelmanager-3smia).

Dispatcharr 0.33+ refuses ``DELETE /api/channels/groups/{id}/`` with 400
``{"error": "Cannot delete group with M3U account associations"}`` while an
M3U account links the group (bead iu79c). A group a pipeline run created and
an M3U refresh later linked therefore cannot be rolled back, and the rollback
reported only "rejected 400". The forward delete path already names the group
and the reason; the rollback now does too, as ``refusal: m3u_account_linked``.

Only that fixed, recognised reason is reported. Any other 4xx body stays out of
the result, as before.

Through the real ``rollback_execution`` and ``restore_snapshot``, with only
Dispatcharr faked.
"""
import json

import httpx
import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import _record_run
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _status, db,
)

GROUP_ID = 77
GROUP = {"type": "group", "id": GROUP_ID, "name": "Sports"}
ASSOCIATION_BODY = {"error": "Cannot delete group with M3U account associations"}
OTHER_BODY = {"error": "Refused by http://user:hunter2@provider.invalid/list"}


def _group_refusal(body) -> httpx.HTTPStatusError:
    request = httpx.Request(
        "DELETE", f"http://dispatcharr.test/api/channels/groups/{GROUP_ID}/"
    )
    response = httpx.Response(400, request=request, json=body)
    return httpx.HTTPStatusError("400 Bad Request", request=request, response=response)


class TestRollback:

    @pytest.mark.asyncio
    async def test_a_group_an_m3u_account_links_is_named_with_the_reason(self, db):
        execution_id = _record_run(db, created=[GROUP])
        client = FakeDispatcharr({}, existing_streams=set())
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["entities_not_reverted"] == [{
            "entityType": "group", "entityId": GROUP_ID, "entityName": "Sports",
            "reason": "rejected", "statusCode": 400,
            "refusal": "m3u_account_linked",
        }]
        # A refusal a retry cannot fix does not hold the run open.
        assert result["success"] is True
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_any_other_refusal_carries_no_reason_and_no_upstream_text(self, db):
        execution_id = _record_run(db, created=[GROUP])
        client = FakeDispatcharr({}, existing_streams=set())
        client.delete_channel_group.side_effect = _group_refusal(OTHER_BODY)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["entities_not_reverted"] == [{
            "entityType": "group", "entityId": GROUP_ID, "entityName": "Sports",
            "reason": "rejected", "statusCode": 400,
        }]
        dumped = json.dumps(result)
        assert "hunter2" not in dumped
        assert "Refused by" not in dumped

    @pytest.mark.asyncio
    async def test_a_channel_delete_is_never_given_the_group_reason(self, db):
        """The reason is the group delete's; a channel refused with the same
        body is reported as a plain refusal."""
        channel = {"type": "channel", "id": 900, "name": "New Sports"}
        execution_id = _record_run(db, created=[channel])
        client = FakeDispatcharr({900: []}, existing_streams=set())
        request = httpx.Request("DELETE", "http://dispatcharr.test/api/channels/channels/900/")
        client.delete_channel.side_effect = httpx.HTTPStatusError(
            "400 Bad Request", request=request,
            response=httpx.Response(400, request=request, json=ASSOCIATION_BODY),
        )

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert [e.get("refusal") for e in result["entities_not_reverted"]] == [None]


class TestSnapshotRestore:

    @pytest.mark.asyncio
    async def test_the_group_is_named_with_the_reason(self, db):
        execution_id = _record_run(
            db, created=[GROUP],
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}],
        )
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(ASSOCIATION_BODY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        # Since bead ew4p6 the refusal is final on the restore too: the group
        # is reported in the rollback's shape and holds nothing open.
        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == [{
            "entityType": "group", "entityId": GROUP_ID, "entityName": "Sports",
            "reason": "rejected", "statusCode": 400,
            "refusal": "m3u_account_linked",
        }]

    @pytest.mark.asyncio
    async def test_any_other_refusal_carries_no_reason_and_no_upstream_text(self, db):
        """Since bead 9bnrd any permanent refusal is final on the restore too."""
        execution_id = _record_run(
            db, created=[GROUP],
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}],
        )
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10})
        client.delete_channel_group.side_effect = _group_refusal(OTHER_BODY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["entities_not_reverted"] == [{
            "entityType": "group", "entityId": GROUP_ID, "entityName": "Sports",
            "reason": "rejected", "statusCode": 400,
        }]
        assert "hunter2" not in json.dumps(result)
        assert "Refused by" not in json.dumps(result)
