"""Bead enhancedchannelmanager-2eqie (GH #1223): the Create Channel event
date window is reachable over MCP.

The window is two keys on a create_channel action (``event_date_window``,
``event_lookahead_minutes``), so the existing rule create/update tools carry
it; no new tool or route. These tests pin that the tool description documents
the keys, that stringified values are coerced to the types the backend
validates strictly, and that the keys reach the outgoing request body through
a real ECMClient contract guard.
"""
import pytest
from unittest.mock import AsyncMock, patch

from ecm_client import ECMClient
from tools.channel_pipeline import _coerce_actions


def _register_and_get_mcp():
    from tools.channel_pipeline import register
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def test_create_tool_description_documents_the_window():
    tools = {t.name: t for t in _register_and_get_mcp()._tool_manager.list_tools()}
    description = tools["create_channel_pipeline_rule"].description
    assert "event_date_window" in description
    assert "event_lookahead_minutes" in description


def test_stringified_window_values_are_coerced():
    (action,) = _coerce_actions([{
        "type": "create_channel",
        "event_date_window": "false",
        "event_lookahead_minutes": "10080",
    }])
    assert action["event_date_window"] is False
    assert action["event_lookahead_minutes"] == 10080


@pytest.mark.asyncio
async def test_window_keys_reach_the_backend_body():
    mcp = _register_and_get_mcp()
    client = ECMClient()
    client.post = AsyncMock(return_value={"rule": {"id": 7}})
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool("create_channel_pipeline_rule", {
            "name": "Cycling",
            "conditions": [{"type": "stream_name_contains", "value": "Cycling"}],
            "actions": [{
                "type": "create_channel",
                "event_date_window": True,
                "event_lookahead_minutes": 20160,
            }],
        })
    assert "not in this endpoint's request_fields" not in str(result)
    (action,) = client.post.call_args.kwargs["json_data"]["actions"]
    assert action["event_date_window"] is True
    assert action["event_lookahead_minutes"] == 20160
