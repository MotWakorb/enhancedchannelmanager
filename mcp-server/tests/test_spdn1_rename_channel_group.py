"""bead enhancedchannelmanager-spdn1 (decision bof04 (b)): rename_channel_group.

The tool renames a channel group through ``PATCH /api/channel-groups/{group_id}``
and sends nothing but the name: the backend refuses MCP any other field, and
the endpoint contract's call-time guard refuses one before it leaves the tool.
"""
from unittest.mock import AsyncMock, patch

import pytest

from _endpoint_contracts import ENDPOINTS
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _make_mcp_and_register():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_groups import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def test_the_endpoint_sends_only_the_name():
    endpoint = ENDPOINTS["groups_update"]
    assert (endpoint.method, endpoint.path) == ("PATCH", "/api/channel-groups/{group_id}")
    assert endpoint.request_fields == frozenset({"name"})


def test_the_tool_is_classified_as_mutating():
    assert SAFETY_INVENTORY["rename_channel_group"] is ToolSafety.MUTATING


@pytest.mark.asyncio
async def test_rename_sends_the_name_and_reports_the_result():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 31, "name": "Sports"}

    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("rename_channel_group", {"group_id": 31, "name": "Sports"})

    client.call_endpoint.assert_awaited_once()
    endpoint = client.call_endpoint.await_args.args[0]
    kwargs = client.call_endpoint.await_args.kwargs
    assert endpoint.name == "groups_update"
    assert kwargs["path_args"] == {"group_id": 31}
    assert kwargs["body"] == {"name": "Sports"}
    text = result[0][0].text
    assert text == "Channel group 31 renamed to Sports."


@pytest.mark.asyncio
async def test_rename_reports_the_name_the_backend_returned():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 31, "name": "Sports HD"}

    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("rename_channel_group", {"group_id": 31, "name": "Sports"})

    assert result[0][0].text == "Channel group 31 renamed to Sports HD."


@pytest.mark.asyncio
async def test_rename_relays_a_refusal():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.side_effect = RuntimeError("403: refused")

    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("rename_channel_group", {"group_id": 31, "name": "Sports"})

    assert result[0][0].text == "Error renaming channel group 31: 403: refused"
