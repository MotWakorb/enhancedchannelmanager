"""The M3U account tools never print a provider credential (bead nqob0).

Since nqob0 the backend read gives the MCP service principal no password,
username or full server URL. These tools hold the same line for any response
that still carries them (an older backend, or auth off): a URL is printed with
its userinfo and credential-named query values masked, and the password and
username fields are never printed.
"""
from unittest.mock import AsyncMock, patch

import pytest

# Test-only values, built so no scanner reads them as a credential.
_STORED = "nqob0-" + "stored-" + "sentinel"
_QUERY = "nqob0-" + "query-" + "sentinel"
_USERINFO = "nqob0-" + "userinfo-" + "sentinel"
_USER = "nqob0-" + "subscriber"
_URL = f"http://{_USERINFO}@pl.nqob0.test/get.php?username={_USER}&password={_QUERY}"


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.m3u import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _account() -> dict:
    return {
        "id": 3,
        "name": "Provider",
        "account_type": "STD",
        "server_url": _URL,
        "username": _USER,
        "password": _STORED,
        "is_active": True,
    }


def _client() -> AsyncMock:
    async def call_endpoint(endpoint, **_kwargs):
        if endpoint.name in ("m3u_get_account", "m3u_update_account"):
            return _account()
        if endpoint.name == "m3u_list_providers":
            return [_account()]
        if endpoint.name == "streams_list":
            return {"count": 1, "results": []}
        return {}

    client = AsyncMock()
    client.call_endpoint.side_effect = call_endpoint
    return client


def _assert_no_credential(text: str) -> None:
    for value in (_STORED, _QUERY, _USERINFO, _USER):
        assert value not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), [
    ("get_m3u_account", {"account_id": 3}),
    ("list_m3u_accounts", {}),
    ("update_m3u_account", {"account_id": 3, "name": "Renamed"}),
], ids=["get", "list", "update"])
async def test_no_tool_prints_a_credential(tool, args):
    with patch("tools.m3u.get_ecm_client", return_value=_client()), \
         patch("tools.m3u._get_priorities", AsyncMock(return_value={})):
        result = await _mcp().call_tool(tool, args)

    _assert_no_credential(result[0][0].text)


@pytest.mark.asyncio
async def test_get_still_says_where_the_account_points():
    with patch("tools.m3u.get_ecm_client", return_value=_client()), \
         patch("tools.m3u._get_priorities", AsyncMock(return_value={})):
        result = await _mcp().call_tool("get_m3u_account", {"account_id": 3})

    url_line = next(line for line in result[0][0].text.splitlines() if "URL:" in line)
    assert "get.php" in url_line
