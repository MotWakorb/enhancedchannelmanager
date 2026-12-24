"""Stream previews and probes refuse a public-to-LAN redirect (bead 7zp2t).

Bead nhwb1 added ``refuse_public_to_lan_redirect`` to
``security.stream_outbound.stream_request`` and set it only for ECM's own M3U
and XMLTV reads. Every other ``stream_request`` caller followed a redirect
from a public provider into the LAN band (RFC1918, ``100.64/10``, loopback)
under ``lan_friendly``:

* a direct stream preview (``/api/stream-preview/{id}``) relays the body to
  the browser, so the redirect was a readable request into the operator's
  network;
* the Dispatcharr channel preview relays a body the same way;
* the probes (ffprobe, resdet, bitrate, black-screen, playback sample) made a
  blind request there, and reported what they measured.

The refusal is now the default for every ``stream_request``, and so for every
fetch the loopback relay makes (its first fetch and each HLS resource). A LAN
source redirecting within the LAN, or out to the internet, is unaffected.

No test here does real DNS or opens a socket off the host: names resolve
through a scripted ``ssrf._resolve``, the socket layer under
``SSRFPinnedTransport`` is an ``httpx.MockTransport``, and ``socket_guard``
fails the test on any real connection to a non-loopback address.
"""
from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from routers import stream_preview as preview
from security import ssrf, stream_outbound
from security.ssrf import PublicToLanRedirectError, SchemeDowngrade
from stream_prober import StreamProber, operator_safe_detail
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

PUBLIC_IP = "93.184.216.34"
OTHER_PUBLIC_IP = "93.184.216.35"
PROVIDER = "provider.example"
CDN = "cdn.example.net"
HOSTS = {
    PROVIDER: PUBLIC_IP,
    CDN: OTHER_PUBLIC_IP,
    "router.lan": "192.168.1.1",
    "nas.lan": "192.168.1.30",
    "xteve.lan": "192.168.1.20",
    "tvh.lan": "10.0.0.8",
    "cgnat.lan": "100.64.0.9",
    "loopback.lan": "127.0.0.1",
}
LAN_HOSTS = ["router.lan", "tvh.lan", "cgnat.lan", "loopback.lan"]
REFUSED_DETAIL = (
    "The stream redirected to a local network address from a public one, "
    "which ECM refuses, so no connection was made."
)


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""


@pytest.fixture(autouse=True)
def _lan_friendly(monkeypatch):
    """The live outbound mode is the default, ``lan_friendly``."""
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode="lan_friendly"),
    )
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(
        ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(HOSTS[host])],
    )


class _Upstream:
    """The socket layer under ``SSRFPinnedTransport``: answers keyed on (Host, path)."""

    def __init__(self):
        self.answers: dict[tuple[str, str], httpx.Response] = {}
        self.connected_to: list[str] = []

    def redirect(self, host, path, location):
        self.answers[(host, path)] = (302, {"Location": location}, b"")

    def serve(self, host, path, body, content_type="video/mp2t"):
        self.answers[(host, path)] = (200, {"Content-Type": content_type}, body)

    def handler(self, request):
        # The pinned transport connects to the checked address: the URL host.
        self.connected_to.append(request.url.host)
        host = request.headers["host"].split(":")[0]
        status, headers, body = self.answers.get((host, request.url.path), (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body, request=request)


@pytest.fixture
def upstream():
    serving = _Upstream()
    pinned = stream_outbound.SSRFPinnedTransport
    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(serving.handler), **kwargs
    )):
        yield serving


def _settings(mode, **extra):
    return SimpleNamespace(stream_preview_mode=mode, stream_user_agent="vlc", **extra)


async def _preview(url, mode):
    """Run the direct stream preview for a stream whose URL is ``url``."""
    client = AsyncMock()
    client.get_stream.return_value = {"url": url}
    process = MagicMock()
    process.stdout.read1.return_value = b""
    with patch.object(preview, "get_client", return_value=client), \
            patch.object(preview, "get_settings", return_value=_settings(mode)), \
            patch.object(preview.subprocess, "Popen", return_value=process) as popen:
        try:
            response = await preview.stream_preview(42)
        except HTTPException as exc:
            return exc, popen
        await response.resources.close()
        return response, popen


PREVIEW_MODES = ["passthrough", "transcode", "video_only"]


# -- the preview: a public provider redirecting into the LAN -------------------


@pytest.mark.parametrize("mode", PREVIEW_MODES)
@pytest.mark.parametrize("lan_host", LAN_HOSTS)
async def test_preview_refuses_a_public_to_lan_redirect_before_connecting(
    upstream, mode, lan_host,
):
    upstream.redirect(PROVIDER, "/live.ts", f"http://{lan_host}/admin")
    upstream.serve(lan_host, "/admin", b"router admin page")

    result, popen = await _preview(f"http://{PROVIDER}/live.ts", mode)

    assert isinstance(result, HTTPException)
    assert result.status_code == 403
    assert result.detail == REFUSED_DETAIL
    assert upstream.connected_to == [PUBLIC_IP]
    popen.assert_not_called()


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_refuses_a_lan_public_lan_chain_at_the_public_hop(upstream, mode):
    upstream.redirect("xteve.lan", "/live.ts", f"http://{PROVIDER}/live.ts")
    upstream.redirect(PROVIDER, "/live.ts", "http://nas.lan/live.ts")
    upstream.serve("nas.lan", "/live.ts", b"media")

    result, _popen = await _preview("http://xteve.lan/live.ts", mode)

    assert isinstance(result, HTTPException)
    assert result.detail == REFUSED_DETAIL
    assert upstream.connected_to == ["192.168.1.20", PUBLIC_IP]


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_follows_lan_to_lan_and_lan_to_public_redirects(upstream, mode):
    upstream.redirect("xteve.lan", "/live.ts", "http://tvh.lan/live.ts")
    upstream.redirect("tvh.lan", "/live.ts", f"http://{CDN}/live.ts")
    upstream.serve(CDN, "/live.ts", b"media")

    result, _popen = await _preview("http://xteve.lan/live.ts", mode)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20", "10.0.0.8", OTHER_PUBLIC_IP]


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_follows_a_public_to_public_redirect(upstream, mode):
    upstream.redirect(PROVIDER, "/live.ts", f"http://{CDN}/live.ts")
    upstream.serve(CDN, "/live.ts", b"media")

    result, _popen = await _preview(f"http://{PROVIDER}/live.ts", mode)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == [PUBLIC_IP, OTHER_PUBLIC_IP]


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_of_a_stream_on_the_lan_still_works(upstream, mode):
    upstream.serve("xteve.lan", "/live.ts", b"media")

    result, _popen = await _preview("http://xteve.lan/live.ts", mode)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20"]


async def test_passthrough_preview_never_relays_the_lan_body(upstream):
    upstream.redirect(PROVIDER, "/live.ts", "http://router.lan/admin")
    upstream.serve("router.lan", "/admin", b"router admin page")

    result, _popen = await _preview(f"http://{PROVIDER}/live.ts", "passthrough")

    assert isinstance(result, HTTPException)
    assert "router admin page" not in str(result.detail)
    assert "192.168.1.1" not in upstream.connected_to


# -- the Dispatcharr channel preview -------------------------------------------


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_channel_preview_refuses_a_public_dispatcharr_redirecting_into_the_lan(
    upstream, mode,
):
    upstream.redirect(PROVIDER, "/proxy/ts/stream/channel", "http://nas.lan/live.ts")
    client = AsyncMock(access_token="test-bearer")
    client.get_channel.return_value = {"uuid": "channel"}
    with patch.object(preview, "get_client", return_value=client), \
            patch.object(preview, "get_settings", return_value=_settings(mode, url=f"http://{PROVIDER}")), \
            patch.object(preview.subprocess, "Popen") as popen:
        with pytest.raises(HTTPException) as error:
            await preview.channel_preview(7)

    assert error.value.status_code == 403
    assert error.value.detail == REFUSED_DETAIL
    assert upstream.connected_to == [PUBLIC_IP]
    popen.assert_not_called()


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_channel_preview_of_a_dispatcharr_on_the_lan_still_works(upstream, mode):
    upstream.serve("nas.lan", "/proxy/ts/stream/channel", b"media")
    client = AsyncMock(access_token="test-bearer")
    client.get_channel.return_value = {"uuid": "channel"}
    process = MagicMock()
    process.stdout.read1.return_value = b""
    with patch.object(preview, "get_client", return_value=client), \
            patch.object(preview, "get_settings", return_value=_settings(mode, url="http://nas.lan")), \
            patch.object(preview.subprocess, "Popen", return_value=process):
        response = await preview.channel_preview(7)
        await response.resources.close()

    assert upstream.connected_to == ["192.168.1.30"]


# -- the relay: its first fetch and every later HLS resource -------------------


async def test_relay_refuses_a_public_to_lan_redirect_on_its_first_fetch(upstream):
    upstream.redirect(PROVIDER, "/live.ts", "http://nas.lan/live.ts")

    with pytest.raises(PublicToLanRedirectError):
        async with stream_outbound.validated_subprocess_input(
            f"http://{PROVIDER}/live.ts", scheme_downgrade=SchemeDowngrade.ALLOW_STREAM_PROBE,
        ):
            pass  # pragma: no cover - startup is refused
    assert upstream.connected_to == [PUBLIC_IP]


async def test_relay_refuses_an_hls_segment_redirecting_from_public_into_the_lan(upstream):
    upstream.serve(
        PROVIDER, "/root.m3u8", f"#EXTM3U\nhttp://{CDN}/segment.ts\n".encode(),
        content_type="application/vnd.apple.mpegurl",
    )
    upstream.redirect(CDN, "/segment.ts", "http://nas.lan/segment.ts")
    upstream.serve("nas.lan", "/segment.ts", b"lan bytes")

    async with stream_outbound.validated_subprocess_input(
        f"http://{PROVIDER}/root.m3u8", scheme_downgrade=SchemeDowngrade.ALLOW_STREAM_PROBE,
    ) as source:
        async with httpx.AsyncClient() as ffmpeg:
            manifest = await ffmpeg.get(source.argument)
            segment = await ffmpeg.get(manifest.text.splitlines()[1])
        with pytest.raises(PublicToLanRedirectError):
            await source.raise_for_relay_failure()

    assert segment.status_code == 502
    assert b"lan bytes" not in segment.content
    assert upstream.connected_to == [PUBLIC_IP, OTHER_PUBLIC_IP]


async def test_relay_follows_an_hls_segment_redirect_within_the_lan(upstream):
    upstream.serve(
        "xteve.lan", "/root.m3u8", b"#EXTM3U\nhttp://tvh.lan/segment.ts\n",
        content_type="application/vnd.apple.mpegurl",
    )
    upstream.redirect("tvh.lan", "/segment.ts", "http://nas.lan/segment.ts")
    upstream.serve("nas.lan", "/segment.ts", b"segment")

    async with stream_outbound.validated_subprocess_input(
        "http://xteve.lan/root.m3u8", scheme_downgrade=SchemeDowngrade.ALLOW_STREAM_PROBE,
    ) as source:
        async with httpx.AsyncClient() as ffmpeg:
            manifest = await ffmpeg.get(source.argument)
            segment = await ffmpeg.get(manifest.text.splitlines()[1])
        await source.raise_for_relay_failure()

    assert segment.status_code == 200
    assert segment.content == b"segment"
    assert upstream.connected_to == ["192.168.1.20", "10.0.0.8", "192.168.1.30"]


# -- the probes -----------------------------------------------------------------


async def test_bitrate_sample_refuses_a_public_to_lan_redirect(upstream):
    upstream.redirect(PROVIDER, "/live.ts", "http://nas.lan/live.ts")

    with pytest.raises(PublicToLanRedirectError):
        async with StreamProber._bitrate_request(
            f"http://{PROVIDER}/live.ts", headers={}, timeout=httpx.Timeout(5.0),
        ):
            pass  # pragma: no cover - the redirect is refused
    assert upstream.connected_to == [PUBLIC_IP]


async def test_bitrate_sample_follows_a_lan_to_lan_redirect(upstream):
    upstream.redirect("xteve.lan", "/live.ts", "http://nas.lan/live.ts")
    upstream.serve("nas.lan", "/live.ts", b"media")

    async with StreamProber._bitrate_request(
        "http://xteve.lan/live.ts", headers={}, timeout=httpx.Timeout(5.0),
    ) as response:
        assert await response.aread() == b"media"
    assert upstream.connected_to == ["192.168.1.20", "192.168.1.30"]


def test_probe_failure_names_the_public_to_lan_refusal():
    """The probe report shows the refusal by name, not by type alone."""
    exc = PublicToLanRedirectError(
        "Refusing redirect from a public address to a local network address"
    )
    assert operator_safe_detail(exc) == (
        "Refusing redirect from a public address to a local network address"
    )


# -- the option itself ----------------------------------------------------------


async def test_stream_request_refuses_public_to_lan_by_default(upstream):
    upstream.redirect(PROVIDER, "/live.ts", "http://nas.lan/live.ts")

    with pytest.raises(PublicToLanRedirectError):
        async with stream_outbound.stream_request(f"http://{PROVIDER}/live.ts"):
            pass  # pragma: no cover - the redirect is refused
    assert upstream.connected_to == [PUBLIC_IP]


async def test_stream_request_follows_public_to_lan_only_when_a_caller_opts_out(upstream):
    upstream.redirect(PROVIDER, "/live.ts", "http://nas.lan/live.ts")
    upstream.serve("nas.lan", "/live.ts", b"media")

    async with stream_outbound.stream_request(
        f"http://{PROVIDER}/live.ts", refuse_public_to_lan_redirect=False,
    ) as response:
        assert await response.aread() == b"media"
    assert upstream.connected_to == [PUBLIC_IP, "192.168.1.30"]
