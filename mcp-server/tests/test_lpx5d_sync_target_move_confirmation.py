"""list_sync_targets marks a moved target that waits for a human Apply (bead lpx5d).

A move sets ``destination_unconfirmed``; ECM then sends nothing to the new
host until an admin runs a preview and confirms Apply on the Settings card.
The MCP key can read sync targets but cannot write them or run sync tasks, so
the list says the target is waiting and where the next step happens.
"""
from unittest.mock import AsyncMock, patch

import pytest


def _sync_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.sync_targets import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


@pytest.mark.asyncio
async def test_the_list_marks_a_target_waiting_for_confirmation():
    client = AsyncMock()
    client.call_endpoint.return_value = [
        {"id": 1, "name": "Moved", "enabled": True, "base_url": "https://c.example.net",
         "destination_unconfirmed": True},
        {"id": 2, "name": "Steady", "enabled": True, "base_url": "https://b.example.com",
         "destination_unconfirmed": False},
    ]
    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        result = await _sync_mcp().call_tool("list_sync_targets", {})

    moved, steady = [line for line in result[0][0].text.splitlines() if "(id=" in line]
    assert "moved: waiting for an admin to confirm Apply" in moved
    assert "waiting" not in steady


def test_the_list_tool_says_where_apply_is_confirmed():
    tool = _sync_mcp()._tool_manager.get_tool("list_sync_targets")
    assert "Cross-Instance Sync" in tool.description
    assert "confirms Apply" in tool.description
