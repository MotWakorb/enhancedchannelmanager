"""bead enhancedchannelmanager-r8wd3: MCP reads and edits the stream-warning exclusions."""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import ECMClient
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _register() -> FastMCP:
    from tools.stream_warning_exclusions import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


VIEW = {
    "groups": [{"id": 12, "name": "Synth Events"}],
    "dropped": [{"id": 9, "name": "Gone", "reason": 'No channel group named "Gone" exists in Dispatcharr.'}],
}


@pytest.mark.asyncio
async def test_get_lists_groups_and_drop_notices():
    client = AsyncMock()
    client.call_endpoint.return_value = VIEW
    with patch("tools.stream_warning_exclusions.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_stream_warning_exclusions", {}))
    client.call_endpoint.assert_awaited_once_with(ENDPOINTS["stream_warning_exclusions_get"])
    assert "Synth Events (id=12)" in text
    assert "Gone (was id=9)" in text and "exists in Dispatcharr" in text


@pytest.mark.asyncio
async def test_update_sends_deltas():
    client = AsyncMock()
    client.call_endpoint.return_value = VIEW
    with patch("tools.stream_warning_exclusions.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool(
            "update_stream_warning_exclusions",
            {"add_group_ids": [12], "remove_group_ids": [13], "dismiss_dropped": True},
        ))
    client.call_endpoint.assert_awaited_once_with(
        ENDPOINTS["stream_warning_exclusions_update"],
        body={"add": [12], "remove": [13], "dismiss_dropped": True},
    )
    assert text.startswith("Saved.")


@pytest.mark.asyncio
async def test_update_with_nothing_sends_nothing():
    client = AsyncMock()
    with patch("tools.stream_warning_exclusions.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("update_stream_warning_exclusions", {}))
    client.call_endpoint.assert_not_awaited()
    assert text.startswith("Nothing to change")


@pytest.mark.asyncio
async def test_a_backend_refusal_reaches_the_agent():
    client = AsyncMock()
    client.call_endpoint.side_effect = RuntimeError(
        "400: No channel group with id 999 exists in Dispatcharr. Nothing was changed."
    )
    with patch("tools.stream_warning_exclusions.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("update_stream_warning_exclusions", {"add_group_ids": [999]}))
    assert "999" in text and "Nothing was changed" in text


@pytest.mark.asyncio
async def test_the_contract_accepts_what_the_tool_sends():
    client = ECMClient.__new__(ECMClient)
    client.put = AsyncMock(return_value=VIEW)
    await client.call_endpoint(
        ENDPOINTS["stream_warning_exclusions_update"], body={"add": [1], "remove": [2], "dismiss_dropped": True},
    )
    client.put.assert_awaited_once()


def test_safety_classification():
    assert SAFETY_INVENTORY["get_stream_warning_exclusions"] is ToolSafety.READ_ONLY
    assert SAFETY_INVENTORY["update_stream_warning_exclusions"] is ToolSafety.MUTATING
