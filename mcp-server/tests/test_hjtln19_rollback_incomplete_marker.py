"""list_channel_pipeline_executions marks a run whose rollback is incomplete
and names what was left (bead enhancedchannelmanager-hjtln.19)."""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

FLAGGED = {
    "id": 41, "status": "completed", "created_at": "2026-12-07T10:00:00Z",
    "channels_created": 1, "has_snapshot": False,
    "rollback_incomplete": True,
    "rollback_not_reverted": {
        "streams_not_restored": [
            {"channelId": 3, "channelName": "ch-3", "streamId": 40, "reason": "remove_failed"},
        ],
        "entities_not_reverted": [
            {"entityType": "channel", "entityId": 900, "entityName": "New Sports",
             "reason": "delete_failed"},
        ],
        "failed_channels": [],
    },
}
PLAIN = {
    "id": 40, "status": "completed", "created_at": "2026-12-06T10:00:00Z",
    "channels_created": 0, "has_snapshot": True,
    "rollback_incomplete": False, "rollback_not_reverted": None,
}
SNAPSHOT_FLAGGED = {
    "id": 42, "status": "completed_with_errors", "created_at": "2026-12-07T11:00:00Z",
    "channels_created": 0, "has_snapshot": True,
    "rollback_incomplete": True,
    "rollback_not_reverted": {
        "streams_not_restored": [], "entities_not_reverted": [],
        "failed_channels": [{"id": 3, "name": "ch-3", "error": "Dispatcharr returned HTTP 502"}],
    },
}


async def _list(executions):
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    client = AsyncMock()
    client.call_endpoint.return_value = {"executions": executions}
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool("list_channel_pipeline_executions", {"limit": 10})
    return result[0][0].text


@pytest.mark.asyncio
async def test_an_incomplete_rollback_is_marked_with_what_was_left():
    text = await _list([FLAGGED, PLAIN])

    flagged_line = next(line for line in text.splitlines() if line.strip().startswith("#41"))
    assert "ROLLBACK INCOMPLETE" in flagged_line
    assert "rollback_channel_pipeline" in flagged_line
    assert "stream 40 still on ch-3 (remove_failed)" in text
    assert "channel New Sports (#900) not reverted (delete_failed)" in text

    plain_line = next(line for line in text.splitlines() if line.strip().startswith("#40"))
    assert "ROLLBACK INCOMPLETE" not in plain_line


@pytest.mark.asyncio
async def test_a_snapshot_run_asks_for_a_confirmed_retry_and_names_failed_channels():
    text = await _list([SNAPSHOT_FLAGGED])

    assert "ROLLBACK INCOMPLETE" in text
    assert "run rollback_channel_pipeline with confirm=true again" in text
    assert "channel ch-3 (#3) not restored: Dispatcharr returned HTTP 502" in text


@pytest.mark.asyncio
async def test_a_long_leftover_list_is_capped_with_a_count_of_the_rest():
    many = {
        **FLAGGED,
        "rollback_not_reverted": {
            "streams_not_restored": [
                {"channelId": 3, "channelName": "ch-3", "streamId": 100 + i,
                 "reason": "remove_failed"}
                for i in range(25)
            ],
            "entities_not_reverted": [],
            "failed_channels": [],
        },
    }

    text = await _list([many])

    assert "25 change(s) not reverted" in text
    assert text.count("still on ch-3") == 20
    assert "stream 119 still on ch-3" in text
    assert "stream 120 still on ch-3" not in text
    assert "... and 5 more" in text


@pytest.mark.asyncio
async def test_a_group_an_m3u_account_links_is_listed_with_the_reason():
    """Bead 3smia: the refusal reason is kept next to the left-over group."""
    flagged = {
        **FLAGGED,
        "rollback_not_reverted": {
            **FLAGGED["rollback_not_reverted"],
            "entities_not_reverted": [
                *FLAGGED["rollback_not_reverted"]["entities_not_reverted"],
                {"entityType": "group", "entityId": 77, "entityName": "Sports",
                 "reason": "rejected", "statusCode": 400,
                 "refusal": "m3u_account_linked"},
            ],
        },
    }

    text = await _list([flagged])

    assert (
        "group Sports (#77) not reverted (rejected: it is linked to an M3U account)"
    ) in text
