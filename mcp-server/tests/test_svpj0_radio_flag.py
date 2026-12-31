"""The radio flag over MCP (bead svpj0).

``update_channel`` takes ``is_radio`` and sends it on ``PATCH
/api/channels/{id}`` (ECM moves it to the override of a channel Dispatcharr
auto-created). ``set_stream_radio`` sends only ``is_radio`` to ``PATCH
/api/streams/{id}/radio`` and relays ECM's refusal (a provider stream, an
older Dispatcharr) with the reason.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from _endpoint_contracts import ENDPOINTS


def _mcp(module):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    module.register(mcp)
    return mcp


def _http_failure(method: str, path: str, status: int, detail: str):
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError(str(status), request=request, response=response)
    error = _http_error(method, path, cause)
    error.__cause__ = cause
    return error


async def _call(module, patch_target, tool, args, client):
    with patch(patch_target, return_value=client):
        result = await _mcp(module).call_tool(tool, args)
    return result[0][0].text


def test_contracts_name_the_radio_fields():
    assert "is_radio" in ENDPOINTS["channels_update"].request_fields
    assert "effective_is_radio" not in ENDPOINTS["channels_update"].request_fields
    endpoint = ENDPOINTS["streams_set_radio"]
    assert (endpoint.method, endpoint.path) == ("PATCH", "/api/streams/{stream_id}/radio")
    assert endpoint.request_fields == frozenset({"is_radio"})


@pytest.mark.asyncio
async def test_update_channel_sends_is_radio_and_reports_the_effective_flag():
    import tools.channels as channels

    client = AsyncMock()
    client.call_endpoint.return_value = {
        "id": 7, "name": "Jazz", "channel_number": 5, "channel_group_id": 1,
        "is_radio": False, "effective_is_radio": True,
    }
    text = await _call(channels, "tools.channels.get_ecm_client", "update_channel",
                       {"channel_id": 7, "is_radio": True}, client)
    call = client.call_endpoint.call_args
    assert call.args[0].name == "channels_update"
    assert call.kwargs["body"] == {"is_radio": True}
    assert "radio=True" in text


@pytest.mark.asyncio
async def test_update_channel_without_is_radio_sends_no_flag():
    import tools.channels as channels

    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 7, "name": "Jazz", "channel_number": 5, "channel_group_id": 1}
    await _call(channels, "tools.channels.get_ecm_client", "update_channel",
                {"channel_id": 7, "tvg_id": "jazz.example"}, client)
    assert "is_radio" not in client.call_endpoint.call_args.kwargs["body"]


@pytest.mark.asyncio
async def test_update_channel_relays_a_radio_refusal():
    import tools.channels as channels

    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure(
        "PATCH", "/api/channels/7", 409,
        "Marking channels and streams as radio needs Dispatcharr 0.32 or later; this Dispatcharr is 0.31.0.",
    )
    text = await _call(channels, "tools.channels.get_ecm_client", "update_channel",
                       {"channel_id": 7, "is_radio": True}, client)
    assert "refused the radio flag" in text
    assert "Nothing was changed" in text


@pytest.mark.asyncio
async def test_set_stream_radio_sends_only_is_radio():
    import tools.streams as streams

    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 12, "name": "Synth Custom Radio", "is_radio": True}
    text = await _call(streams, "tools.streams.get_ecm_client", "set_stream_radio",
                       {"stream_id": 12, "is_radio": True}, client)
    call = client.call_endpoint.call_args
    assert call.args[0].name == "streams_set_radio"
    assert call.kwargs["path_args"] == {"stream_id": 12}
    assert call.kwargs["body"] == {"is_radio": True}
    assert "is now radio" in text


@pytest.mark.asyncio
async def test_set_stream_radio_relays_the_provider_stream_reason():
    import tools.streams as streams

    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure(
        "PATCH", "/api/streams/4/radio", 409,
        "This stream comes from an M3U provider. Dispatcharr sets its radio flag from the provider on every M3U refresh.",
    )
    text = await _call(streams, "tools.streams.get_ecm_client", "set_stream_radio",
                       {"stream_id": 4, "is_radio": True}, client)
    assert "M3U refresh" in text
    assert "Nothing was changed" in text
