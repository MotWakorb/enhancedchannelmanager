"""update_m3u_account sends the backend's PATCH fields (bead lp8jp).

The tool sent ``url``, a legacy name the PATCH route forwards to Dispatcharr
as it is (only create turns it into ``server_url``), so a URL change never
landed. It had no ``password`` argument, so an Xtream Codes server URL
change could only meet the ekmum 400 ("send password with the new
server_url"). It printed the server URL.

What this pins:

* ``server_url`` and ``password`` are sent under the backend's names; the
  legacy ``url`` argument is sent as ``server_url``;
* the result names the account by its name and prints no URL, username or
  password;
* the backend refuses this route to the MCP service key (M3U account writes
  are a human operator's decision, ``MCP_REFUSED_TOOL_ROUTES``), and the
  tool says so in words and names the account and the UI path, instead of an
  HTTP status line.
"""
import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest

# Test-only values, built so no scanner reads them as a credential.
_TYPED = "lp8jp-" + "typed-" + "value"
_QUERY = "lp8jp-" + "query-" + "sentinel"
_USER = "lp8jp-" + "subscriber"
_URL = f"http://pl.lp8jp.test/get.php?username={_USER}&password={_QUERY}"


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.m3u import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _account() -> dict:
    return {
        "id": 3, "name": "Provider", "account_type": "STD", "server_url": _URL,
        "username": _USER, "is_active": True,
    }


def _client(update=None) -> AsyncMock:
    async def call_endpoint(endpoint, **_kwargs):
        if endpoint.name == "m3u_get_account":
            return _account()
        if endpoint.name == "m3u_update_account":
            if isinstance(update, BaseException):
                raise update
            return _account() if update is None else update
        return {}

    client = AsyncMock()
    client.call_endpoint.side_effect = call_endpoint
    return client


def _sent_body(client) -> dict:
    calls = [
        c for c in client.call_endpoint.await_args_list
        if c.args[0].name == "m3u_update_account"
    ]
    assert len(calls) == 1
    return calls[0].kwargs["body"]


async def _call(client, args) -> str:
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("update_m3u_account", args)
    return result[0][0].text


def _refusal() -> RuntimeError:
    """What ECMClient raises for the backend's 403 to the MCP service key."""
    path = "/api/m3u/accounts/3"
    request = httpx.Request("PATCH", f"http://ecm.test{path}")
    detail = ("The MCP service principal is not authorized for this operation; "
              "a human operator admin is required")
    response = httpx.Response(403, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError("403", request=request, response=response)
    error = RuntimeError(f"PATCH {path} -> HTTP 403 Forbidden: {detail}")
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
async def test_server_url_and_password_are_sent_under_the_backend_names():
    client = _client()
    await _call(client, {"account_id": 3, "server_url": "http://xc.lp8jp.test:8080",
                         "password": _TYPED})

    assert _sent_body(client) == {"server_url": "http://xc.lp8jp.test:8080", "password": _TYPED}


@pytest.mark.asyncio
async def test_the_legacy_url_argument_is_sent_as_server_url():
    client = _client()
    await _call(client, {"account_id": 3, "url": "http://xc.lp8jp.test:8080"})

    assert _sent_body(client) == {"server_url": "http://xc.lp8jp.test:8080"}


@pytest.mark.asyncio
async def test_the_result_names_the_account_and_prints_no_locator():
    client = _client()
    text = await _call(client, {"account_id": 3, "name": "Renamed", "password": _TYPED})

    assert "'Provider'" in text
    for value in (_TYPED, _QUERY, _USER):
        assert value not in text, text
    assert not re.search(r"[a-z]+://", text), text


@pytest.mark.asyncio
async def test_the_mcp_refusal_is_said_in_words_with_the_human_path():
    client = _client(update=_refusal())
    text = await _call(client, {"account_id": 3, "name": "Renamed"})

    assert "'Provider'" in text
    assert "human" in text.lower()
    assert "M3U Manager" in text
    assert "403" not in text
    assert "/api/" not in text


@pytest.mark.asyncio
async def test_another_error_is_still_reported():
    client = _client(update=RuntimeError(
        "PATCH /api/m3u/accounts/3 -> HTTP 400 Bad Request: The account password is "
        "required when changing its server URL: send password with the new server_url"
    ))
    text = await _call(client, {"account_id": 3, "server_url": "http://xc.lp8jp.test:9090"})

    assert "send password with the new server_url" in text
    assert "M3U Manager" not in text


@pytest.mark.asyncio
async def test_no_change_sends_nothing():
    client = _client()
    text = await _call(client, {"account_id": 3})

    assert text == "No changes specified."
    client.call_endpoint.assert_not_awaited()
