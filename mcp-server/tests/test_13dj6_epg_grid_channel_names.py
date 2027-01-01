"""Bead enhancedchannelmanager-13dj6: get_epg_grid names the channel of each
programme.

Dispatcharr's guide grid rows carry ``tvg_id``, never ``channel_uuid``
(recorded from 0.29.0 and 0.35.1 in backend/tests/fixtures, and the 0.35.1
``EPGGridProgramSerializer``). A stored programme's ``tvg_id`` is the tvg_id of
the EPG entry the channel is linked to; a channel without EPG gets generated
programmes whose ``tvg_id`` is the channel's uuid. The tool matched on
``channel_uuid`` only, so every row read "[Unknown]" and the channel_id filter
found nothing. Reproduced on a throwaway Dispatcharr 0.35.1 with a synthetic
XMLTV before this fix: 80 of 80 rows "[Unknown]", and "No EPG schedule data
available." for a channel that had programmes.
"""
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS

FIXTURES = Path(__file__).resolve().parents[2] / "backend" / "tests" / "fixtures"


def _recorded_rows() -> tuple[list[dict], list[dict]]:
    """(generated rows from 0.35.1, a stored-programme row)."""
    shapes = json.loads((FIXTURES / "dispatcharr_v019_shapes_recorded.json").read_text())
    generated = shapes["shapes"]["epg_grid_window"]["exchanges"]["epg_grid_default"]["body"]["data"]
    stored = json.loads((FIXTURES / "dispatcharr_epg_grid_recorded.json").read_text())
    return generated, stored["response"]["data"]


GENERATED, STORED = _recorded_rows()
GENERATED_UUID = GENERATED[0]["tvg_id"]
STORED_TVG_ID = STORED[0]["tvg_id"]


def _register() -> FastMCP:
    from tools.epg import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


def _client(grid: dict, channels: list[dict], epg_data: dict | None = None) -> AsyncMock:
    """ECM client whose calls are answered by endpoint name."""
    epg_data = epg_data or {}
    client = AsyncMock()

    async def call_endpoint(endpoint, query=None, path_args=None, body=None):
        if endpoint.name == "epg_grid":
            return grid
        if endpoint.name == "channels_list":
            return {"count": len(channels), "next": None, "results": channels}
        if endpoint.name == "epg_data_get":
            return epg_data[path_args["data_id"]]
        raise AssertionError(f"unexpected endpoint {endpoint.name}")

    client.call_endpoint.side_effect = call_endpoint
    return client


def _channel(cid, name, uuid, tvg_id=None, epg_data_id=None) -> dict:
    return {"id": cid, "name": name, "uuid": uuid, "tvg_id": tvg_id, "epg_data_id": epg_data_id}


@pytest.mark.asyncio
async def test_generated_programmes_are_named_by_channel_uuid_in_tvg_id():
    channels = [_channel(5, "Synth Radio One", GENERATED_UUID)]
    client = _client({"data": GENERATED}, channels)
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_epg_grid", {}))
    assert "[Synth Radio One]" in text
    assert "[Unknown]" not in text


@pytest.mark.asyncio
async def test_stored_programmes_are_named_by_the_channel_tvg_id():
    channels = [_channel(7, "Fixture Channel", "uuid-7", tvg_id=STORED_TVG_ID, epg_data_id=3)]
    client = _client({"data": STORED}, channels)
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_epg_grid", {}))
    assert "[Fixture Channel] Recorded Fixture Event" in text
    # The channel's own tvg_id was enough: no EPG entry was looked up.
    looked_up = [c.args[0].name for c in client.call_endpoint.await_args_list]
    assert "epg_data_get" not in looked_up


@pytest.mark.asyncio
async def test_a_channel_whose_tvg_id_differs_is_named_through_its_epg_entry():
    """A stored programme's tvg_id is the EPG entry's, which need not equal
    the channel's own tvg_id (the Guide tab follows epg_data_id for this)."""
    other_row = dict(STORED[0], id=2, tvg_id="synth.other", title="Other Event")
    channels = [
        _channel(7, "Fixture Channel", "uuid-7", tvg_id="something.else", epg_data_id=3),
        _channel(8, "Synth Other", "uuid-8", tvg_id="synth.other", epg_data_id=4),
    ]
    epg_data = {
        3: {"id": 3, "tvg_id": STORED_TVG_ID, "name": "Fixture"},
        4: {"id": 4, "tvg_id": "synth.other", "name": "Other"},
    }
    client = _client({"data": STORED + [other_row]}, channels, epg_data)
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_epg_grid", {}))
    assert "[Fixture Channel] Recorded Fixture Event" in text
    assert "[Synth Other] Other Event" in text
    looked_up = [
        c.kwargs.get("path_args", {}).get("data_id")
        for c in client.call_endpoint.await_args_list
        if c.args[0].name == "epg_data_get"
    ]
    # Channel 8's own tvg_id already names a programme, so only channel 7's
    # entry is fetched.
    assert looked_up == [3]


@pytest.mark.asyncio
async def test_channel_id_filter_keeps_that_channels_programmes():
    channels = [
        _channel(5, "Synth Radio One", GENERATED_UUID),
        _channel(7, "Fixture Channel", "uuid-7", tvg_id=STORED_TVG_ID),
    ]
    client = _client({"data": GENERATED + STORED}, channels)
    mcp = _register()
    with patch("tools.epg.get_ecm_client", return_value=client):
        stored_only = _text(await mcp.call_tool("get_epg_grid", {"channel_id": 7}))
        generated_only = _text(await mcp.call_tool("get_epg_grid", {"channel_id": 5}))
    assert "Recorded Fixture Event" in stored_only
    assert "Synth Radio One" not in stored_only
    assert f"EPG Schedule ({len(GENERATED)} programs)" in generated_only
    assert "Recorded Fixture Event" not in generated_only


@pytest.mark.asyncio
async def test_one_epg_entry_shared_by_two_channels_names_both():
    channels = [
        _channel(7, "Fixture East", "uuid-7", tvg_id=STORED_TVG_ID),
        _channel(9, "Fixture West", "uuid-9", tvg_id=STORED_TVG_ID),
    ]
    client = _client({"data": STORED}, channels)
    mcp = _register()
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await mcp.call_tool("get_epg_grid", {}))
        west = _text(await mcp.call_tool("get_epg_grid", {"channel_id": 9}))
    assert "[Fixture East, Fixture West]" in text
    assert "Recorded Fixture Event" in west


@pytest.mark.asyncio
async def test_an_unmatched_programme_shows_its_tvg_id_rather_than_unknown():
    client = _client({"data": STORED}, [])
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_epg_grid", {}))
    assert f"[{STORED_TVG_ID}]" in text
    assert "[Unknown]" not in text


@pytest.mark.asyncio
async def test_a_failed_epg_entry_lookup_still_returns_the_schedule():
    channels = [_channel(7, "Fixture Channel", "uuid-7", tvg_id="x", epg_data_id=3)]
    client = _client({"data": STORED}, channels)
    base = client.call_endpoint.side_effect

    async def failing(endpoint, **kwargs):
        if endpoint.name == "epg_data_get":
            raise RuntimeError("500: Internal server error")
        return await base(endpoint, **kwargs)

    client.call_endpoint.side_effect = failing
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool("get_epg_grid", {}))
    assert "Recorded Fixture Event" in text
    assert f"[{STORED_TVG_ID}]" in text


def test_the_epg_entry_contract_is_a_read_on_an_allowlisted_route():
    endpoint = ENDPOINTS["epg_data_get"]
    assert (endpoint.method, endpoint.path) == ("GET", "/api/epg/data/{data_id}")


@pytest.mark.asyncio
async def test_recorded_0351_rows_name_a_channel_linked_through_its_epg_entry():
    """The 0.35.1 capture: the channel's own tvg_id differs from its EPG
    entry's, and the stored programme carries the entry's."""
    shapes = json.loads((FIXTURES / "dispatcharr_v019_shapes_recorded.json").read_text())
    exchanges = shapes["shapes"]["epg_grid_channel_identity"]["exchanges"]
    grid = exchanges["epg_grid_rows_by_kind"]["body"]
    channel = exchanges["channel_linked_to_epg_entry"]["body"]
    entry = exchanges["epg_entry"]["body"]
    stored_row, generated_row = grid["data"]
    assert channel["tvg_id"] != entry["tvg_id"] == stored_row["tvg_id"]

    generated_owner = _channel(11, "Pipe Synth Sports", generated_row["tvg_id"])
    client = _client(grid, [channel, generated_owner], {channel["epg_data_id"]: entry})
    mcp = _register()
    with patch("tools.epg.get_ecm_client", return_value=client):
        text = _text(await mcp.call_tool("get_epg_grid", {}))
        filtered = _text(await mcp.call_tool("get_epg_grid", {"channel_id": channel["id"]}))
    assert f"[{channel['name']}] {stored_row['title']}" in text
    assert f"[Pipe Synth Sports] {generated_row['title']}" in text
    assert "EPG Schedule (1 programs)" in filtered
    assert stored_row["title"] in filtered
