"""set_m3u_account_priority explains ECM's refusal (bead 69z37).

M3U account priorities are an install-wide setting, and since 69z37 every
``POST /api/settings`` field is admin-only for writes. The MCP key is
non-admin on that endpoint whenever ECM authentication is enabled, so the
save gets 403. The tool reads that refusal by its HTTP status, names the
account, says nothing was changed and points to M3U Manager.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def _m3u_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.m3u import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _http_failure(method: str, path: str, status: int, detail: str):
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError(str(status), request=request, response=response)
    error = _http_error(method, path, cause)
    error.__cause__ = cause
    return error


def _client(post_error):
    client = AsyncMock()

    async def _endpoint(contract, **_kw):
        if contract.name == "m3u_get_account":
            return {"id": 5, "name": "Provider One"}
        return {"m3u_account_priorities": {}}

    client.call_endpoint.side_effect = _endpoint
    client.post.side_effect = post_error
    return client


async def _call(args, client):
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _m3u_mcp().call_tool("set_m3u_account_priority", args)
    return result[0][0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    "Only an administrator can change this setting: M3U account priorities. "
    "Nothing was saved. Ask an ECM administrator to make the change.",
    "some other wording",
])
async def test_refusal_names_the_account_and_points_to_m3u_manager(detail):
    client = _client(_http_failure("POST", "/api/settings", 403, detail))

    text = await _call({"account_id": 5, "priority": 10}, client)

    assert text.startswith("ECM refused to set the priority of M3U account 'Provider One' (id=5)")
    assert "Nothing was changed" in text
    assert "M3U Manager" in text


@pytest.mark.asyncio
async def test_other_failures_stay_errors():
    client = _client(_http_failure("POST", "/api/settings", 502, "upstream"))

    text = await _call({"account_id": 5, "priority": 10}, client)

    assert text.startswith("Error setting priority for M3U account 5")
    assert "M3U Manager" not in text


def test_description_says_the_write_is_refused_when_auth_is_enabled():
    description = _m3u_mcp()._tool_manager.get_tool("set_m3u_account_priority").description
    assert "REFUSED" in description
    assert "authentication is enabled" in description
    assert "M3U Manager" in description
