"""create_channel_profile: a new profile with every channel, or with none (bead 2qhk4).

``POST /api/channel-profiles`` takes ``name`` and an optional ``start_empty``
(Dispatcharr 0.30+). Omitted, the profile enables every existing channel, as
profile creation always has. The tool reports how many channels the new
profile enables, read from what Dispatcharr returned, and relays ECM's 409
when this Dispatcharr cannot start a profile empty.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def _profiles_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.profiles import register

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


async def _call(args, client):
    with patch("tools.profiles.get_ecm_client", return_value=client):
        result = await _profiles_mcp().call_tool("create_channel_profile", args)
    return result[0][0].text


def _sent(client):
    call = client.call_endpoint.call_args
    return call.args[0].name, call.kwargs.get("body")


@pytest.mark.asyncio
async def test_omitted_sends_only_the_name_and_reports_every_channel():
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 3, "name": "Kids", "channels": [1, 2, 3, 4, 5]}

    text = await _call({"name": "Kids"}, client)

    assert _sent(client) == ("channel_profiles_create", {"name": "Kids"})
    assert "'Kids'" in text and "id=3" in text
    assert "5 channels enabled" in text


@pytest.mark.asyncio
async def test_start_empty_true_is_sent_and_reports_no_channels():
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 1, "name": "Kids", "channels": []}

    text = await _call({"name": "Kids", "start_empty": True}, client)

    assert _sent(client) == ("channel_profiles_create", {"name": "Kids", "start_empty": True})
    assert "no channels enabled" in text
    assert "apply_profile_to_channels" in text


@pytest.mark.asyncio
async def test_start_empty_false_is_sent_as_given():
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 2, "name": "Kids", "channels": [1]}

    await _call({"name": "Kids", "start_empty": False}, client)

    assert _sent(client) == ("channel_profiles_create", {"name": "Kids", "start_empty": False})


@pytest.mark.asyncio
async def test_an_empty_profile_that_came_back_full_is_called_out():
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 1, "name": "Kids", "channels": [1, 2]}

    text = await _call({"name": "Kids", "start_empty": True}, client)

    assert "2 channels enabled" in text
    assert "not empty" in text


@pytest.mark.asyncio
async def test_too_old_dispatcharr_is_relayed_and_nothing_created():
    reason = "Creating a channel profile with no channels needs Dispatcharr 0.30 or later; this Dispatcharr is 0.28.2."
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/channel-profiles", 409, reason)

    text = await _call({"name": "Kids", "start_empty": True}, client)

    assert "0.30" in text and "0.28.2" in text
    assert "Nothing was created" in text


@pytest.mark.asyncio
async def test_mcp_refusal_is_explained():
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/channel-profiles", 403, "refused")

    text = await _call({"name": "Kids"}, client)

    assert "Nothing was created" in text
    assert "Channel Profiles" in text


@pytest.mark.asyncio
async def test_other_failures_stay_errors():
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/channel-profiles", 400, "name exists")

    text = await _call({"name": "Kids"}, client)

    assert text.startswith("Error creating channel profile")


def test_description_states_the_default():
    description = _profiles_mcp()._tool_manager.get_tool("create_channel_profile").description
    assert "start_empty" in description
    assert "every" in description.lower()
