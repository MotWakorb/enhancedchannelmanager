"""ECM reads the channels an operator hid in Dispatcharr (bead 7kawe).

Dispatcharr 0.25 added ``Channel.hidden_from_output``. A hidden channel is
left out of M3U, EPG, HDHR and XC output, and Dispatcharr's channel list,
``ids`` and ``summary`` reads leave it out too unless the request sends
``visibility_filter=all`` (``apps/channels/api_views.py:1522`` in 0.35.1;
recorded live in the ``channel_hidden_from_output`` shape of
``tests/fixtures/dispatcharr_v019_shapes_recorded.json``). Retrieving the
channel by id still works.

ECM never sent the parameter, so a hidden channel did not exist as far as
ECM could tell: the Channel Pipeline's ``if_exists=skip`` could not see it
and created a duplicate, the next free number could land on its number, and
the prober skipped its streams.

The fake Dispatcharr below filters exactly as the recorded exchanges show,
so each test fails when the client omits the parameter and passes when it
sends it. No network: an ``httpx.MockTransport`` serves the requests.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_evaluator import StreamContext
from channel_pipeline_executor import ActionExecutor, ExecutionContext
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from stream_prober import StreamProber

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "dispatcharr_v019_shapes_recorded.json"
)

GROUP = {"id": 1, "name": "Synth Hidden Group"}
VISIBLE = {
    "id": 1, "name": "Synth Visible One", "channel_number": 701.0,
    "channel_group_id": 1, "streams": [11], "tvg_id": None,
    "hidden_from_output": False, "auto_created": True,
}
HIDDEN = {
    "id": 2, "name": "Synth Hidden One", "channel_number": 702.0,
    "channel_group_id": 1, "streams": [12], "tvg_id": None,
    "hidden_from_output": True, "auto_created": True,
}


class FakeDispatcharr:
    """The channel-list filtering Dispatcharr 0.35.1 applies, nothing more."""

    def __init__(self, channels):
        self.channels = channels
        self.list_queries: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/api/channels/groups/":
            return httpx.Response(200, json=[GROUP])
        if path == "/api/channels/channels/" and request.method == "GET":
            self.list_queries.append(query)
            visibility = query.get("visibility_filter", "active")
            rows = list(self.channels)
            if visibility == "hidden":
                rows = [c for c in rows if c["hidden_from_output"]]
            elif visibility != "all":
                rows = [c for c in rows if not c["hidden_from_output"]]
            if "channel_group" in query:
                rows = [
                    c for c in rows
                    if c["channel_group_id"] == GROUP["id"]
                    and query["channel_group"] == GROUP["name"]
                ]
            page = int(query.get("page", 1))
            size = int(query.get("page_size", 100))
            chunk = rows[(page - 1) * size: page * size]
            more = page * size < len(rows)
            return httpx.Response(200, json={
                "count": len(rows),
                "next": f"http://dispatcharr/next?page={page + 1}" if more else None,
                "previous": None,
                "results": chunk,
            })
        return httpx.Response(404, json={"detail": "Not found."})


def _client(fake: FakeDispatcharr) -> DispatcharrClient:
    client = DispatcharrClient(
        DispatcharrSettings(
            url="http://dispatcharr", auth_method="api_key", api_key="k"
        )
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return client


# ---------------------------------------------------------------------------
# The upstream fact, from the recorded 0.35.1 exchanges
# ---------------------------------------------------------------------------

def test_recorded_dispatcharr_leaves_hidden_channels_out_unless_asked():
    shape = json.loads(FIXTURE.read_text())["shapes"]["channel_hidden_from_output"]
    ex = shape["exchanges"]
    assert ex["channel_patch_hidden_true"]["body"]["hidden_from_output"] is True

    default_names = {c["name"] for c in ex["channels_list_default"]["body"]["results"]}
    all_names = {c["name"] for c in ex["channels_list_visibility_all"]["body"]["results"]}
    assert "Synth Hidden One" not in default_names
    assert "Synth Hidden One" in all_names
    assert ex["channels_list_visibility_all"]["body"]["count"] == 2
    # The filter combines with ECM's group filter.
    assert ex["channels_list_group_filter_all"]["body"]["count"] == 2
    # Any value other than all/hidden is read as "active".
    assert ex["channels_list_visibility_unknown_value"]["body"]["count"] == 1
    # By id the hidden channel is still reachable.
    assert ex["channel_get_hidden_by_id"]["body"]["hidden_from_output"] is True


# ---------------------------------------------------------------------------
# DispatcharrClient.get_channels
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_channels_asks_for_hidden_channels_by_default():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client = _client(fake)
    try:
        page = await client.get_channels(page=1, page_size=100)
    finally:
        await client._client.aclose()

    assert fake.list_queries[-1]["visibility_filter"] == "all"
    assert {c["id"] for c in page["results"]} == {1, 2}
    hidden = next(c for c in page["results"] if c["id"] == 2)
    assert hidden["hidden_from_output"] is True


@pytest.mark.asyncio
async def test_get_channels_group_filter_still_includes_hidden_channels():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client = _client(fake)
    try:
        page = await client.get_channels(channel_group=GROUP["id"])
    finally:
        await client._client.aclose()

    query = fake.list_queries[-1]
    assert query["channel_group"] == GROUP["name"]
    assert query["visibility_filter"] == "all"
    assert page["count"] == 2


@pytest.mark.asyncio
async def test_get_channels_can_still_ask_for_visible_channels_only():
    """The explicit opt-out for a reader that mirrors downstream output."""
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client = _client(fake)
    try:
        page = await client.get_channels(include_hidden=False)
    finally:
        await client._client.aclose()

    assert fake.list_queries[-1]["visibility_filter"] == "active"
    assert [c["id"] for c in page["results"]] == [1]


# ---------------------------------------------------------------------------
# Channel Pipeline: existing-channel load, numbering, if_exists=skip
# ---------------------------------------------------------------------------

async def _loaded_executor(fake: FakeDispatcharr):
    client = _client(fake)
    engine = ChannelPipelineEngine(client)
    await engine._load_existing_data()
    executor = ActionExecutor(
        client,
        existing_channels=engine._existing_channels,
        existing_groups=engine._existing_groups,
    )
    return client, engine, executor


@pytest.mark.asyncio
async def test_pipeline_existing_channel_load_includes_a_hidden_channel():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client, engine, _ = await _loaded_executor(fake)
    await client._client.aclose()

    assert {c["id"] for c in engine._existing_channels} == {1, 2}


@pytest.mark.asyncio
async def test_pipeline_counts_a_hidden_channels_number_as_taken():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client, _, executor = await _loaded_executor(fake)
    await client._client.aclose()

    assert executor._is_channel_number_used(702)
    # 701 is the visible channel's, 702 the hidden one's: the next free
    # number from 701 is 703, never the hidden channel's 702.
    assert executor._get_next_channel_number("701") == 703


@pytest.mark.asyncio
async def test_pipeline_if_exists_skip_sees_a_hidden_channel():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client, _, executor = await _loaded_executor(fake)
    try:
        result = await executor.execute(
            {
                "type": "create_channel",
                "name_template": "{stream_name}",
                "if_exists": "skip",
                "group_id": GROUP["id"],
            },
            StreamContext(stream_id=12, stream_name="Synth Hidden One"),
            ExecutionContext(dry_run=True),
        )
    finally:
        await client._client.aclose()

    assert result.success, result.description
    assert result.skipped, result.description
    assert result.entity_id == HIDDEN["id"]


# ---------------------------------------------------------------------------
# Prober: the channel -> stream map
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prober_channel_map_includes_a_hidden_channels_streams():
    fake = FakeDispatcharr([VISIBLE, HIDDEN])
    client = _client(fake)
    try:
        prober = StreamProber(client)
        stream_ids, stream_to_channels, _ = await prober._fetch_channel_stream_ids()
    finally:
        await client._client.aclose()

    assert 12 in stream_ids
    assert "Synth Hidden One" in stream_to_channels[12]
