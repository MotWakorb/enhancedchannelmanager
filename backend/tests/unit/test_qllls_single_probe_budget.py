"""GH #1304, bead qllls: the single-stream probe answers inside the request budget.

Reported on v0.18.1 and reproduced on dev (0.19.0-0007) against Dispatcharr
0.35.1 with a synthetic provider whose URL answers 301 twice before an edge
serves MPEG-TS: POST /api/stream-stats/probe/{id} got a 504 from ECM's own
request budget (ECM_REQUEST_TIMEOUT_SECONDS, 30 s) whenever the probe ran
past it. The handler was not stopped: it ran on and kept its probe slot, so
with Max Concurrent 1 the next single probe waited behind it and 504'd too.
The bulk probe runs in the background with no budget and measured the same
streams. The route also paged through Dispatcharr's whole stream list on
every call to find one stream.

Here the provider is a fake transport under the real ``stream_request``
redirect loop and the real admission, bitrate and save paths; only ffprobe
(a subprocess) is faked. No network.
"""

import asyncio
import ipaddress
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import stream_prober
from models import StreamStats
from security import stream_outbound
from stream_prober import StreamProber

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

FIXTURES = Path(__file__).parents[1] / "fixtures"
STREAM_ID = 7
# Synthetic provider URL in the reported shape (credentials in the path are
# made up): 301 -> 301 -> tokenised edge.
PORTAL = "http://provider.example/live/example-user/fake-test-password/7.ts"
REDIRECT = "http://redirect.example/r/7.ts"
EDGE = "http://edge.example/edge/7.ts?token=synthetic"
FFPROBE_JSON = {
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 640,
                 "height": 360, "avg_frame_rate": "25/1"}],
    "format": {"format_name": "mpegts", "bit_rate": "900000"},
}
# The route's budget for these tests: limit = budget - 3 s headroom = 3 s
# (the probe's own phases here are 1 s + 1 s + 5 s margin = 7 s).
REQUEST_BUDGET = "6"
LIMIT = 3.0
# How long a test waits for the route before calling it a hang.
HANG = 8.0


class Provider301x2:
    """Fake provider: portal 301 -> redirector 301 -> edge with a chosen behaviour."""

    def __init__(self, edge: str = "fast", delay: float = 0.0):
        self.edge = edge
        self.delay = delay
        self.paths: list[str] = []
        self.edge_requests = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path.startswith("/live/"):
            return httpx.Response(301, headers={"Location": REDIRECT})
        if path.startswith("/r/"):
            return httpx.Response(301, headers={"Location": EDGE})
        self.edge_requests += 1
        if self.edge == "never_answers":
            await asyncio.Event().wait()
        if self.edge == "slow_headers":
            await asyncio.sleep(self.delay)
        if self.edge == "holds_open":
            async def live():
                yield b"\x47" + b"\x00" * 187
                await asyncio.Event().wait()
            return httpx.Response(200, headers={"Content-Type": "video/mp2t"}, content=live())
        return httpx.Response(200, headers={"Content-Type": "video/mp2t"},
                              content=b"\x47" + b"\x00" * 187)


@pytest.fixture
def provider(monkeypatch):
    """Install a Provider301x2 under every stream_request the probe makes."""
    fake = Provider301x2()
    real = stream_outbound.SSRFPinnedTransport

    def pinned(**kwargs):
        return real(inner_factory=lambda: httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(stream_outbound, "SSRFPinnedTransport", pinned)
    monkeypatch.setattr("security.ssrf._resolve",
                        lambda host, port: [ipaddress.ip_address("93.184.216.34")])
    return fake


@pytest.fixture
def prober(monkeypatch):
    monkeypatch.setenv("ECM_REQUEST_TIMEOUT_SECONDS", REQUEST_BUDGET)
    account = json.loads((FIXTURES / "bd_igqcy/dispatcharr_v0272_m3u_account.json").read_text())
    stream = {"id": STREAM_ID, "name": "Synthetic Redirect 7", "url": PORTAL,
              "m3u_account": account["id"]}
    client = AsyncMock()
    client.get_stream = AsyncMock(side_effect=lambda sid: dict(stream))
    client.get_streams = AsyncMock(return_value={"results": [dict(stream)], "next": None})
    client.get_m3u_accounts = AsyncMock(return_value=[account])
    client.get_channel_stats = AsyncMock(return_value={"channels": [], "count": 0})
    p = StreamProber(client, probe_timeout=1, bitrate_sample_duration=1,
                     parallel_probing_enabled=True, max_concurrent_probes=1,
                     probe_capacity_wait_timeout=300, probe_retry_count=0)
    p._run_ffprobe = AsyncMock(return_value=json.loads(json.dumps(FFPROBE_JSON)))
    p._push_stats_to_dispatcharr = AsyncMock()
    p._persist_probe_history = MagicMock()
    p._create_probe_notification = AsyncMock()
    p._update_probe_notification = AsyncMock()
    p._finalize_probe_notification = AsyncMock()
    monkeypatch.setattr("routers.stream_stats.ensure_prober", lambda: p)
    return p


async def post_probe(async_client):
    started = time.monotonic()
    response = await asyncio.wait_for(
        async_client.post(f"/api/stream-stats/probe/{STREAM_ID}"), timeout=HANG)
    return response, time.monotonic() - started


def saved_row(test_session):
    test_session.expire_all()
    return test_session.query(StreamStats).filter_by(stream_id=STREAM_ID).one_or_none()


# -- the reported shape ----------------------------------------------------

async def test_fast_301x2_edge_probes_and_saves(async_client, test_session, prober, provider):
    response, _elapsed = await post_probe(async_client)
    assert response.status_code == 200
    assert response.json()["probe_status"] == "success"
    # The bitrate sample followed both redirects to the edge.
    assert provider.paths[:3] == ["/live/example-user/fake-test-password/7.ts", "/r/7.ts", "/edge/7.ts"]
    assert saved_row(test_session).probe_status == "success"


async def test_edge_that_holds_the_connection_open_still_finishes(async_client, prober, provider):
    provider.edge = "holds_open"
    response, elapsed = await post_probe(async_client)
    assert response.status_code == 200
    assert response.json()["probe_status"] == "success"
    assert elapsed < LIMIT


async def test_edge_that_never_answers_returns_a_named_timeout_within_the_limit(
    async_client, test_session, prober, provider,
):
    provider.edge = "never_answers"
    response, elapsed = await post_probe(async_client)
    assert response.status_code == 200
    body = response.json()
    assert body["probe_status"] == "timeout"
    assert body["timed_out"] is True
    assert body["timeout_seconds"] == LIMIT
    assert "3-second single-stream probe limit" in body["error_message"]
    assert "example-user" not in json.dumps(body)
    # The limit plus a small margin, inside the 6 s request budget.
    assert LIMIT <= elapsed < LIMIT + 1.5
    # The request ran out of time, not the stream: nothing is saved as a strike.
    assert saved_row(test_session) is None


async def test_timeout_keeps_the_earlier_result(async_client, test_session, prober, provider):
    test_session.add(StreamStats(stream_id=STREAM_ID, stream_name="Synthetic Redirect 7",
                                 probe_status="success", consecutive_failures=0))
    test_session.commit()
    provider.edge = "never_answers"
    response, _elapsed = await post_probe(async_client)
    assert response.json()["probe_status"] == "timeout"
    row = saved_row(test_session)
    assert row.probe_status == "success"
    assert row.consecutive_failures == 0


async def test_timed_out_probe_releases_its_slot_so_the_next_probe_runs(
    async_client, prober, provider,
):
    """The reported ~50% pattern: a probe left running blocked the next one."""
    provider.edge = "never_answers"
    first, _ = await post_probe(async_client)
    assert first.json()["probe_status"] == "timeout"
    assert prober._probe_account_connections == {}
    assert prober._probe_profile_connections == {}
    assert not prober._probe_tasks
    provider.edge = "fast"
    second, elapsed = await post_probe(async_client)
    assert second.json()["probe_status"] == "success"
    assert elapsed < LIMIT


async def test_slow_media_cleanup_delays_the_answer_by_at_most_the_cleanup_wait(
    async_client, monkeypatch, prober, provider,
):
    """The answer waits SINGLE_PROBE_CLEANUP_WAIT_SECONDS at most; the slot is
    held until the media has really unwound, then released."""
    monkeypatch.setattr(stream_prober, "SINGLE_PROBE_CLEANUP_WAIT_SECONDS", 0.5, raising=False)
    unwound = asyncio.Event()

    async def media_with_slow_cleanup(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(1.5)  # e.g. a subprocess slow to die
            unwound.set()
            raise

    prober._probe_stream_admitted = media_with_slow_cleanup
    response, elapsed = await post_probe(async_client)
    assert response.json()["probe_status"] == "timeout"
    assert LIMIT <= elapsed < LIMIT + 0.5 + 0.7
    # Still unwinding: its reservation is still counted.
    assert not unwound.is_set()
    assert prober._probe_account_connections == {11: 1}
    await asyncio.wait_for(unwound.wait(), timeout=HANG)
    for _ in range(50):
        if not prober._probe_account_connections:
            break
        await asyncio.sleep(0.02)
    assert prober._probe_account_connections == {}
    assert not prober._probe_tasks


async def test_busy_probe_slot_returns_the_named_skip_not_a_300s_wait(
    async_client, monkeypatch, prober, provider,
):
    monkeypatch.setattr(stream_prober, "SINGLE_PROBE_CAPACITY_WAIT_SECONDS", 0.5, raising=False)
    # Another probe holds the only slot (Max Concurrent 1).
    prober._probe_account_connections[11] = 1
    response, elapsed = await post_probe(async_client)
    body = response.json()
    assert body["probe_status"] == "skipped"
    assert body["error_message"] == "Probe skipped: global probe capacity is full"
    assert elapsed < 0.5 + 1.5
    prober._run_ffprobe.assert_not_awaited()


# -- the single route reads one stream ------------------------------------

async def test_single_probe_reads_one_stream_not_the_whole_catalog(async_client, prober, provider):
    response, _ = await post_probe(async_client)
    assert response.status_code == 200
    prober.client.get_streams.assert_not_awaited()
    prober.client.get_stream.assert_awaited_with(STREAM_ID)


async def test_stream_dispatcharr_does_not_have_is_404(async_client, prober, provider):
    request = httpx.Request("GET", "http://dispatcharr.invalid/api/channels/streams/7/")
    prober.client.get_stream = AsyncMock(side_effect=httpx.HTTPStatusError(
        "404", request=request, response=httpx.Response(404, request=request)))
    response, _ = await post_probe(async_client)
    assert response.status_code == 404
    assert response.json()["detail"] == "Stream not found"


async def test_unreadable_stream_is_502_not_stream_not_found(async_client, prober, provider):
    prober.client.get_stream = AsyncMock(side_effect=httpx.ConnectError("refused"))
    response, _ = await post_probe(async_client)
    assert response.status_code == 502
    assert response.json()["detail"] == "Could not read the stream from Dispatcharr"


# -- bulk is unchanged -------------------------------------------------------

async def test_bulk_probe_is_not_held_to_the_single_probe_limit(prober, provider, test_session,
                                                                async_client):
    """An edge slower than the single limit still measures in a bulk run."""
    provider.edge = "slow_headers"
    provider.delay = LIMIT + 0.5
    result = await asyncio.wait_for(
        prober.probe_streams_by_ids([STREAM_ID], allow_reorder_after_probe=False), timeout=HANG)
    assert result["success"] == 1
    assert result["failed"] == 0


# -- the limit -------------------------------------------------------------

@pytest.mark.parametrize(
    ("settings", "budget", "expected"),
    [
        # Defaults (probe 30 s, bitrate 10 s) under the default 30 s budget.
        ({}, 30.0, 27.0),
        # A long budget: the configured phases plus the 5 s margin.
        ({}, 600.0, 45.0),
        ({"use_resdet_for_resolution": True, "black_screen_detection_enabled": True,
          "black_screen_sample_duration": 5}, 600.0, 80.0),
        ({"probe_timeout": 5, "bitrate_sample_duration": 10}, 30.0, 20.0),
        # A budget too small for the headroom still allows one attempt.
        ({}, 2.0, 1.0),
    ],
)
async def test_single_probe_limit(settings, budget, expected):
    kwargs = {"probe_timeout": 30, "bitrate_sample_duration": 10, **settings}
    assert StreamProber(AsyncMock(), **kwargs).single_probe_limit(budget) == expected


# -- recorded Dispatcharr 0.35.1 shapes --------------------------------------

def recorded(label):
    shapes = json.loads((FIXTURES / "dispatcharr_v019_shapes_recorded.json").read_text())["shapes"]
    return shapes["stream_detail_for_single_probe"]["exchanges"][label]


async def test_recorded_stream_detail_is_the_row_the_list_route_served():
    detail = recorded("stream_detail")
    listed = recorded("streams_list_row")["body"]["results"][0]
    assert detail["status_code"] == 200
    for key in ("id", "name", "url", "m3u_account"):
        assert detail["body"][key] == listed[key]
    # Admission accepts the detail read as both the cached and the fresh row.
    fresh = StreamProber._validated_probe_stream(1, detail["body"], cached=listed)
    assert fresh["url"] == listed["url"]


async def test_recorded_missing_stream_is_a_404(async_client, prober, provider):
    missing = recorded("stream_detail_missing")
    request = httpx.Request("GET", "http://dispatcharr.invalid" + missing["path"])
    reply = httpx.Response(missing["status_code"], json=missing["body"], request=request)
    prober.client.get_stream = AsyncMock(side_effect=httpx.HTTPStatusError(
        "404", request=request, response=reply))
    response, _ = await post_probe(async_client)
    assert response.status_code == 404
