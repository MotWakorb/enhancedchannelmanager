"""The execution list and detail responses carry the incomplete-rollback
record (bead enhancedchannelmanager-hjtln.19)."""
from datetime import datetime

import pytest

from models import ChannelPipelineExecution

LEFT_STREAM = {"channelId": 3, "channelName": "ch-3", "streamId": 40, "reason": "remove_failed"}
FAILED_CHANNEL = {"id": 3, "name": "ch-3", "error": "Dispatcharr returned HTTP 502"}


def _execution(session, *, flagged):
    execution = ChannelPipelineExecution(
        rule_name="Sports", mode="execute", triggered_by="api",
        started_at=datetime.utcnow(), status="completed",
    )
    if flagged:
        execution.mark_rollback_incomplete(
            streams_not_restored=[LEFT_STREAM], failed_channels=[FAILED_CHANNEL],
        )
    session.add(execution)
    session.commit()
    session.refresh(execution)
    return execution


EXPECTED = {
    "streams_not_restored": [LEFT_STREAM],
    "entities_not_reverted": [],
    "failed_channels": [FAILED_CHANNEL],
}


class TestExecutionResponsesCarryTheFlag:

    @pytest.mark.asyncio
    async def test_the_list_carries_the_flag_and_what_was_left(self, async_client, test_session):
        flagged = _execution(test_session, flagged=True)
        plain = _execution(test_session, flagged=False)

        response = await async_client.get("/api/auto-creation/executions")

        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()["executions"]}
        assert rows[flagged.id]["rollback_incomplete"] is True
        assert rows[flagged.id]["rollback_not_reverted"] == EXPECTED
        assert rows[plain.id]["rollback_incomplete"] is False
        assert rows[plain.id]["rollback_not_reverted"] is None
        # No new status.
        assert rows[flagged.id]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_the_detail_carries_the_flag_and_what_was_left(self, async_client, test_session):
        flagged = _execution(test_session, flagged=True)

        response = await async_client.get(f"/api/auto-creation/executions/{flagged.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["rollback_incomplete"] is True
        assert data["rollback_not_reverted"] == EXPECTED
