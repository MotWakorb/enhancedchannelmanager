"""bead enhancedchannelmanager-hg8sd: the Dispatcharr client's stream-switch calls.

``DispatcharrClient.next_stream`` and ``change_stream`` go through the real
client to an ``httpx.MockTransport``. They return ``(status_code, body)`` rather
than raising on a non-2xx answer, because the caller reads the outcome from the
status (502 owner failed, 504 owner never answered). ``change_stream`` sends
``stream_id`` and nothing else: upstream accepts a bare ``url`` too, and ECM
must never forward one.

The answers replayed here are the bodies recorded live from Dispatcharr 0.35.1
in ``tests/fixtures/dispatcharr_v019_shapes_recorded.json``.
"""

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
CHANNEL_UUID = "00000000-0000-4000-8000-0000000000a7"


def _recorded(section: str, exchange: str) -> dict:
    data = json.loads(FIXTURE.read_text())
    return data["shapes"][section]["exchanges"][exchange]


@pytest.fixture
def make_client():
    clients = []

    def _make(handler):
        seen = []

        def _record(request):
            seen.append(request)
            return handler(request)

        transport_client = httpx.AsyncClient(transport=httpx.MockTransport(_record))
        clients.append(transport_client)
        with patch("dispatcharr_client.httpx.AsyncClient", return_value=transport_client):
            client = DispatcharrClient(
                DispatcharrSettings(
                    url="http://dispatcharr.example.invalid",
                    auth_method="api_key",
                    dispatcharr_api_key="synthetic-switch-key",
                )
            )
        return client, seen

    yield _make


@pytest.mark.asyncio
async def test_change_stream_sends_only_the_stream_id(make_client):
    recorded = _recorded("proxy_stream_switch_live", "proxy_change_stream_success")
    client, seen = make_client(lambda request: httpx.Response(200, json=recorded["body"]))
    status, body = await client.change_stream(CHANNEL_UUID, 12)
    assert status == 200
    assert body == recorded["body"]
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url.path == f"/proxy/ts/change_stream/{CHANNEL_UUID}"
    assert json.loads(seen[0].content) == {"stream_id": 12}


@pytest.mark.asyncio
async def test_next_stream_posts_without_a_body(make_client):
    recorded = _recorded("proxy_stream_switch_live", "proxy_next_stream_success")
    client, seen = make_client(lambda request: httpx.Response(200, json=recorded["body"]))
    status, body = await client.next_stream(CHANNEL_UUID)
    assert status == 200
    assert body["new_stream_id"] == recorded["body"]["new_stream_id"]
    assert seen[0].url.path == f"/proxy/ts/next_stream/{CHANNEL_UUID}"
    assert seen[0].content == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 502, 504])
async def test_a_non_2xx_answer_is_returned_not_raised(make_client, status_code):
    recorded = _recorded("proxy_stream_switch_inactive_channel", "proxy_next_stream_inactive")
    client, _ = make_client(lambda request: httpx.Response(status_code, json=recorded["body"]))
    status, body = await client.next_stream(CHANNEL_UUID)
    assert status == status_code
    assert body == recorded["body"]


@pytest.mark.asyncio
async def test_a_non_json_answer_is_an_empty_body(make_client):
    client, _ = make_client(lambda request: httpx.Response(502, text="<html>bad gateway</html>"))
    status, body = await client.change_stream(CHANNEL_UUID, 12)
    assert status == 502
    assert body == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_uuid", ["../other", "42/other", "a?b=1", ""])
async def test_a_malformed_identifier_never_reaches_the_network(make_client, channel_uuid):
    client, seen = make_client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(ValueError):
        await client.next_stream(channel_uuid)
    with pytest.raises(ValueError):
        await client.change_stream(channel_uuid, 12)
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_id", [True, "12", 0, -1, None])
async def test_change_stream_requires_a_positive_integer(make_client, stream_id):
    client, seen = make_client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(ValueError):
        await client.change_stream(CHANNEL_UUID, stream_id)
    assert seen == []
