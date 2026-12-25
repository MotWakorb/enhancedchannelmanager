"""The sync-target write tools explain ECM's refusal (bead so7fl).

``POST``, ``PUT`` and ``DELETE /api/sync-targets[/{id}]`` are on the backend's
``MCP_REFUSED_TOOL_ROUTES``: the MCP key always gets 403. The tools' docstrings
and the MCP tool grid said they worked. They now read the refusal by its HTTP
status (the shared ``tools._mcp_refusal.is_mcp_refusal``, as the M3U account
tools do), name the target, say nothing was changed and point to the
Cross-Instance Sync card. Other failures keep the plain error.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

SECRET = "replica-password-value"
HUMAN_PATH = "Settings > Backup & Restore > Cross-Instance Sync"


def _sync_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.sync_targets import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _http_failure(method: str, path: str, status: int, detail: str):
    """The error ``ECMClient`` raises: a RuntimeError chained to the httpx error."""
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError(str(status), request=request, response=response)
    error = _http_error(method, path, cause)
    error.__cause__ = cause
    return error


async def _call(tool, args, client):
    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        result = await _sync_mcp().call_tool(tool, args)
    return result[0][0].text


def _assert_explains(text, label):
    assert label in text
    assert "Nothing was changed" in text
    assert HUMAN_PATH in text
    assert SECRET not in text


def _reads_then_refuses(method, path, *, name="Replica B"):
    """A client whose write is refused and whose read of target 5 succeeds."""
    client = AsyncMock()
    refusal = _http_failure(method, path, 403, "some other wording")

    async def call_endpoint(contract, **kwargs):
        if contract.method == "GET":
            return {"id": 5, "name": name, "base_url": "https://b.example.net"}
        raise refusal

    client.call_endpoint.side_effect = call_endpoint
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    "The MCP service principal is not authorized for this operation; "
    "a human operator admin is required",
    "some other wording",
])
async def test_create_refusal_names_the_target(detail):
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/sync-targets", 403, detail)

    text = await _call("create_sync_target", {
        "name": "Replica B", "base_url": "https://b.example.net",
        "credentials": {"username": "u", "password": SECRET},
    }, client)

    assert text.startswith("ECM refused to add sync target 'Replica B'")
    _assert_explains(text, "'Replica B'")


@pytest.mark.asyncio
async def test_update_refusal_names_the_target_it_reads_back():
    client = _reads_then_refuses("PUT", "/api/sync-targets/5")

    text = await _call("update_sync_target", {
        "target_id": 5, "credentials": {"username": "u", "password": SECRET},
    }, client)

    assert text.startswith("ECM refused to change sync target 'Replica B'")
    assert "Edit button" in text
    _assert_explains(text, "'Replica B'")


@pytest.mark.asyncio
async def test_update_refusal_falls_back_to_the_id_when_the_name_is_unreadable():
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("PUT", "/api/sync-targets/5", 403, "x")

    text = await _call("update_sync_target", {"target_id": 5, "enabled": False}, client)

    _assert_explains(text, "sync target 5")


@pytest.mark.asyncio
async def test_confirmed_delete_refusal_names_the_target():
    client = _reads_then_refuses("DELETE", "/api/sync-targets/5")

    text = await _call("delete_sync_target", {"target_id": 5, "confirm": True}, client)

    assert text.startswith("ECM refused to delete sync target 'Replica B'")
    _assert_explains(text, "'Replica B'")


@pytest.mark.asyncio
async def test_delete_preview_names_the_target_and_says_the_delete_is_refused():
    client = _reads_then_refuses("DELETE", "/api/sync-targets/5")

    text = await _call("delete_sync_target", {"target_id": 5}, client)

    assert "'Replica B'" in text
    assert "refuses this delete to the MCP key" in text
    assert HUMAN_PATH in text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, path, prefix", [
    ("create_sync_target", {"name": "B", "base_url": "https://b.example.net"},
     "POST", "/api/sync-targets", "Error creating sync target:"),
    ("update_sync_target", {"target_id": 5, "enabled": False},
     "PUT", "/api/sync-targets/5", "Error updating sync target 5:"),
    ("delete_sync_target", {"target_id": 5, "confirm": True},
     "DELETE", "/api/sync-targets/5", "Error deleting sync target 5:"),
])
async def test_other_failures_stay_errors(tool, args, method, path, prefix):
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure(method, path, 400, "base_url is invalid")

    text = await _call(tool, args, client)

    assert text.startswith(prefix)
    assert "Nothing was changed" not in text


def test_the_tools_say_they_are_refused():
    mcp = _sync_mcp()
    for name in ("create_sync_target", "update_sync_target", "delete_sync_target"):
        description = mcp._tool_manager.get_tool(name).description
        assert "MCP KEY" in description or "NOT USABLE OVER MCP" in description, name
        assert HUMAN_PATH in description.replace("\n        ", " "), name


def test_the_m3u_tools_and_the_sync_tools_share_one_refusal_check():
    from tools import m3u, sync_targets
    from tools._mcp_refusal import is_mcp_refusal

    assert m3u._is_mcp_refusal is is_mcp_refusal
    assert sync_targets.is_mcp_refusal is is_mcp_refusal
