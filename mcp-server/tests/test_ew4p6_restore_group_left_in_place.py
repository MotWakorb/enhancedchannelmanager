"""enhancedchannelmanager-ew4p6 — a snapshot restore names the group it left
in place because an M3U account links it.

The backend no longer lists that group in ``failed_channels`` (which would
tell the caller to retry, and no retry can delete it). It is in
``entities_not_reverted`` with ``refusal: "m3u_account_linked"``, the shape
the no-snapshot rollback uses, and the run completes. Both tools that render
a snapshot restore name the group and the reason, without a retry hint.
"""
import pytest
from unittest.mock import AsyncMock, patch


def _register():
    from tools.channel_pipeline import register
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(tool: str, response: dict) -> str:
    mcp = _register()
    mock_client = AsyncMock()
    mock_client.call_endpoint.return_value = response
    with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
        result = await mcp.call_tool(tool, {"execution_id": 9, "confirm": True})
    return result[0][0].text


LEFT_GROUP = {
    "entityType": "group", "entityId": 77, "entityName": "Sports",
    "reason": "rejected", "statusCode": 400, "refusal": "m3u_account_linked",
}


def _response(**extra) -> dict:
    base = {
        "success": True, "execution_id": 9, "rule_name": "News Rule",
        "removed_channels": 0, "restored_channels": 5,
        "skipped_channels": [], "dropped_references": [],
        "failed_channels": [], "entities_not_reverted": [LEFT_GROUP],
    }
    base.update(extra)
    return base


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["restore_channel_pipeline_snapshot", "rollback_channel_pipeline"])
async def test_the_group_is_named_with_the_reason_and_no_retry_hint(tool):
    text = await _call(tool, _response())

    assert text == (
        "Snapshot restore for execution 9: 5 channel(s) restored to their "
        "pre-run state, 0 run-created channel(s) deleted.\n"
        "1 run-created channel(s) or group(s) left in place because "
        "Dispatcharr refused to delete them (a retry cannot change that): "
        "group Sports (#77): Dispatcharr refused to delete it because it is "
        "linked to an M3U account (HTTP 400)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["restore_channel_pipeline_snapshot", "rollback_channel_pipeline"])
async def test_a_channel_refused_for_good_is_named_with_its_status(tool):
    """Bead 9bnrd: any permanent refusal leaves the entity in place."""
    channel = {
        "entityType": "channel", "entityId": 900, "entityName": "New Sports",
        "reason": "rejected", "statusCode": 422,
    }

    text = await _call(tool, _response(entities_not_reverted=[channel, LEFT_GROUP]))

    assert text.splitlines()[1] == (
        "2 run-created channel(s) or group(s) left in place because "
        "Dispatcharr refused to delete them (a retry cannot change that): "
        "channel New Sports (#900): Dispatcharr refused to delete it (HTTP 422); "
        "group Sports (#77): Dispatcharr refused to delete it because it is "
        "linked to an M3U account (HTTP 400)"
    )
    assert "re-running" not in text


@pytest.mark.asyncio
async def test_a_response_without_the_list_renders_as_before():
    """An older backend sends no ``entities_not_reverted``."""
    response = _response()
    del response["entities_not_reverted"]

    text = await _call("restore_channel_pipeline_snapshot", response)

    assert text == (
        "Snapshot restore for execution 9: 5 channel(s) restored to their "
        "pre-run state, 0 run-created channel(s) deleted."
    )
