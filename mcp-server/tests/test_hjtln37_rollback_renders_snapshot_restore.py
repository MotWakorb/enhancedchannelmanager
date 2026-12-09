"""enhancedchannelmanager-hjtln.37 — rollback_channel_pipeline renders a
snapshot-restore response.

For a run with a pre-run snapshot, the backend /rollback endpoint reverts
through the snapshot restore and returns the restore shape
(``restored_channels`` / ``removed_channels`` plus ``failed_channels``,
``skipped_channels`` and ``dropped_references``). The rollback tool must show
all of it, the same way restore_channel_pipeline_snapshot does, and leave the
no-snapshot output as it was.
"""
import pytest
from unittest.mock import AsyncMock, patch


def _register():
    from tools.channel_pipeline import register
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


async def _call(tool: str, args: dict, response: dict) -> str:
    mcp = _register()
    mock_client = AsyncMock()
    mock_client.call_endpoint.return_value = response
    with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
        return _text(await mcp.call_tool(tool, args))


async def _rollback(response: dict) -> str:
    return await _call(
        "rollback_channel_pipeline", {"execution_id": 9, "confirm": True}, response
    )


GONE = {"id": 11, "name": "Gone Sports", "reason": "channel_deleted", "statusCode": 404}
FAILED = {"id": 12, "name": "Flaky", "error": "Dispatcharr returned an error (HTTP 503)."}
DROPPED = [
    {"id": 13, "name": "News", "field": "streams", "referenceId": 700, "result": "removed"},
    {"id": 14, "name": "Movies", "field": "channel_group_id", "referenceId": 5,
     "result": "kept_current"},
    {"id": 15, "name": "Kids", "field": "epg_data_id", "referenceId": 88,
     "result": "set_to_none"},
]


def _snapshot_response(**extra) -> dict:
    base = {
        "success": True,
        "execution_id": 9,
        "rule_name": "News Rule",
        "removed_channels": 2,
        "restored_channels": 5,
        "skipped_channels": [],
        "dropped_references": [],
        "failed_channels": [],
    }
    base.update(extra)
    return base


class TestSnapshotShapedRollback:

    @pytest.mark.asyncio
    async def test_failed_skipped_and_dropped_all_render(self):
        text = await _rollback(_snapshot_response(
            success=False,
            skipped_channels=[GONE],
            dropped_references=DROPPED,
            failed_channels=[FAILED],
        ))

        assert "5 channel(s) restored to their pre-run state" in text
        assert "2 run-created channel(s) deleted" in text
        assert "1 channel(s) skipped" in text
        assert "#11 Gone Sports" in text
        assert "3 reference(s) no longer in Dispatcharr" in text
        assert "#13 News: stream 700 removed" in text
        assert "#14 Movies: group 5 kept as current" in text
        assert "#15 Kids: EPG entry 88 set to none" in text
        assert "WARNING" in text and "1 channel(s) FAILED to restore" in text
        assert "#12 Flaky (Dispatcharr returned an error (HTTP 503).)" in text
        assert "re-running rollback_channel_pipeline is safe and idempotent" in text
        # Not the no-snapshot wording.
        assert "rolled back. " not in text

    @pytest.mark.asyncio
    async def test_a_clean_snapshot_rollback(self):
        text = await _rollback(_snapshot_response())

        assert text == (
            "Snapshot restore for execution 9: 5 channel(s) restored to their "
            "pre-run state, 2 run-created channel(s) deleted."
        )

    @pytest.mark.asyncio
    async def test_rollback_and_restore_tools_differ_only_in_the_retry_hint(self):
        response = _snapshot_response(
            skipped_channels=[GONE], dropped_references=DROPPED,
            failed_channels=[FAILED],
        )
        rolled = (await _rollback(response)).splitlines()
        restored = (await _call(
            "restore_channel_pipeline_snapshot",
            {"execution_id": 9, "confirm": True}, response,
        )).splitlines()

        assert len(rolled) == len(restored)
        assert rolled[:-1] == restored[:-1]
        assert "WARNING" in rolled[-1] and "WARNING" in restored[-1]
        assert "re-running the restore is safe and idempotent" in restored[-1]
        assert "re-running rollback_channel_pipeline is safe and idempotent" in rolled[-1]
        assert "the restore is" not in rolled[-1]
        # Everything after the hint (the failed-channel detail) is the same.
        assert rolled[-1].split("): ", 1)[1] == restored[-1].split("): ", 1)[1]

    @pytest.mark.asyncio
    async def test_a_snapshot_response_with_zero_restored_is_still_snapshot_shaped(self):
        text = await _rollback(_snapshot_response(
            removed_channels=0, restored_channels=0, skipped_channels=[GONE],
        ))

        assert text.startswith("Snapshot restore for execution 9: 0 channel(s) restored")
        assert "#11 Gone Sports" in text


class TestNoSnapshotRollbackUnchanged:

    @pytest.mark.asyncio
    async def test_clean_no_snapshot_output_is_exact(self):
        text = await _rollback({
            "success": True, "entities_removed": 3, "entities_restored": 0,
        })

        assert text == "Execution 9 rolled back. 3 channel(s) deleted."

    @pytest.mark.asyncio
    async def test_no_snapshot_with_restored_streams_output_is_exact(self):
        text = await _rollback({
            "success": True, "entities_removed": 1, "entities_restored": 2,
        })

        assert text == (
            "Execution 9 rolled back. 1 channel(s) deleted, 2 channel(s) restored "
            "to their pre-run stream sets (streams un-merged)."
        )

    @pytest.mark.asyncio
    async def test_incomplete_no_snapshot_output_is_exact(self):
        text = await _rollback({
            "success": False, "retryable": True,
            "entities_removed": 1, "entities_restored": 0,
        })

        assert text == (
            "Rollback of execution 9 is INCOMPLETE. The run was not marked rolled "
            "back; call rollback_channel_pipeline again to retry.\n"
            "1 channel(s) deleted."
        )
