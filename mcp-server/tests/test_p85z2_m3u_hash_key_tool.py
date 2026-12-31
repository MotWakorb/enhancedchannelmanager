"""MCP tool for bead p85z2: an M3U account's stream identity fields (hash_key).

``set_m3u_account_hash_key`` changes which fields identify an M3U account's
streams through ``PUT /api/m3u/accounts/{id}/hash-key`` (Policy: MCP has
full access). A rehash can merge and delete streams, so it is DESTRUCTIVE: the
first call is a mutation-free preview that names the account, its current
fields, the requested fields and the measured effect; the second call with the
token makes the change. Its description states the effect plainly.
"""
import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from tools import register_all_tools
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety

EFFECT = (
    "Dispatcharr recomputes the identity of every stream of this account at once (this "
    "account only). Streams keep their IDs and their channels unless two of them become "
    "identical under the new fields: Dispatcharr then merges them, deleting one and moving "
    "its channels to the one it keeps."
)


def _registry() -> FastMCP:
    mcp = FastMCP("p85z2-test")
    register_all_tools(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


def _token(text: str) -> str:
    match = re.search(r"confirmation_token: ([^\s]+)", text)
    assert match, text
    return match.group(1)


def _http_failure(method: str, path: str, status: int, detail: str):
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError(str(status), request=request, response=response)
    error = _http_error(method, path, cause)
    error.__cause__ = cause
    return error


# ---------------------------------------------------------------------------
# set_m3u_account_hash_key
# ---------------------------------------------------------------------------


def _hash_key_client(current="tvg_id,name", put_result=None, put_error=None):
    client = AsyncMock()
    state = {"current": current}

    async def _endpoint(contract, **kw):
        if contract.name == "m3u_get_account":
            return {"id": 5, "name": "Provider One", "hash_key": state["current"]}
        if contract.name == "m3u_account_options":
            return {"hash_key": {"supported": True, "reason": None, "global_default": "url",
                                 "fields": ["name", "url", "tvg_id", "m3u_id", "group"], "effect": EFFECT}}
        if contract.name == "m3u_set_hash_key":
            if put_error is not None:
                raise put_error
            return put_result or {
                "account_id": 5, "account_name": "Provider One",
                "previous_hash_key": state["current"], "hash_key": kw["body"]["hash_key"],
                "changed": True, "rehash_started": True, "effect": EFFECT,
            }
        raise AssertionError(f"unexpected call {contract.name}")

    client.call_endpoint.side_effect = _endpoint
    return client, state


def _writes(client):
    return [c for c in client.call_endpoint.await_args_list if c.args[0].method != "GET"]


def test_classified_destructive_with_plain_effect_in_the_description():
    assert SAFETY_INVENTORY["set_m3u_account_hash_key"] is ToolSafety.DESTRUCTIVE
    tool = _registry()._tool_manager._tools["set_m3u_account_hash_key"]
    description = tool.description
    assert "rehash" in description
    assert "merge" in description and "delete" in description
    assert "does not undo" in description
    assert "global default" in description
    assert "duplicates" in description


@pytest.mark.asyncio
async def test_first_call_previews_without_writing():
    mcp = _registry()
    client, _ = _hash_key_client()
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await mcp.call_tool("set_m3u_account_hash_key", {"account_id": 5, "fields": ["url"]})
    text = _text(result)
    assert "PREVIEW" in text
    assert "Provider One" in text
    assert "tvg_id,name" in text and '"requested_fields":"url"' in text
    assert "merges them" in text
    assert _writes(client) == []


@pytest.mark.asyncio
async def test_second_call_changes_it():
    mcp = _registry()
    client, _ = _hash_key_client()
    with patch("tools.m3u.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("set_m3u_account_hash_key", {"account_id": 5, "fields": ["url", "m3u_id"]})
        result = await mcp.call_tool("set_m3u_account_hash_key", {
            "account_id": 5, "fields": ["url", "m3u_id"], "confirmation_token": _token(_text(preview)),
        })
    writes = _writes(client)
    assert len(writes) == 1
    assert writes[0].kwargs["body"] == {"hash_key": "url,m3u_id"}
    assert writes[0].kwargs["path_args"] == {"account_id": 5}
    text = _text(result)
    assert "url,m3u_id" in text and "rehash" in text


@pytest.mark.asyncio
async def test_global_default_sends_null():
    mcp = _registry()
    client, _ = _hash_key_client()
    with patch("tools.m3u.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("set_m3u_account_hash_key", {"account_id": 5, "use_global_default": True})
        await mcp.call_tool("set_m3u_account_hash_key", {
            "account_id": 5, "use_global_default": True, "confirmation_token": _token(_text(preview)),
        })
    assert _writes(client)[0].kwargs["body"] == {"hash_key": None}


@pytest.mark.asyncio
async def test_drift_in_the_current_fields_invalidates_the_token():
    mcp = _registry()
    client, state = _hash_key_client()
    with patch("tools.m3u.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("set_m3u_account_hash_key", {"account_id": 5, "fields": ["url"]})
        state["current"] = "name"
        result = await mcp.call_tool("set_m3u_account_hash_key", {
            "account_id": 5, "fields": ["url"], "confirmation_token": _token(_text(preview)),
        })
    assert "drift" in _text(result).lower()
    assert _writes(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {"account_id": 5},
    {"account_id": 5, "fields": []},
    {"account_id": 5, "fields": ["url"], "use_global_default": True},
])
async def test_needs_exactly_one_choice(args):
    from tools.m3u import _hash_key_request

    with pytest.raises(ValueError):
        _hash_key_request(args.get("fields"), args.get("use_global_default", False))


@pytest.mark.asyncio
async def test_a_refusal_is_relayed():
    mcp = _registry()
    error = _http_failure(
        "PUT", "/api/m3u/accounts/5/hash-key", 409,
        "Dispatcharr is refreshing this M3U account. Nothing was changed.",
    )
    client, _ = _hash_key_client(put_error=error)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("set_m3u_account_hash_key", {"account_id": 5, "fields": ["url"]})
        result = await mcp.call_tool("set_m3u_account_hash_key", {
            "account_id": 5, "fields": ["url"], "confirmation_token": _token(_text(preview)),
        })
    assert "refreshing" in _text(result)
