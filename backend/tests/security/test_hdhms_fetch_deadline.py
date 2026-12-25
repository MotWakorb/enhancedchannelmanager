"""EPG and M3U source fetches have an overall deadline (bead hdhms).

``EPG_FETCH_TIMEOUT`` (read=120 s) and ``M3U_FETCH_TIMEOUT`` (read=60 s) are
per read: a server that sends one byte just inside the read timeout, forever,
held an LCN lookup, a guide migration preview or a stream-metadata read open
with no end (slowloris). Each fetch now has a wall-clock deadline over the
connect, the headers and the whole body
(``services.bounded_body.fetch_deadline``). When it passes the fetch fails
with fixed text naming the source and the connection is closed.

The deadline is the size cap read at a floor rate plus a start allowance,
never more than ten minutes: 160 s for an XMLTV header (25 MiB cap) and
600 s for a playlist (200 MiB cap). Tests shrink it to keep the run fast.

No real DNS or socket: the resolver is scripted and the provider is an httpx
transport stub that trickles its body.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import HTTPException

from services import bounded_body
from tests._outbound_pin_harness import install_resolver, socket_guard  # noqa: F401 -- fixture
from tests.security.test_nhwb1_m3u_epg_fetch_outbound_pin import (  # noqa: F401 -- fixtures
    EPG_HOST,
    M3U_BODY,
    PUBLIC_IP,
    XC_HOST,
    XC_PASSWORD,
    _stream_metadata,
    _xc_account,
    _xmltv,
    live_mode,
)


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""


class _TricklingProvider:
    """Serves each body one chunk every ``interval`` seconds; records the close."""

    def __init__(self):
        self.bodies: dict[str, list[bytes]] = {}
        self.interval = 0.0
        self.chunks_sent = 0
        self.closed = 0

    def transport_class(self):
        provider = self

        class Socket(httpx.AsyncBaseTransport):
            def __init__(self, *args, **kwargs):
                pass

            async def handle_async_request(self, request):
                host = request.headers.get("host", "").split(":")[0]
                chunks = provider.bodies[host]

                async def stream():
                    try:
                        for chunk in chunks:
                            await asyncio.sleep(provider.interval)
                            provider.chunks_sent += 1
                            yield chunk
                    finally:
                        provider.closed += 1

                return httpx.Response(200, content=stream(), request=request)

            async def aclose(self):
                return None

        return Socket


@pytest.fixture
def trickle(monkeypatch):
    from security import stream_outbound

    serving = _TricklingProvider()
    socket_class = serving.transport_class()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", socket_class)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", socket_class)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    return serving


# ---------------------------------------------------------------------------
# The deadline values
# ---------------------------------------------------------------------------

def test_the_deadline_is_the_cap_at_the_floor_rate_plus_the_start_allowance():
    from routers import epg, m3u

    assert bounded_body.FETCH_MIN_RATE_BYTES_PER_SECOND == 256 * 1024
    assert bounded_body.FETCH_START_ALLOWANCE_SECONDS == 60
    assert bounded_body.FETCH_MAX_DEADLINE_SECONDS == 600
    # 25 MiB at 256 KiB/s is 100 s, plus 60.
    assert epg.EPG_FETCH_DEADLINE_SECONDS == 160
    # 200 MiB at 256 KiB/s is 800 s, plus 60: held to the ten-minute ceiling.
    assert m3u.M3U_FETCH_DEADLINE_SECONDS == 600


@pytest.mark.parametrize("seconds,text", [(600, "10 minutes"), (160, "160 seconds"), (0.3, "0.3 seconds")])
def test_the_deadline_reads_as_operator_text(seconds, text):
    assert bounded_body.deadline_text(seconds) == text


@pytest.mark.asyncio
async def test_fetch_deadline_does_not_claim_a_timeout_it_did_not_cause():
    with pytest.raises(TimeoutError):
        async with bounded_body.fetch_deadline(5):
            raise TimeoutError("raised inside, not the deadline")


# ---------------------------------------------------------------------------
# M3U stream metadata
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_m3u_body_trickling_under_the_read_timeout_is_aborted_at_the_deadline(
    async_client, monkeypatch, trickle, live_mode,
):
    import routers.m3u as m3u

    monkeypatch.setattr(m3u, "M3U_FETCH_DEADLINE_SECONDS", 0.3)
    install_resolver(monkeypatch, [PUBLIC_IP])
    trickle.interval = 0.05  # far under the 60 s read timeout
    trickle.bodies[XC_HOST] = [b"#EXTM3U\n"] * 200  # 10 s at that rate

    started = asyncio.get_running_loop().time()
    response = await _stream_metadata(async_client, _xc_account())
    elapsed = asyncio.get_running_loop().time() - started

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' took longer than 0.3 "
        "seconds to send its playlist, so ECM stopped reading it."
    )
    assert XC_PASSWORD not in response.text
    assert elapsed < 2.0
    assert 0 < trickle.chunks_sent < 200
    assert trickle.closed == 1  # the body stream (the connection) was closed


@pytest.mark.asyncio
async def test_m3u_normal_body_completes_within_the_deadline(
    async_client, monkeypatch, trickle, live_mode,
):
    import routers.m3u as m3u

    monkeypatch.setattr(m3u, "M3U_FETCH_DEADLINE_SECONDS", 5)
    install_resolver(monkeypatch, [PUBLIC_IP])
    trickle.interval = 0.01
    trickle.bodies[XC_HOST] = [M3U_BODY.encode()[:40], M3U_BODY.encode()[40:]]

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 200, response.text
    assert response.json()["metadata"]["news.us"]["tvc-guide-stationid"] == "10101"


# ---------------------------------------------------------------------------
# XMLTV header (LCN lookups, guide migration)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_xmltv_header_trickling_under_the_read_timeout_is_aborted_at_the_deadline(
    monkeypatch, trickle, live_mode,
):
    import routers.epg as epg

    monkeypatch.setattr(epg, "EPG_FETCH_DEADLINE_SECONDS", 0.3)
    install_resolver(monkeypatch, [PUBLIC_IP])
    trickle.interval = 0.05
    trickle.bodies[EPG_HOST] = [b"<tv>"] + [b"<channel id='x'/>"] * 200

    with pytest.raises(HTTPException) as refused:
        await epg._read_xmltv_header(f"http://{EPG_HOST}/guide.xml", "EPG source 'Guide'")

    assert refused.value.status_code == 504
    assert refused.value.detail == (
        "EPG source 'Guide' took longer than 0.3 seconds to send its channel "
        "header, so ECM stopped reading it."
    )
    assert 0 < trickle.chunks_sent < 201
    assert trickle.closed == 1


@pytest.mark.asyncio
async def test_xmltv_header_normal_body_completes_within_the_deadline(
    monkeypatch, trickle, live_mode,
):
    import routers.epg as epg

    monkeypatch.setattr(epg, "EPG_FETCH_DEADLINE_SECONDS", 5)
    install_resolver(monkeypatch, [PUBLIC_IP])
    trickle.interval = 0.01
    body = _xmltv('<channel id="ESPN.us"><gnid>12345</gnid></channel>')
    trickle.bodies[EPG_HOST] = [body[:30], body[30:]]

    header = await epg._read_xmltv_header(f"http://{EPG_HOST}/guide.xml", "EPG source 'Guide'")

    assert b"<gnid>12345</gnid>" in header
