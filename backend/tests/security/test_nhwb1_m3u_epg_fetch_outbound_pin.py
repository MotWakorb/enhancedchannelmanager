"""ECM's own M3U and EPG source fetches re-check the outbound policy (bead nhwb1).

Three places in ECM read a provider-supplied URL itself, rather than asking
Dispatcharr to:

* ``GET /api/m3u/accounts/{id}/stream-metadata`` reads the account's M3U
  playlist. For an Xtream Codes account the URL is built from the account's
  ``server_url`` and carries the username and password in its query.
* ``GET /api/epg/lcn`` and ``POST /api/epg/lcn/batch`` read XMLTV sources.
* The guide migration preview (``_load_xmltv_migration_index``) reads an
  XMLTV source's channel header.

Before this bead they used plain ``httpx.AsyncClient`` instances, the M3U one
with ``follow_redirects=True``: httpx resolved the provider's name itself, so a
name that answered public once and ``169.254.169.254`` (or loopback / LAN under
``public_only``) later got the request, and a redirect to the metadata address
was followed with no check. Every request and every redirect hop now goes
through ``security.stream_outbound.stream_request``: the pinned transport looks
the name up once under the live mode, checks every record, and connects to the
checked address.

No test here does real DNS or opens a socket off the host: the resolver is
scripted and the socket layer is replaced by :class:`_Provider`, which serves
canned answers keyed on the ``Host`` header and path.
"""
from __future__ import annotations

import ipaddress
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from security import ssrf, stream_outbound
from tests._outbound_pin_harness import install_resolver, socket_guard  # noqa: F401 -- fixture
from tests.security import test_credential_error_boundaries as _boundaries


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""


PUBLIC_IP = "93.184.216.34"
OTHER_PUBLIC_IP = "93.184.216.35"
XC_HOST = "xc.example.com"
XC_USERNAME = "nhwb1-xc-user-7d1f"
XC_PASSWORD = "nhwb1-xc-pass-c0a9"
XC_QUERY = f"username={XC_USERNAME}&password={XC_PASSWORD}&type=m3u_plus&output=ts"
M3U_BODY = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-id="news.us" tvc-guide-stationid="10101" group-title="News",News\n'
    "http://xc.example.com/live/u/p/1.ts\n"
)
EPG_HOST = "epg.example.com"


def _xmltv(channels: str) -> bytes:
    return (
        "<?xml version='1.0' encoding='UTF-8'?><tv>" + channels
        + "<programme start='x' channel='x'/></tv>"
    ).encode()


GNID_XML = _xmltv('<channel id="ESPN.us"><gnid>12345</gnid></channel>')


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class _Provider:
    """The socket layer, replaced: answers keyed on ``(Host, path)``.

    An answer is ``(status, headers, body)``; ``body`` is bytes or a list of
    byte chunks served as a stream (``chunks_sent`` counts what was read).
    """

    def __init__(self):
        self.answers: dict[tuple[str, str], tuple[int, dict, object]] = {}
        self.requests: list[httpx.Request] = []
        self.chunks_sent = 0

    def answer(self, host, path, status=200, headers=None, body=b""):
        self.answers[(host, path)] = (status, headers or {}, body)

    def redirect(self, host, path, location, status=302):
        self.answer(host, path, status, {"location": location})

    @property
    def connected_to(self) -> list[str]:
        return [r.url.host for r in self.requests]

    def transport_class(self):
        provider = self

        class Socket(httpx.AsyncBaseTransport):
            def __init__(self, *args, **kwargs):
                pass

            async def handle_async_request(self, request):
                provider.requests.append(request)
                key = (request.headers.get("host", "").split(":")[0], request.url.path)
                status, headers, body = provider.answers.get(key, (404, {}, b""))
                # Always a stream, as a real socket gives.
                if not isinstance(body, list):
                    body = [body]

                async def stream():
                    for chunk in body:
                        provider.chunks_sent += 1
                        yield chunk

                return httpx.Response(status, headers=headers, content=stream(), request=request)

            async def aclose(self):
                return None

        return Socket


@pytest.fixture
def provider(monkeypatch):
    """The provider's side of every connection ECM makes (no real socket)."""
    serving = _Provider()
    socket_class = serving.transport_class()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", socket_class)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", socket_class)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    return serving


@pytest.fixture
def live_mode(monkeypatch):
    """The live ``ssrf_outbound_mode`` as the chokepoint reads it; set ``.value``."""
    box = SimpleNamespace(value="lan_friendly")
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode=box.value),
    )
    return box


def _xc_account(name="Provider X", server_url=f"http://{XC_HOST}"):
    return {
        "id": 11,
        "name": name,
        "account_type": "XC",
        "server_url": server_url,
        "username": XC_USERNAME,
        "password": XC_PASSWORD,
    }


async def _stream_metadata(async_client, account):
    client = AsyncMock()
    client.get_m3u_account.return_value = account
    with patch("routers.m3u.get_client", return_value=client):
        return await async_client.get("/api/m3u/accounts/11/stream-metadata")


def _assert_no_credentials(*texts):
    for text in texts:
        assert XC_USERNAME not in text
        assert XC_PASSWORD not in text


# ECM's real console, ring and persistent log handlers, with the production
# record scrubbing.
log_outputs = _boundaries.log_outputs


@pytest.fixture
def logs(log_outputs, monkeypatch):
    """Everything ECM's real log handlers wrote, as one text.

    The httpx logger is at WARNING, as ``main`` sets it and as
    ``config.set_log_level`` keeps it at every level: its INFO request line
    quotes the URL unscrubbed, so it must stay off.
    """
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.WARNING)
    return lambda: "\n".join(log_outputs())


REFUSED_M3U = (
    "Failed to fetch M3U file: The address of M3U account 'Provider X', or an "
    "address it redirected to, is refused by the outbound address policy, so no "
    "connection was made."
)


# ---------------------------------------------------------------------------
# M3U stream metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ssrf_mode,denied", [
    ("public_only", "169.254.169.254"),
    ("public_only", "127.0.0.1"),
    ("lan_friendly", "169.254.169.254"),
])
async def test_m3u_rebind_between_fetches_is_refused_before_any_socket(
    async_client, monkeypatch, provider, live_mode, logs, ssrf_mode, denied,
):
    live_mode.value = ssrf_mode
    install_resolver(monkeypatch, [PUBLIC_IP], [denied])
    provider.answer(XC_HOST, "/get.php", body=M3U_BODY.encode())

    first = await _stream_metadata(async_client, _xc_account())
    second = await _stream_metadata(async_client, _xc_account())

    assert first.status_code == 200
    assert first.json()["metadata"]["news.us"]["tvc-guide-stationid"] == "10101"
    assert second.status_code == 502
    assert second.json()["detail"] == REFUSED_M3U
    # One connection, to the address the first lookup checked; none to the rebind.
    assert provider.connected_to == [PUBLIC_IP]
    assert provider.requests[0].headers["host"] == XC_HOST
    _assert_no_credentials(second.text, logs())


@pytest.mark.asyncio
async def test_m3u_redirect_to_the_metadata_address_is_refused(
    async_client, monkeypatch, provider, live_mode, logs,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(
        XC_HOST, "/get.php",
        f"http://169.254.169.254/latest/meta-data/?password={XC_PASSWORD}",
    )

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == REFUSED_M3U
    assert provider.connected_to == [PUBLIC_IP]
    _assert_no_credentials(response.text, logs())


@pytest.mark.asyncio
async def test_m3u_redirect_to_a_name_answering_loopback_is_refused_under_public_only(
    async_client, monkeypatch, provider, live_mode,
):
    live_mode.value = "public_only"
    install_resolver(monkeypatch, [PUBLIC_IP], ["127.0.0.1"])
    provider.redirect(XC_HOST, "/get.php", "http://edge.example.net/playlist.m3u")

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == REFUSED_M3U
    assert provider.connected_to == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_m3u_redirect_chain_to_public_addresses_is_followed_hop_by_hop(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP], [OTHER_PUBLIC_IP], [OTHER_PUBLIC_IP])
    provider.redirect(XC_HOST, "/get.php", "http://edge.example.net/a")
    provider.redirect("edge.example.net", "/a", "/b", status=301)
    provider.answer("edge.example.net", "/b", body=M3U_BODY.encode())

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 200
    assert response.json()["count"] == 1
    # Every hop connected to the address its own lookup checked, with its name in Host.
    assert provider.connected_to == [PUBLIC_IP, OTHER_PUBLIC_IP, OTHER_PUBLIC_IP]
    assert [r.headers["host"] for r in provider.requests] == [
        XC_HOST, "edge.example.net", "edge.example.net",
    ]


@pytest.mark.asyncio
async def test_m3u_redirect_chain_stops_at_the_hop_cap(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(XC_HOST, "/get.php", "/hop1")
    for hop in range(1, ssrf.MAX_REDIRECTS + 2):
        provider.redirect(XC_HOST, f"/hop{hop}", f"/hop{hop + 1}")

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' redirected more than "
        f"{ssrf.MAX_REDIRECTS} times, so ECM stopped following it."
    )
    # The first request and MAX_REDIRECTS hops; the hop past the cap is never sent.
    assert len(provider.requests) == ssrf.MAX_REDIRECTS + 1


@pytest.mark.asyncio
async def test_m3u_redirect_from_https_to_http_is_refused(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(XC_HOST, "/get.php", f"http://{XC_HOST}/plain.m3u")

    response = await _stream_metadata(async_client, _xc_account(server_url=f"https://{XC_HOST}"))

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' redirected from https "
        "to http, which the outbound address policy refuses, so no connection was made."
    )
    assert len(provider.requests) == 1


class _SlowResolver:
    """A resolver that blocks until released, as a dead DNS server does."""

    def __init__(self):
        self.release = threading.Event()

    def __call__(self, host, port):
        self.release.wait(30)
        return [ipaddress.ip_address(PUBLIC_IP)]


@pytest.mark.asyncio
async def test_m3u_lookup_failure_fails_closed_within_the_connect_timeout(
    async_client, monkeypatch, provider, live_mode,
):
    import routers.m3u as m3u

    resolver = _SlowResolver()
    monkeypatch.setattr(ssrf, "_resolve", resolver)
    monkeypatch.setattr(m3u, "M3U_FETCH_TIMEOUT", httpx.Timeout(10.0, connect=0.3))
    try:
        started = time.monotonic()
        response = await _stream_metadata(async_client, _xc_account())
        elapsed = time.monotonic() - started
    finally:
        resolver.release.set()

    assert elapsed < 0.3 + 0.7
    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: The address of M3U account 'Provider X', or of "
        "an address it redirected to, could not be resolved, so no connection was "
        "made. Check the address and DNS."
    )
    assert provider.requests == []


@pytest.mark.asyncio
async def test_m3u_provider_on_the_lan_works_under_lan_friendly(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, ["192.168.1.20"])
    provider.answer("xteve.lan", "/m3u/xteve.m3u", body=M3U_BODY.encode())
    account = {
        "id": 11, "name": "xTeVe", "account_type": "M3U",
        "server_url": "http://xteve.lan/m3u/xteve.m3u",
    }

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert provider.connected_to == ["192.168.1.20"]


@pytest.mark.asyncio
async def test_m3u_provider_on_the_lan_is_refused_under_public_only(
    async_client, monkeypatch, provider, live_mode,
):
    live_mode.value = "public_only"
    install_resolver(monkeypatch, ["192.168.1.20"])
    account = {
        "id": 11, "name": "xTeVe", "account_type": "M3U",
        "server_url": "http://xteve.lan/m3u/xteve.m3u",
    }

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 502
    assert "M3U account 'xTeVe'" in response.json()["detail"]
    assert "refused by the outbound address policy" in response.json()["detail"]
    assert provider.requests == []


@pytest.mark.asyncio
async def test_m3u_refusal_names_an_unnamed_account_in_words(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, ["169.254.169.254"])

    response = await _stream_metadata(async_client, _xc_account(name=""))

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "M3U account with no name" in detail
    assert "11" not in detail


# ---------------------------------------------------------------------------
# EPG: LCN lookups
# ---------------------------------------------------------------------------


def _epg_sources(*sources):
    client = AsyncMock()
    client.get_epg_sources.return_value = list(sources)
    return client


@pytest.mark.asyncio
async def test_lcn_lookup_refuses_a_rebound_source_and_names_it(
    async_client, monkeypatch, provider, live_mode,
):
    live_mode.value = "public_only"
    install_resolver(monkeypatch, ["127.0.0.1"])
    client = _epg_sources(
        {"id": 3, "name": "Guide", "source_type": "xmltv", "url": f"http://{EPG_HOST}/guide.xml"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "EPG source 'Guide'" in detail
    assert "refused by the outbound address policy" in detail
    assert provider.requests == []


@pytest.mark.asyncio
async def test_lcn_lookup_skips_a_refused_source_and_reads_the_next(
    async_client, monkeypatch, provider, live_mode,
):
    def resolve(host, port):
        answer = "169.254.169.254" if host == "evil.example" else PUBLIC_IP
        return [ipaddress.ip_address(answer)]

    monkeypatch.setattr(ssrf, "_resolve", resolve)
    provider.answer(EPG_HOST, "/guide.xml", body=GNID_XML)
    client = _epg_sources(
        {"id": 1, "name": "Evil", "source_type": "xmltv", "url": "http://evil.example/x.xml"},
        {"id": 2, "name": "Good", "source_type": "xmltv", "url": f"http://{EPG_HOST}/guide.xml"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})

    assert response.status_code == 200
    assert response.json() == {"tvg_id": "ESPN.us", "lcn": "12345", "source": "Good"}
    assert provider.connected_to == [PUBLIC_IP]  # one GET, to Good


@pytest.mark.asyncio
async def test_lcn_lookup_follows_a_redirect_only_to_an_allowed_address(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(EPG_HOST, "/guide.xml", "http://169.254.169.254/latest/meta-data/")
    client = _epg_sources(
        {"id": 3, "name": "Guide", "source_type": "xmltv", "url": f"http://{EPG_HOST}/guide.xml"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})

    assert response.status_code == 404
    assert "EPG source 'Guide'" in response.json()["detail"]
    assert "169.254.169.254" not in provider.connected_to


@pytest.mark.asyncio
async def test_lcn_lookup_follows_a_redirect_to_a_public_address(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(EPG_HOST, "/guide.xml", "/moved.xml")
    provider.answer(EPG_HOST, "/moved.xml", body=GNID_XML)
    client = _epg_sources(
        {"id": 3, "name": "Guide", "source_type": "xmltv", "url": f"http://{EPG_HOST}/guide.xml"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})

    assert response.status_code == 200
    assert response.json()["lcn"] == "12345"
    assert set(provider.connected_to) == {PUBLIC_IP}


@pytest.mark.asyncio
async def test_batch_lcn_reports_a_refused_source_by_name(
    async_client, monkeypatch, provider, live_mode,
):
    live_mode.value = "public_only"
    install_resolver(monkeypatch, ["10.0.0.8"])
    client = _epg_sources(
        {"id": 3, "name": "Tvheadend", "source_type": "xmltv", "url": "http://tvh.lan:9981/xmltv"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.post(
            "/api/epg/lcn/batch", json={"items": [{"tvg_id": "ESPN.us"}]},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["results"] == {}
    assert len(body["warnings"]) == 1
    assert "EPG source 'Tvheadend'" in body["warnings"][0]
    assert "refused by the outbound address policy" in body["warnings"][0]
    assert provider.requests == []


@pytest.mark.asyncio
async def test_batch_lcn_reads_a_lan_source_under_lan_friendly(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, ["10.0.0.8"])
    provider.answer("tvh.lan", "/xmltv", body=GNID_XML)
    client = _epg_sources(
        {"id": 3, "name": "Tvheadend", "source_type": "xmltv", "url": "http://tvh.lan:9981/xmltv"},
    )
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.post(
            "/api/epg/lcn/batch", json={"items": [{"tvg_id": "ESPN.us"}]},
        )

    assert response.status_code == 200
    assert response.json()["results"]["ESPN.us"]["lcn"] == "12345"
    assert "warnings" not in response.json()
    assert set(provider.connected_to) == {"10.0.0.8"}


@pytest.mark.asyncio
async def test_lcn_lookup_logs_no_source_credentials(
    async_client, monkeypatch, provider, live_mode, logs,
):
    install_resolver(monkeypatch, ["169.254.169.254"])
    url = f"http://{XC_HOST}/xmltv.php?{XC_QUERY}"
    client = _epg_sources({"id": 3, "name": "XC guide", "source_type": "xmltv", "url": url})
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})

    assert response.status_code == 404
    assert "EPG source 'XC guide'" in response.json()["detail"]
    _assert_no_credentials(response.text, logs())


# ---------------------------------------------------------------------------
# EPG: guide migration header read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_migration_header_read_refuses_a_rebound_source_and_names_it(
    monkeypatch, provider, live_mode,
):
    from fastapi import HTTPException

    from routers.epg import _load_xmltv_migration_index

    live_mode.value = "public_only"
    install_resolver(monkeypatch, ["172.18.0.5"])
    with pytest.raises(HTTPException) as caught:
        await _load_xmltv_migration_index(
            {"id": 4, "name": "Guide", "url": f"http://{EPG_HOST}/guide.xml"}
        )

    assert caught.value.status_code == 400
    assert caught.value.detail == (
        "The address of XMLTV source 'Guide', or an address it redirected to, is "
        "refused by the outbound address policy, so no connection was made."
    )
    assert provider.requests == []


@pytest.mark.asyncio
async def test_migration_header_read_streams_and_stops_at_the_first_programme(
    monkeypatch, provider, live_mode,
):
    from routers.epg import _load_xmltv_migration_index

    install_resolver(monkeypatch, [PUBLIC_IP])
    header = b"<?xml version='1.0'?><tv><channel id='x'><gnid>1</gnid></channel>"
    tail = [b"<programme start='1' channel='x'/>" * 64 for _ in range(200)]
    provider.answer(EPG_HOST, "/big.xml", body=[header, *tail, b"</tv>"])

    index = await _load_xmltv_migration_index(
        {"id": 4, "name": "Guide", "url": f"http://{EPG_HOST}/big.xml"}
    )

    assert index.channel_to_lcn == {"x": "1"}
    # The body is streamed: reading stops at the first <programme>, so the
    # rest of the file is never pulled through the pinned transport.
    assert provider.chunks_sent < 10
    assert provider.connected_to == [PUBLIC_IP]


# ---------------------------------------------------------------------------
# Review fix-ups: size caps (bead eyjxn), encoded XC credentials (bead 40t4k),
# public-to-LAN redirects, non-http redirects, cross-origin headers
# ---------------------------------------------------------------------------

import gzip  # noqa: E402 -- grouped with the fix-up tests that use it
from urllib.parse import parse_qs, urlsplit  # noqa: E402

MiB = 1024 * 1024
# 100 MB of one byte compresses to about 100 KB: the reviewer's bomb.
GZIP_BOMB = gzip.compress(b"A" * (100 * MiB))


def _resolve_by_host(monkeypatch, answers: dict[str, str]):
    def resolve(host, port):
        return [ipaddress.ip_address(answers[host])]

    monkeypatch.setattr(ssrf, "_resolve", resolve)


def _guide_source(url=f"http://{EPG_HOST}/guide.xml", name="Guide"):
    return {"id": 3, "name": name, "source_type": "xmltv", "url": url}


async def _lcn(async_client, *sources):
    with patch("routers.epg.get_client", return_value=_epg_sources(*sources)):
        return await async_client.get("/api/epg/lcn", params={"tvg_id": "ESPN.us"})


# -- S1: caps -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_lcn_content_encoding_gzip_bomb_stops_at_the_inflate_cap(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(
        EPG_HOST, "/guide.xml", headers={"content-encoding": "gzip"},
        body=[GZIP_BOMB[i:i + 65536] for i in range(0, len(GZIP_BOMB), 65536)],
    )

    response = await _lcn(async_client, _guide_source())

    assert response.status_code == 404
    assert response.json()["detail"].endswith(
        "The channel header of EPG source 'Guide' inflates to more than 30 MB, "
        "so ECM stopped reading it."
    )


@pytest.mark.asyncio
async def test_lcn_nested_gzip_is_read_and_a_nested_bomb_is_capped(
    async_client, monkeypatch, provider, live_mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(
        EPG_HOST, "/guide.xml.gz", headers={"content-encoding": "gzip"},
        body=gzip.compress(gzip.compress(GNID_XML)),
    )
    provider.answer(
        EPG_HOST, "/bomb.xml.gz", headers={"content-encoding": "gzip"},
        body=gzip.compress(GZIP_BOMB),
    )

    found = await _lcn(async_client, _guide_source(f"http://{EPG_HOST}/guide.xml.gz"))
    bombed = await _lcn(async_client, _guide_source(f"http://{EPG_HOST}/bomb.xml.gz"))

    assert found.status_code == 200
    assert found.json()["lcn"] == "12345"
    assert bombed.status_code == 404
    assert "inflates to more than 30 MB" in bombed.json()["detail"]


@pytest.mark.asyncio
async def test_lcn_reads_only_the_header_of_a_server_that_ignores_range(
    async_client, monkeypatch, provider, live_mode,
):
    # No Content-Length, no Range honoured: the whole guide would follow.
    install_resolver(monkeypatch, [PUBLIC_IP])
    header = b"<?xml version='1.0'?><tv><channel id='ESPN.us'><gnid>12345</gnid></channel>"
    programmes = [b"<programme start='1' channel='x'/>" * 2000 for _ in range(500)]
    provider.answer(EPG_HOST, "/guide.xml", body=[header, *programmes])

    response = await _lcn(async_client, _guide_source())

    assert response.status_code == 200
    assert response.json()["lcn"] == "12345"
    assert provider.chunks_sent < 5
    # One GET: no HEAD, no Range.
    assert [(r.method, "range" in r.headers) for r in provider.requests] == [("GET", False)]


@pytest.mark.asyncio
async def test_lcn_header_past_the_download_cap_is_refused_by_name(
    async_client, monkeypatch, provider, live_mode,
):
    import routers.epg as epg

    monkeypatch.setattr(epg, "_XMLTV_HEADER_MAX_DOWNLOAD", MiB)
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(EPG_HOST, "/guide.xml", body=[b"<tv>" + b" " * MiB, b" " * MiB])

    response = await _lcn(async_client, _guide_source())

    assert response.status_code == 404
    assert response.json()["detail"].endswith(
        "The channel header of EPG source 'Guide' is more than 1 MB, so ECM stopped reading it."
    )
    # The first chunk already passes the cap; the second is never read.
    assert provider.chunks_sent == 1


@pytest.mark.asyncio
async def test_m3u_gzip_playlist_is_read(async_client, monkeypatch, provider, live_mode):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(
        XC_HOST, "/get.php", headers={"content-encoding": "gzip"},
        body=gzip.compress(M3U_BODY.encode()),
    )

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert provider.requests[0].headers["accept-encoding"] == "gzip"


@pytest.mark.asyncio
async def test_m3u_gzip_bomb_stops_at_the_cap_and_names_the_account(
    async_client, monkeypatch, provider, live_mode,
):
    import routers.m3u as m3u

    monkeypatch.setattr(m3u, "M3U_FETCH_MAX_BYTES", 10 * MiB)
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(XC_HOST, "/get.php", headers={"content-encoding": "gzip"}, body=GZIP_BOMB)

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' sent more than 10 MB, "
        "so ECM stopped reading it."
    )


@pytest.mark.asyncio
async def test_m3u_raw_download_past_the_cap_is_refused(
    async_client, monkeypatch, provider, live_mode,
):
    import routers.m3u as m3u

    monkeypatch.setattr(m3u, "M3U_FETCH_MAX_BYTES", MiB)
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(XC_HOST, "/get.php", body=[b"#EXTM3U\n" * 100_000] * 4)

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert "sent more than 1 MB" in response.json()["detail"]
    assert provider.chunks_sent == 2


# -- S2: encoded Xtream Codes credentials --------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["Ab&x=Zq9secret", "p#ss word", "line\r\nbreak&type=x"])
async def test_xc_credentials_with_special_characters_reach_the_provider_intact(
    async_client, monkeypatch, provider, live_mode, password,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(XC_HOST, "/get.php", body=M3U_BODY.encode())
    account = {**_xc_account(), "username": "user&1", "password": password}

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 200
    query = parse_qs(urlsplit(str(provider.requests[0].url)).query)
    assert query == {
        "username": ["user&1"], "password": [password],
        "type": ["m3u_plus"], "output": ["ts"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_xc_password_with_ampersand_leaves_no_fragment_in_the_log(
    async_client, monkeypatch, provider, live_mode, logs, status,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.answer(XC_HOST, "/get.php", status=status)
    account = {**_xc_account(), "password": "Ab&x=Zq9secret"}

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 502
    assert response.json()["detail"] == (
        f"Failed to fetch M3U file: the provider answered HTTP {status}."
    )
    text = logs()
    assert "[M3U] Failed to fetch M3U file for account 11" in text
    for fragment in ("Zq9secret", "x=Zq9", "x%3DZq9", "Ab%26x"):
        assert fragment not in text
        assert fragment not in response.text


# -- S3: a public address redirecting into the LAN band ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("lan_ip", ["192.168.1.20", "10.0.0.8", "127.0.0.1", "100.64.0.9"])
async def test_m3u_public_to_lan_redirect_is_refused_under_lan_friendly(
    async_client, monkeypatch, provider, live_mode, lan_ip,
):
    _resolve_by_host(monkeypatch, {XC_HOST: PUBLIC_IP, "router.lan": lan_ip})
    provider.redirect(XC_HOST, "/get.php", "http://router.lan/admin")

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' redirected to a local "
        "network address from a public one, which ECM refuses, so no connection was made."
    )
    assert provider.connected_to == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_lan_to_lan_and_lan_to_public_redirects_are_followed(
    async_client, monkeypatch, provider, live_mode,
):
    _resolve_by_host(monkeypatch, {
        "xteve.lan": "192.168.1.20", "tvh.lan": "10.0.0.8", "cdn.example.net": PUBLIC_IP,
    })
    provider.redirect("xteve.lan", "/m3u", "http://tvh.lan/m3u")
    provider.redirect("tvh.lan", "/m3u", "http://cdn.example.net/m3u")
    provider.answer("cdn.example.net", "/m3u", body=M3U_BODY.encode())
    account = {"id": 11, "name": "xTeVe", "account_type": "M3U", "server_url": "http://xteve.lan/m3u"}

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 200
    assert provider.connected_to == ["192.168.1.20", "10.0.0.8", PUBLIC_IP]


@pytest.mark.asyncio
async def test_lan_public_lan_chain_is_refused_at_the_public_hop(
    async_client, monkeypatch, provider, live_mode,
):
    _resolve_by_host(monkeypatch, {
        "xteve.lan": "192.168.1.20", "cdn.example.net": PUBLIC_IP, "nas.lan": "192.168.1.30",
    })
    provider.redirect("xteve.lan", "/m3u", "http://cdn.example.net/m3u")
    provider.redirect("cdn.example.net", "/m3u", "http://nas.lan/m3u")
    account = {"id": 11, "name": "xTeVe", "account_type": "M3U", "server_url": "http://xteve.lan/m3u"}

    response = await _stream_metadata(async_client, account)

    assert response.status_code == 502
    assert "redirected to a local network address" in response.json()["detail"]
    assert provider.connected_to == ["192.168.1.20", PUBLIC_IP]


@pytest.mark.asyncio
async def test_lcn_and_migration_refuse_a_public_to_lan_redirect(
    async_client, monkeypatch, provider, live_mode,
):
    from fastapi import HTTPException

    from routers.epg import _load_xmltv_migration_index

    _resolve_by_host(monkeypatch, {EPG_HOST: PUBLIC_IP, "nas.lan": "192.168.1.30"})
    provider.redirect(EPG_HOST, "/guide.xml", "http://nas.lan/guide.xml")

    lcn = await _lcn(async_client, _guide_source())
    with pytest.raises(HTTPException) as migration:
        await _load_xmltv_migration_index(_guide_source())

    assert "EPG source 'Guide' redirected to a local network address" in lcn.json()["detail"]
    assert migration.value.status_code == 400
    assert "redirected to a local network address" in migration.value.detail
    assert "192.168.1.30" not in provider.connected_to


@pytest.mark.asyncio
async def test_stream_request_follows_public_to_lan_only_when_the_option_is_off(
    monkeypatch, provider, live_mode,
):
    # The refusal is the default for every caller (bead 7zp2t); only a caller
    # naming False follows the redirect. No ECM caller does.
    _resolve_by_host(monkeypatch, {"cdn.example.net": PUBLIC_IP, "nas.lan": "192.168.1.30"})
    provider.redirect("cdn.example.net", "/live.ts", "http://nas.lan/live.ts")
    provider.answer("nas.lan", "/live.ts", body=b"media")

    async with stream_outbound.stream_request(
        "http://cdn.example.net/live.ts", refuse_public_to_lan_redirect=False,
    ) as response:
        assert await response.aread() == b"media"
    assert provider.connected_to == [PUBLIC_IP, "192.168.1.30"]


# -- S4: a redirect to something that is not http or https ---------------------

NOT_HTTP = ["file:///etc/passwd", "data:text/plain,hello", "gopher://gopher.example/1", "http://[::1"]
NOT_HTTP_IDS = ["file", "data", "gopher", "unparsable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("location", NOT_HTTP, ids=NOT_HTTP_IDS)
async def test_m3u_redirect_to_a_non_http_url_is_refused_by_name(
    async_client, monkeypatch, provider, live_mode, location,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(XC_HOST, "/get.php", location)

    response = await _stream_metadata(async_client, _xc_account())

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Failed to fetch M3U file: M3U account 'Provider X' redirected to an address "
        "that is not an http or https URL, so ECM did not follow it."
    )
    assert len(provider.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("location", NOT_HTTP, ids=NOT_HTTP_IDS)
async def test_lcn_redirect_to_a_non_http_url_is_a_named_warning(
    async_client, monkeypatch, provider, live_mode, location,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(EPG_HOST, "/guide.xml", location)
    with patch("routers.epg.get_client", return_value=_epg_sources(_guide_source())):
        response = await async_client.post(
            "/api/epg/lcn/batch", json={"items": [{"tvg_id": "ESPN.us"}]},
        )

    assert response.json()["warnings"] == [
        "EPG source 'Guide' redirected to an address that is not an http or https "
        "URL, so ECM did not follow it."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("location", NOT_HTTP, ids=NOT_HTTP_IDS)
async def test_migration_redirect_to_a_non_http_url_is_refused_by_name(
    monkeypatch, provider, live_mode, location,
):
    from fastapi import HTTPException

    from routers.epg import _load_xmltv_migration_index

    install_resolver(monkeypatch, [PUBLIC_IP])
    provider.redirect(EPG_HOST, "/guide.xml", location)
    with pytest.raises(HTTPException) as caught:
        await _load_xmltv_migration_index(_guide_source())

    assert caught.value.status_code == 400
    assert caught.value.detail == (
        "XMLTV source 'Guide' redirected to an address that is not an http or https "
        "URL, so ECM did not follow it."
    )


# -- N2: headers on a hop to another origin ------------------------------------


@pytest.mark.asyncio
async def test_cross_origin_hop_keeps_only_the_allowlisted_headers(
    monkeypatch, provider, live_mode,
):
    _resolve_by_host(monkeypatch, {"a.example": PUBLIC_IP, "b.example": OTHER_PUBLIC_IP})
    provider.redirect("a.example", "/x", "/y")
    provider.redirect("a.example", "/y", "http://b.example/z")
    provider.answer("b.example", "/z", body=b"ok")
    sent = {
        "Authorization": "Bearer t", "Cookie": "s=1", "X-Api-Key": "k", "Referer": "r",
        "Range": "bytes=0-9", "Accept": "*/*", "Accept-Encoding": "gzip",
        "User-Agent": "ECM", "If-None-Match": '"e"', "If-Modified-Since": "x",
    }

    async with stream_outbound.stream_request("http://a.example/x", headers=sent) as response:
        await response.aread()

    same_origin, other_origin = provider.requests[1].headers, provider.requests[2].headers
    for name in sent:
        assert same_origin[name] == sent[name]
    for name in ("Authorization", "Cookie", "X-Api-Key", "Referer"):
        assert name not in other_origin
    for name in ("Range", "Accept", "Accept-Encoding", "User-Agent", "If-None-Match", "If-Modified-Since"):
        assert other_origin[name] == sent[name]
