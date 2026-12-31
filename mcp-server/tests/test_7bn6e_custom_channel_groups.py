"""bead enhancedchannelmanager-7bn6e: claim_custom_channel_group and release_custom_channel_group.

PO decision 2026-12-28: every user-facing action gets MCP coverage. The tools
call ``POST /api/channel-groups/{group_id}/claim-custom`` and
``/release-custom`` with no body; the backend refuses any body field by name
and refuses a release while channels remain, naming them. The descriptions
state the effect ("kept on M3U refresh") rather than the flag.
"""
from unittest.mock import AsyncMock, patch

import pytest

from _endpoint_contracts import ENDPOINTS
from ecm_client import ContractError, ECMClient
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety

GROUP = {"id": 6, "name": "Synth Empty Group", "is_custom": True}


def _make_mcp_and_register():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_groups import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def test_the_endpoints_take_no_body_field():
    claim = ENDPOINTS["groups_claim_custom"]
    assert (claim.method, claim.path) == ("POST", "/api/channel-groups/{group_id}/claim-custom")
    assert claim.request_fields == frozenset()
    release = ENDPOINTS["groups_release_custom"]
    assert (release.method, release.path) == ("POST", "/api/channel-groups/{group_id}/release-custom")
    assert release.request_fields == frozenset()


@pytest.mark.asyncio
async def test_the_contract_refuses_a_body_field_before_the_request_leaves():
    with pytest.raises(ContractError):
        await ECMClient().call_endpoint(
            ENDPOINTS["groups_claim_custom"], path_args={"group_id": 6}, body={"name": "x"},
        )


def test_both_tools_are_mutating():
    assert SAFETY_INVENTORY["claim_custom_channel_group"] is ToolSafety.MUTATING
    assert SAFETY_INVENTORY["release_custom_channel_group"] is ToolSafety.MUTATING


@pytest.mark.asyncio
async def test_the_descriptions_state_the_effect():
    mcp = _make_mcp_and_register()
    tools = {t.name: t for t in await mcp.list_tools()}
    assert "Kept on M3U refresh" in tools["claim_custom_channel_group"].description
    assert "only an EMPTY group can be released" in tools["release_custom_channel_group"].description


@pytest.mark.asyncio
async def test_claim_calls_the_route_with_no_body():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.return_value = GROUP
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("claim_custom_channel_group", {"group_id": 6})
    endpoint = client.call_endpoint.await_args.args[0]
    kwargs = client.call_endpoint.await_args.kwargs
    assert endpoint.name == "groups_claim_custom"
    assert kwargs == {"path_args": {"group_id": 6}}
    assert result[0][0].text == "Channel group Synth Empty Group (id=6) is custom: kept on M3U refresh."


@pytest.mark.asyncio
async def test_a_refused_release_relays_the_named_channels():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.side_effect = RuntimeError(
        "POST /api/channel-groups/6/release-custom -> HTTP 409 Conflict: "
        "{'message': \"'Synth Empty Group' still has 2 channels: 'Synthetic Channel 00', "
        "'Synthetic Channel 01'.\"}"
    )
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("release_custom_channel_group", {"group_id": 6})
    text = result[0][0].text
    assert text.startswith("Error releasing channel group 6:")
    assert "Synthetic Channel 00" in text
    assert client.call_endpoint.await_count == 1
