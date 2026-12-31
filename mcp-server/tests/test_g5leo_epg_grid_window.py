"""bead enhancedchannelmanager-g5leo: get_epg_grid can ask for a window and a profile."""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import ECMClient


def _register() -> FastMCP:
    from tools.epg import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


@pytest.mark.asyncio
async def test_default_call_sends_no_window():
    mcp = _register()
    client = AsyncMock()
    client.call_endpoint.side_effect = [[], {"count": 0, "results": []}]
    with patch("tools.epg.get_ecm_client", return_value=client):
        await mcp.call_tool("get_epg_grid", {})
    first = client.call_endpoint.await_args_list[0]
    assert first.args == (ENDPOINTS["epg_grid"],)
    assert "query" not in first.kwargs


@pytest.mark.asyncio
async def test_window_and_profile_are_sent_as_query():
    mcp = _register()
    client = AsyncMock()
    grid = [{"id": 1, "tvg_id": "x", "title": "Late Film",
             "start_time": "2027-01-02T22:00:00Z", "end_time": "2027-01-03T00:00:00Z"}]
    client.call_endpoint.side_effect = [grid, {"count": 0, "results": []}]
    with patch("tools.epg.get_ecm_client", return_value=client):
        result = await mcp.call_tool("get_epg_grid", {
            "start": "2027-01-02T18:00:00Z", "end": "2027-01-03T06:00:00Z", "channel_profile_id": 2,
        })
    first = client.call_endpoint.await_args_list[0]
    assert first.kwargs["query"] == {
        "start": "2027-01-02T18:00:00Z", "end": "2027-01-03T06:00:00Z", "channel_profile_id": 2,
    }
    assert "Late Film" in _text(result)
    assert "2027-01-02T22:00:00Z" in _text(result)


@pytest.mark.asyncio
async def test_the_contract_declares_every_parameter_the_tool_sends():
    """call_endpoint's subset guard would refuse an undeclared key."""
    client = ECMClient.__new__(ECMClient)
    client.get = AsyncMock(return_value=[])
    await client.call_endpoint(
        ENDPOINTS["epg_grid"],
        query={"start": "2027-01-02T00:00:00Z", "end": "2027-01-02T06:00:00Z", "channel_profile_id": 1},
    )
    client.get.assert_awaited_once_with(
        "/api/epg/grid", timeout=None,
        start="2027-01-02T00:00:00Z", end="2027-01-02T06:00:00Z", channel_profile_id=1,
    )


@pytest.mark.asyncio
async def test_an_older_dispatcharr_refusal_reaches_the_agent():
    mcp = _register()
    client = AsyncMock()
    client.call_endpoint.side_effect = RuntimeError(
        "409: Dispatcharr 0.28.2 serves only the default guide window, the last hour "
        "and the next 24 hours. Choosing another day or a channel profile needs "
        "Dispatcharr 0.31.0 or later."
    )
    with patch("tools.epg.get_ecm_client", return_value=client):
        result = await mcp.call_tool("get_epg_grid", {"start": "2027-01-02T00:00:00Z"})
    assert "0.31.0 or later" in _text(result)
