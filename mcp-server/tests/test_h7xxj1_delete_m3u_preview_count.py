"""delete_m3u_account's preview says how many auto-created channels go (bead h7xxj.1).

The preview reads ``GET /api/m3u/accounts/{id}/delete-preview``. It states
the count of channels Dispatcharr auto-created from the account (the delete
removes exactly those; channels made by hand are kept), and that ECM also
deletes the account's channel groups no other account uses. When the count
could not be taken it says "unknown", never 0. The delete itself stays
refused to the MCP key.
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


def _preview(status="counted", count=3, reason=None, names=("Alpha One", "Alpha Two", "Alpha Three")):
    return {
        "account_id": 5,
        "account_name": "Provider One",
        "auto_created_channels": {
            "status": status, "count": count, "sample_names": list(names), "reason": reason,
        },
        "deletes_orphaned_groups": True,
    }


def _client(preview):
    client = AsyncMock()

    async def _endpoint(contract, **_kw):
        if contract.name == "m3u_delete_preview":
            if isinstance(preview, Exception):
                raise preview
            return preview
        if contract.name == "m3u_get_account":
            return {"id": 5, "name": "Provider One"}
        raise AssertionError(f"unexpected call {contract.name}")

    client.call_endpoint.side_effect = _endpoint
    return client


async def _call(client, args=None):
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _m3u_mcp().call_tool("delete_m3u_account", args or {"account_id": 5})
    return result[0][0].text


def _names_called(client):
    return [c.args[0].name for c in client.call_endpoint.call_args_list]


@pytest.mark.asyncio
async def test_states_the_count_and_the_groups():
    client = _client(_preview())
    text = await _call(client)
    assert "'Provider One'" in text
    assert "3 channels Dispatcharr auto-created" in text
    assert "Alpha One" in text
    assert "made by hand are kept" in text
    assert "channel groups" in text and "no other M3U account" in text
    assert "refuses" in text and "M3U Manager" in text
    assert "m3u_delete_account" not in _names_called(client)


@pytest.mark.asyncio
async def test_one_channel_is_singular():
    text = await _call(_client(_preview(count=1, names=("Alpha One",))))
    assert "1 channel Dispatcharr auto-created" in text


@pytest.mark.asyncio
async def test_zero_is_said_as_none():
    text = await _call(_client(_preview(count=0, names=())))
    assert "no channels Dispatcharr auto-created" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("status,reason", [
    ("unavailable", "Dispatcharr did not return the count (HTTP 403)."),
    ("unsupported", "Counting ... needs Dispatcharr 0.35 or later; this Dispatcharr is 0.28.2."),
])
async def test_an_untaken_count_is_unknown_never_zero(status, reason):
    text = await _call(_client(_preview(status=status, count=None, reason=reason, names=())))
    assert "unknown" in text
    assert reason in text
    assert " 0 " not in text and "no channels" not in text


@pytest.mark.asyncio
async def test_a_failed_preview_still_names_the_account_and_says_unknown():
    client = _client(_http_failure("GET", "/api/m3u/accounts/5/delete-preview", 500, "boom"))
    text = await _call(client)
    assert "'Provider One'" in text
    assert "unknown" in text
    assert "M3U Manager" in text


@pytest.mark.asyncio
async def test_confirm_still_reports_the_refusal():
    client = AsyncMock()

    async def _endpoint(contract, **_kw):
        if contract.name == "m3u_delete_account":
            raise _http_failure("DELETE", "/api/m3u/accounts/5", 403, "refused")
        return {"id": 5, "name": "Provider One"}

    client.call_endpoint.side_effect = _endpoint
    text = await _call(client, {"account_id": 5, "confirm": True})
    assert text.startswith("ECM refused to delete M3U account 'Provider One' (id=5)")
