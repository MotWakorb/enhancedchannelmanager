"""bead enhancedchannelmanager-cajrr: reorder_channel_groups and reset_channel_group_order.

PO decision 2026-12-28: every user-facing action gets MCP coverage. The tools
call ``POST /api/channel-groups/order`` (body ``group_ids`` only) and
``POST /api/channel-groups/order/reset`` (no body). Both overwrite the order of
every group, which is the category order IPTV apps show, so both are
DESTRUCTIVE: the first call is a mutation-free preview with a confirmation
token, like reorder_streams.
"""
import re
from unittest.mock import AsyncMock, patch

import pytest

from _endpoint_contracts import ENDPOINTS
from ecm_client import ContractError, ECMClient
from tools import register_all_tools
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _registry():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register_all_tools(mcp)
    return mcp


def _token(text):
    match = re.search(r"confirmation_token: ([^\s]+)", text)
    assert match, text
    return match.group(1)


def test_the_endpoints():
    order = ENDPOINTS["groups_order"]
    assert (order.method, order.path) == ("POST", "/api/channel-groups/order")
    assert order.request_fields == frozenset({"group_ids"})
    reset = ENDPOINTS["groups_order_reset"]
    assert (reset.method, reset.path) == ("POST", "/api/channel-groups/order/reset")
    assert reset.request_fields == frozenset()


@pytest.mark.asyncio
async def test_the_contract_refuses_any_other_field_before_the_request_leaves():
    with pytest.raises(ContractError):
        await ECMClient().call_endpoint(ENDPOINTS["groups_order"], body={"group_ids": [1], "sort_order": 1})


def test_both_tools_are_destructive():
    assert SAFETY_INVENTORY["reorder_channel_groups"] is ToolSafety.DESTRUCTIVE
    assert SAFETY_INVENTORY["reset_channel_group_order"] is ToolSafety.DESTRUCTIVE


@pytest.mark.asyncio
async def test_the_descriptions_state_the_effect():
    tools = {t.name: t for t in await _registry().list_tools()}
    assert "category order IPTV apps show" in tools["reorder_channel_groups"].description
    assert "hidden and empty ones included" in tools["reorder_channel_groups"].description
    assert "lowest channel number" in tools["reset_channel_group_order"].description


@pytest.mark.asyncio
async def test_reorder_previews_then_sends_only_group_ids():
    mcp = _registry()
    client = AsyncMock()
    client.call_endpoint.return_value = {"status": "saved", "group_ids": [2, 3, 1, 4, 5, 6]}
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        preview = (await mcp.call_tool("reorder_channel_groups", {"group_ids": [2, 3]}))[0][0].text
        assert "PREVIEW ONLY" in preview
        assert client.call_endpoint.await_count == 0
        result = await mcp.call_tool(
            "reorder_channel_groups", {"group_ids": [2, 3], "confirmation_token": _token(preview)},
        )
    endpoint = client.call_endpoint.await_args.args[0]
    assert endpoint.name == "groups_order"
    assert client.call_endpoint.await_args.kwargs == {"body": {"group_ids": [2, 3]}}
    assert result[0][0].text == "Saved the order of 6 channel groups: 2, 3, 1, 4, 5, 6."


@pytest.mark.asyncio
async def test_reset_previews_then_calls_the_route_with_no_body():
    mcp = _registry()
    client = AsyncMock()
    client.call_endpoint.return_value = {"status": "reset"}
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        preview = (await mcp.call_tool("reset_channel_group_order", {}))[0][0].text
        assert client.call_endpoint.await_count == 0
        result = await mcp.call_tool("reset_channel_group_order", {"confirmation_token": _token(preview)})
    assert client.call_endpoint.await_args.args[0].name == "groups_order_reset"
    assert client.call_endpoint.await_args.kwargs == {}
    assert "lowest channel number" in result[0][0].text


@pytest.mark.asyncio
async def test_an_empty_list_is_refused_without_a_call():
    mcp = _registry()
    client = AsyncMock()
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        preview = (await mcp.call_tool("reorder_channel_groups", {"group_ids": []}))[0][0].text
        result = await mcp.call_tool(
            "reorder_channel_groups", {"group_ids": [], "confirmation_token": _token(preview)},
        )
    assert "reset_channel_group_order" in result[0][0].text
    assert client.call_endpoint.await_count == 0


@pytest.mark.asyncio
async def test_an_install_with_more_than_500_groups_can_set_its_whole_order():
    """Integration check for build 0.19.0-0006. The destructive-batch cap (500)
    bounds how many targets one call may touch, but this tool always rewrites
    the rank of EVERY group whatever it lists (ECM sends Dispatcharr the
    complete order), so the cap bounded nothing and only stopped an install
    with 500+ groups from setting its whole order. Splitting the list, as the
    cap's refusal advised, does not give the same order either: each part is
    placed into the slots its own members hold."""
    mcp = _registry()
    client = AsyncMock()
    ids = list(range(600, 0, -1))
    client.call_endpoint.return_value = {"status": "saved", "group_ids": ids}
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        preview = (await mcp.call_tool("reorder_channel_groups", {"group_ids": ids}))[0][0].text
        assert "hard cap" not in preview, preview
        assert "PREVIEW ONLY" in preview
        assert client.call_endpoint.await_count == 0
        result = await mcp.call_tool(
            "reorder_channel_groups", {"group_ids": ids, "confirmation_token": _token(preview)},
        )
    assert client.call_endpoint.await_args.kwargs == {"body": {"group_ids": ids}}
    assert result[0][0].text.startswith("Saved the order of 600 channel groups")


@pytest.mark.asyncio
async def test_the_batch_cap_still_applies_to_other_destructive_tools():
    # Same module, same field name: the exemption is for one tool, not a field.
    mcp = _registry()
    client = AsyncMock()
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = (await mcp.call_tool("delete_orphaned_groups", {"group_ids": list(range(1, 601))}))[0][0].text
    assert "the hard cap is 500" in result, result
    assert client.call_endpoint.await_count == 0
