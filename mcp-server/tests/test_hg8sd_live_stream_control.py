"""bead enhancedchannelmanager-hg8sd: switch_to_next_stream and switch_to_stream.

PO decision 2026-12-28: full MCP access for live stream control. The tools call
``POST /api/stats/channels/{channel_id}/next-stream`` and ``/switch-stream``;
switch_to_stream sends ``stream_id`` and nothing else (the backend refuses
``url`` and every other field by name, and the endpoint contract's call-time
guard refuses one before it leaves the tool). Each description states the
effect on viewers plainly.
"""
from unittest.mock import AsyncMock, patch

import pytest

from _endpoint_contracts import ENDPOINTS
from ecm_client import ContractError, ECMClient
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _make_mcp_and_register():
    from mcp.server.fastmcp import FastMCP
    from tools.stats import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


CONFIRMED = {
    "status": "confirmed", "channel_id": 7, "stream_id": 12,
    "previous_stream_id": 11, "active_stream_id": 12, "message": "Switched to stream 12.",
}


def test_the_endpoints():
    nxt = ENDPOINTS["stats_next_stream"]
    assert (nxt.method, nxt.path) == ("POST", "/api/stats/channels/{channel_id}/next-stream")
    assert nxt.request_fields == frozenset()
    switch = ENDPOINTS["stats_switch_stream"]
    assert (switch.method, switch.path) == ("POST", "/api/stats/channels/{channel_id}/switch-stream")
    assert switch.request_fields == frozenset({"stream_id"})


@pytest.mark.asyncio
async def test_the_contract_refuses_url_before_the_request_leaves():
    with pytest.raises(ContractError):
        await ECMClient().call_endpoint(
            ENDPOINTS["stats_switch_stream"], path_args={"channel_id": 7},
            body={"stream_id": 12, "url": "http://provider.example.invalid/x.ts"},
        )


def test_both_tools_are_mutating_with_no_confirmation_step():
    assert SAFETY_INVENTORY["switch_to_next_stream"] is ToolSafety.MUTATING
    assert SAFETY_INVENTORY["switch_to_stream"] is ToolSafety.MUTATING


@pytest.mark.asyncio
async def test_the_descriptions_state_the_effect_plainly():
    mcp = _make_mcp_and_register()
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in ("switch_to_next_stream", "switch_to_stream"):
        description = tools[name].description
        assert "EFFECT: every viewer of the channel immediately starts watching" in description
        assert "never retried" in description
    assert "no way to play an arbitrary URL" in tools["switch_to_stream"].description


@pytest.mark.asyncio
async def test_next_stream_calls_the_route_and_reports_the_read_back():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.return_value = CONFIRMED
    with patch("tools.stats.get_ecm_client", return_value=client):
        result = await mcp.call_tool("switch_to_next_stream", {"channel_id": 7})
    endpoint = client.call_endpoint.await_args.args[0]
    kwargs = client.call_endpoint.await_args.kwargs
    assert endpoint.name == "stats_next_stream"
    assert kwargs["path_args"] == {"channel_id": 7}
    assert "body" not in kwargs
    assert client.call_endpoint.await_count == 1
    assert result[0][0].text == (
        "Stream switch confirmed: channel 7 is now playing stream 12 (was stream 11)."
    )


@pytest.mark.asyncio
async def test_switch_sends_only_the_stream_id():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.return_value = CONFIRMED
    with patch("tools.stats.get_ecm_client", return_value=client):
        result = await mcp.call_tool("switch_to_stream", {"channel_id": 7, "stream_id": 12})
    endpoint = client.call_endpoint.await_args.args[0]
    kwargs = client.call_endpoint.await_args.kwargs
    assert endpoint.name == "stats_switch_stream"
    assert kwargs["path_args"] == {"channel_id": 7}
    assert kwargs["body"] == {"stream_id": 12}
    assert "confirmed" in result[0][0].text


@pytest.mark.asyncio
async def test_an_unconfirmed_switch_is_reported_not_retried():
    mcp = _make_mcp_and_register()
    client = AsyncMock()
    client.call_endpoint.side_effect = RuntimeError(
        "POST /api/stats/channels/7/switch-stream -> HTTP 504 Gateway Timeout: "
        "{'status': 'unconfirmed', 'message': 'Dispatcharr did not confirm the switch'}"
    )
    with patch("tools.stats.get_ecm_client", return_value=client):
        result = await mcp.call_tool("switch_to_stream", {"channel_id": 7, "stream_id": 12})
    assert client.call_endpoint.await_count == 1
    text = result[0][0].text
    assert text.startswith("Error switching channel 7 to stream 12:")
    assert "unconfirmed" in text
