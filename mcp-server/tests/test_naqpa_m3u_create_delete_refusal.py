"""create_m3u_account and delete_m3u_account explain ECM's refusal (bead naqpa).

``POST /api/m3u/accounts`` and ``DELETE /api/m3u/accounts/{id}`` are on the
backend's ``MCP_REFUSED_TOOL_ROUTES``: the MCP key always gets 403. The tools
read that refusal by its HTTP status (not its wording), name the account,
say nothing was changed and point to M3U Manager. The delete preview names
the account; it used to print an always-empty ``url`` in parentheses.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

SECRET = "xc-password-value"


def _m3u_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.m3u import register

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
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _m3u_mcp().call_tool(tool, args)
    return result[0][0].text


def _assert_explains(text, account):
    assert account in text
    assert "Nothing was changed" in text
    assert "M3U Manager" in text
    assert SECRET not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    "The MCP service principal is not authorized for this operation; "
    "a human operator admin is required",
    # Read by status, not by wording.
    "some other wording",
])
async def test_create_refusal_names_the_account_and_points_to_m3u_manager(detail):
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/m3u/accounts", 403, detail)

    text = await _call("create_m3u_account", {
        "name": "Provider One", "url": "http://xc.example.com", "account_type": "XC",
        "username": "u", "password": SECRET,
    }, client)

    _assert_explains(text, "'Provider One'")
    assert text.startswith("ECM refused to add M3U account 'Provider One'")


@pytest.mark.asyncio
async def test_create_keeps_other_failures_as_errors():
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure(
        "POST", "/api/m3u/accounts", 502, "Dispatcharr is unreachable",
    )

    text = await _call("create_m3u_account", {"name": "Provider One", "url": "http://x"}, client)

    assert text.startswith("Error creating M3U account:")
    assert "M3U Manager" not in text


@pytest.mark.asyncio
async def test_delete_refusal_names_the_account_and_points_to_m3u_manager():
    client = AsyncMock()

    async def _endpoint(contract, **_kw):
        if contract.name == "m3u_delete_account":
            raise _http_failure("DELETE", "/api/m3u/accounts/5", 403, "refused")
        return {"id": 5, "name": "Provider One", "server_url": "http://x.example.com"}

    client.call_endpoint.side_effect = _endpoint

    text = await _call("delete_m3u_account", {"account_id": 5, "confirm": True}, client)

    _assert_explains(text, "'Provider One' (id=5)")
    assert text.startswith("ECM refused to delete M3U account 'Provider One' (id=5)")


@pytest.mark.asyncio
async def test_delete_refusal_still_explains_when_the_name_cannot_be_read():
    client = AsyncMock()
    client.call_endpoint.side_effect = [
        _http_failure("DELETE", "/api/m3u/accounts/5", 403, "refused"),
        _http_failure("GET", "/api/m3u/accounts/5", 404, "Not found"),
    ]

    text = await _call("delete_m3u_account", {"account_id": 5, "confirm": True}, client)

    _assert_explains(text, "M3U account 5")


@pytest.mark.asyncio
async def test_delete_preview_names_the_account_and_says_it_will_be_refused():
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 5, "name": "Provider One", "url": ""}

    text = await _call("delete_m3u_account", {"account_id": 5}, client)

    assert "'Provider One'" in text
    assert "()" not in text
    assert "M3U Manager" in text
    assert "refuses" in text


@pytest.mark.parametrize("tool", ["create_m3u_account", "delete_m3u_account"])
def test_descriptions_say_the_tool_is_refused_over_mcp(tool):
    description = _m3u_mcp()._tool_manager.get_tool(tool).description
    assert "NOT USABLE OVER MCP" in description
    assert "M3U Manager" in description
