"""bead enhancedchannelmanager-7bn6e: the Dispatcharr client's custom-group calls.

``claim_custom_channel_group`` and ``unclaim_custom_channel_group`` go through the real client to an
``httpx.MockTransport`` that replays the bodies recorded live from Dispatcharr
0.35.1 (``tests/fixtures/dispatcharr_v019_shapes_recorded.json`` ->
``channel_group_custom_and_order``). A refusal raises ``httpx.HTTPStatusError``
so the router can map it.
"""

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"


def _recorded(exchange: str) -> dict:
    data = json.loads(FIXTURE.read_text())
    return data["shapes"]["channel_group_custom_and_order"]["exchanges"][exchange]


def _replay(recorded: dict) -> httpx.Response:
    if recorded["body"] is None:
        return httpx.Response(recorded["status_code"])
    return httpx.Response(recorded["status_code"], json=recorded["body"])


@pytest.fixture
def make_client():
    def _make(handler):
        seen = []

        def _record(request):
            seen.append(request)
            return handler(request)

        transport_client = httpx.AsyncClient(transport=httpx.MockTransport(_record))
        with patch("dispatcharr_client.httpx.AsyncClient", return_value=transport_client):
            client = DispatcharrClient(
                DispatcharrSettings(
                    url="http://dispatcharr.example.invalid",
                    auth_method="api_key",
                    dispatcharr_api_key="<synthetic-groups-key>",
                )
            )
        return client, seen

    return _make


@pytest.mark.asyncio
async def test_claim_posts_to_the_group_and_returns_the_group(make_client):
    recorded = _recorded("group_claim_custom")
    client, seen = make_client(lambda request: _replay(recorded))
    group = await client.claim_custom_channel_group(6)
    assert group["is_custom"] is True
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/api/channels/groups/6/claim-custom/")]
    assert seen[0].content in (b"", b"{}")


@pytest.mark.asyncio
async def test_unclaim_posts_to_the_group(make_client):
    recorded = _recorded("group_unclaim_custom_empty")
    client, seen = make_client(lambda request: _replay(recorded))
    group = await client.unclaim_custom_channel_group(6)
    assert group["is_custom"] is False
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/api/channels/groups/6/unclaim-custom/")]


@pytest.mark.asyncio
async def test_a_refused_unclaim_raises_with_the_status(make_client):
    recorded = _recorded("group_unclaim_custom_refused_has_channels")
    client, _ = make_client(lambda request: _replay(recorded))
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await client.unclaim_custom_channel_group(5)
    assert excinfo.value.response.status_code == 400


def test_recorded_a_claimed_empty_group_survives_an_m3u_refresh():
    """The acceptance proof, recorded live on 0.35.1: provider cleanup deleted the
    unclaimed empty group dropped from the playlist and kept the claimed one."""
    data = json.loads(FIXTURE.read_text())
    section = data["shapes"]["channel_group_custom_refresh_survival"]
    assert section["provenance"] == "live"
    exchanges = section["exchanges"]
    before = {g["name"]: g for g in exchanges["groups_list_before_refresh"]["body"]}
    after = {g["name"]: g for g in exchanges["groups_list_after_refresh"]["body"]}
    assert before["Synthetic Movies"]["is_custom"] is True
    assert before["Synthetic Movies"]["channel_count"] == 0
    assert before["Synthetic Weather"]["is_custom"] is False
    assert before["Synthetic Weather"]["channel_count"] == 0
    assert "Synthetic Weather" not in after
    assert after["Synthetic Movies"]["is_custom"] is True
    assert after["Synthetic Movies"]["m3u_accounts"] == []
