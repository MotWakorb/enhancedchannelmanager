"""The MCP sync-target tools pass a backslash base URL to the backend, which refuses it (bead er5p5).

The refusal lives in one place, ``routers.sync_targets._refuse_new_base_url_shape``,
behind ``POST`` and ``PUT /api/sync-targets``. The tools send ``base_url`` as
given, so the backend sees exactly what the agent typed, and its 400 reaches
the caller.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

BACKSLASH_URL = "https://evil.example\\@b.example.com"
REFUSAL = (
    "base_url cannot contain a backslash (\\): a browser reads it as / and "
    "would show a different host than the one ECM connects to. Use / instead."
)


def _sync_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.sync_targets import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _refusal(method: str, path: str):
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(400, json={"detail": REFUSAL}, request=request)
    return _http_error(method, path, httpx.HTTPStatusError("400", request=request, response=response))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, path, prefix", [
    ("create_sync_target", {"name": "B", "base_url": BACKSLASH_URL},
     "POST", "/api/sync-targets", "Error creating sync target"),
    ("update_sync_target", {"target_id": 5, "base_url": BACKSLASH_URL},
     "PUT", "/api/sync-targets/5", "Error updating sync target 5"),
])
async def test_backslash_url_is_sent_verbatim_and_the_refusal_reaches_the_caller(
    tool, args, method, path, prefix,
):
    client = AsyncMock()
    client.call_endpoint.side_effect = _refusal(method, path)

    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        result = await _sync_mcp().call_tool(tool, args)

    assert client.call_endpoint.await_args.kwargs["body"]["base_url"] == BACKSLASH_URL
    text = result[0][0].text
    assert prefix in text
    assert "backslash" in text


def test_create_tool_documents_the_refused_shapes():
    tool = _sync_mcp()._tool_manager.get_tool("create_sync_target")
    assert "backslash" in tool.description
