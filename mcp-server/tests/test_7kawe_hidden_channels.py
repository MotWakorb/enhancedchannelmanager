"""A channel hidden in Dispatcharr is marked in MCP channel reads (bead 7kawe).

ECM now lists channels the operator hid in Dispatcharr (``hidden_from_output``
true: left out of M3U, EPG, HDHR and XC output). ``list_channels`` and
``get_channel`` say so in words, so an agent does not mistake a hidden channel
for one downstream clients can see. A channel without the field (an older
Dispatcharr) gets no marker.
"""
from unittest.mock import AsyncMock, patch

import pytest


def _mcp(module):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    module.register(mcp)
    return mcp


async def _call(tool, args, client):
    import tools.channels as channels

    with patch("tools.channels.get_ecm_client", return_value=client):
        result = await _mcp(channels).call_tool(tool, args)
    return result[0][0].text


CHANNELS = {
    "count": 3,
    "next": None,
    "results": [
        {"id": 1, "name": "Synth Visible One", "channel_number": 701,
         "streams": [11], "hidden_from_output": False},
        {"id": 2, "name": "Synth Hidden One", "channel_number": 702,
         "streams": [12], "hidden_from_output": True},
        {"id": 3, "name": "Synth Old Dispatcharr", "channel_number": 703,
         "streams": []},
    ],
}


@pytest.mark.asyncio
async def test_list_channels_marks_only_the_hidden_channel():
    client = AsyncMock()
    client.call_endpoint.return_value = CHANNELS
    text = await _call("list_channels", {}, client)

    lines = {line.split("): ")[1].split(" — ")[0]: line for line in text.splitlines()[1:]}
    assert "hidden in Dispatcharr" in lines["Synth Hidden One"]
    assert "hidden" not in lines["Synth Visible One"]
    assert "hidden" not in lines["Synth Old Dispatcharr"]


@pytest.mark.asyncio
async def test_compact_list_channels_has_a_hidden_column():
    client = AsyncMock()
    client.call_endpoint.return_value = CHANNELS
    text = await _call("list_channels", {"compact": True}, client)

    rows = text.splitlines()
    assert rows[0] == "number|id|name|streams|hidden"
    by_id = {row.split("|")[1]: row.split("|") for row in rows[1:]}
    assert by_id["2"][4] == "yes"
    assert by_id["1"][4] == ""
    assert by_id["3"][4] == ""


@pytest.mark.asyncio
async def test_get_channel_reports_hidden_in_dispatcharr():
    client = AsyncMock()
    client.call_endpoint.return_value = {
        "id": 2, "name": "Synth Hidden One", "channel_number": 702,
        "streams": [12], "hidden_from_output": True,
    }
    text = await _call("get_channel", {"channel_id": 2}, client)
    assert "Hidden in Dispatcharr: Yes" in text


@pytest.mark.asyncio
async def test_get_channel_without_the_field_reports_nothing():
    client = AsyncMock()
    client.call_endpoint.return_value = {
        "id": 3, "name": "Synth Old Dispatcharr", "channel_number": 703, "streams": [],
    }
    text = await _call("get_channel", {"channel_id": 3}, client)
    assert "Hidden" not in text
