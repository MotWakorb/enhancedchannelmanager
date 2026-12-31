"""bead enhancedchannelmanager-cajrr: the Dispatcharr client's group reorder call.

``reorder_channel_groups`` goes through the real client to an
``httpx.MockTransport`` that replays the bodies recorded live from Dispatcharr
0.35.1 (``tests/fixtures/dispatcharr_v019_shapes_recorded.json`` ->
``channel_group_custom_and_order``). The 204 carries no body; a refusal raises
``httpx.HTTPStatusError`` so the router can map it.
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
async def test_reorder_sends_the_list_and_reads_no_body(make_client):
    recorded = _recorded("groups_reorder")
    client, seen = make_client(lambda request: _replay(recorded))
    assert await client.reorder_channel_groups([3, 4, 2, 5, 6, 1]) is None
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/api/channels/groups/reorder/")]
    assert json.loads(seen[0].content) == {"group_ids": [3, 4, 2, 5, 6, 1]}


@pytest.mark.asyncio
async def test_a_refused_reorder_raises(make_client):
    recorded = _recorded("groups_reorder_unknown_id")
    client, _ = make_client(lambda request: _replay(recorded))
    with pytest.raises(httpx.HTTPStatusError):
        await client.reorder_channel_groups([999999])


def test_recorded_the_category_order_iptv_apps_see_follows_the_saved_order():
    """The acceptance proof, recorded live on 0.35.1 through ECM's own routes:
    Xtream Codes get_live_categories follows each save, a reload, and a reset."""
    section = json.loads(FIXTURE.read_text())["shapes"]["channel_group_order_xc_categories"]
    assert section["provenance"] == "live"
    ex = section["exchanges"]

    def names(key):
        return [c["category_name"] for c in ex[key]["body"]]

    assert names("xc_categories_after_sports_first") == ["Synthetic Sports", "Synthetic News"]
    assert names("xc_categories_after_news_first") == ["Synthetic News", "Synthetic Sports"]
    assert names("xc_categories_reload_after_news_first") == ["Synthetic News", "Synthetic Sports"]
    # Reset: no rank, so the lowest channel number (Sports 101, News 201).
    assert names("xc_categories_after_reset") == ["Synthetic Sports", "Synthetic News"]
    # ECM sent the complete list each time, never just the two groups moved.
    assert sorted(ex["xc_categories_after_news_first"]["ecm_order"]) == [1, 2, 3, 4, 5]
