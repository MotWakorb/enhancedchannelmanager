"""A public M3U account's stream may not point ECM into the LAN (bead cwa39).

Beads nhwb1, 7zp2t and 5bjhu refuse a hop into the LAN band that a public
address sent ECM to: a redirect, or a resource a public playlist lists. A
malicious provider does not need either: it writes the M3U, so it can list a
LAN stream URL (or a name that resolves into the LAN) directly, and under
``lan_friendly`` a preview relayed that body to the browser.

Now a stream preview and every probe refuse a stream whose address is in the
LAN band when its M3U account's server is public, the same public-to-LAN rule
applied to the first hop. "Public" is decided the way 0266/0267 decide it: the
address ECM's pinned lookup of the account's ``server_url`` gives, under the
live mode, outside the LAN band. The refusal is checked per hop before any
socket, and has its own type (``PublicAccountLanStreamError``) and fixed text,
so the preview's ``detail`` and the probe report name it.

Accounts ECM cannot classify:

* No ``server_url`` (an uploaded M3U file) or no account at all (a custom
  stream): the operator wrote the list, so its LAN streams are allowed.
* A ``server_url`` ECM cannot classify (lookup failure, an address the policy
  refuses, an account read that fails): treated as public. Only LAN streams are
  affected, and a provider controls its own DNS, so "unresolvable" must not
  open the LAN.

Names resolve through a scripted ``ssrf._resolve``; the socket layer under
``SSRFPinnedTransport`` is an ``httpx.MockTransport`` recording the address
each request connected to.
"""
from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

import stream_prober
from routers import stream_preview as preview
from security import ssrf, stream_outbound
from security.ssrf import PublicToLanRedirectError, SchemeDowngrade
from stream_prober import OPERATOR_SAFE_EXCEPTION_TYPES, StreamProber, operator_safe_detail
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

PUBLIC_IP = "93.184.216.34"
CDN_IP = "93.184.216.35"
PROVIDER = "provider.example"
CDN = "cdn.example.net"
HOSTS = {
    PROVIDER: [PUBLIC_IP],
    CDN: [CDN_IP],
    "xteve.lan": ["192.168.1.20"],
    "nas.lan": ["192.168.1.30"],
    "ula.lan": ["fd12:3456:789a::5"],
    # A split-DNS cache answering the provider's edge name locally.
    "edge.provider.example": ["192.168.1.40"],
    "metadata.example": ["169.254.169.254"],
}
LAN_STREAMS = [
    "http://xteve.lan/live.ts",
    "http://192.168.1.20/live.ts",
    "http://ula.lan/live.ts",
    "http://edge.provider.example/live/u/p/1.ts",
]
PREVIEW_MODES = ["passthrough", "transcode", "video_only"]
REFUSED = (
    "Refusing a local network address for a stream whose M3U account's server is "
    "public; local caches of an internet provider (split DNS) are refused by design"
)
REFUSED_DETAIL = (
    "The stream is on a local network address, but its M3U account's server is on "
    "the internet, which ECM refuses, so no connection was made. A local cache of "
    "an internet provider (split DNS) is refused by design."
)
UNCHECKED = (
    "Refusing a local network address for a stream whose M3U account's server ECM "
    "could not check; it counts as public until ECM can look it up"
)
UNCHECKED_DETAIL = (
    "The stream is on a local network address, and ECM could not check where its M3U "
    "account's server is, so it counts as on the internet, which ECM refuses, and no "
    "connection was made. Check that ECM can resolve the account's server address."
)
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/bd_igqcy/dispatcharr_v0272_m3u_account.json"


def _account(server_url, **extra):
    """The recorded Dispatcharr v0.27.2 account, with ``server_url`` replaced."""
    account = json.loads(FIXTURE.read_text())
    account["server_url"] = server_url
    account.update(extra)
    return account


PUBLIC_ACCOUNT = _account(f"http://{PROVIDER}:8080")
LAN_ACCOUNT = _account(None)  # set below: the recorded HDHomeRun server_url
LAN_ACCOUNT["server_url"] = json.loads(FIXTURE.read_text())["server_url"]
FILE_ACCOUNT = _account(None, file_path="/data/uploads/m3us/local.m3u")
UNRESOLVABLE_ACCOUNT = _account("http://gone.example/get.php")
REFUSED_SERVER_ACCOUNT = _account("http://metadata.example/")


def _resolve(host, port):
    if host == "gone.example":
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    return [ipaddress.ip_address(a) for a in HOSTS[host]]


@pytest.fixture(autouse=True)
def _lan_friendly(monkeypatch, socket_guard):
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode="lan_friendly"),
    )
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(ssrf, "_resolve", _resolve)


class _Upstream:
    def __init__(self):
        self.answers = {}
        self.connected_to: list[str] = []

    def serve(self, host, path, body, content_type="video/mp2t"):
        self.answers[(host, path)] = (200, {"Content-Type": content_type}, body)

    def redirect(self, host, path, location):
        self.answers[(host, path)] = (302, {"Location": location}, b"")

    def handler(self, request):
        self.connected_to.append(request.url.host)
        host = request.headers["host"].split(":")[0]
        status, headers, body = self.answers.get((host, request.url.path), (200, {}, b"media"))
        return httpx.Response(status, headers=headers, content=body, request=request)


@pytest.fixture
def upstream():
    serving = _Upstream()
    pinned = stream_outbound.SSRFPinnedTransport
    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(serving.handler), **kwargs
    )):
        yield serving


# -- the preview ------------------------------------------------------------------


async def _preview(url, mode, account, *, account_error=None, account_ref=11):
    client = AsyncMock()
    client.get_stream.return_value = {"id": 42, "url": url, "m3u_account": account_ref}
    if account_error is not None:
        client.get_m3u_account.side_effect = account_error
    else:
        client.get_m3u_account.return_value = copy.deepcopy(account)
    process = MagicMock()
    process.stdout.read1.return_value = b""
    settings = SimpleNamespace(stream_preview_mode=mode, stream_user_agent="vlc")
    with patch.object(preview, "get_client", return_value=client), \
            patch.object(preview, "get_settings", return_value=settings), \
            patch.object(preview.subprocess, "Popen", return_value=process) as popen:
        try:
            response = await preview.stream_preview(42)
        except HTTPException as exc:
            return exc, popen
        await response.resources.close()
        return response, popen


@pytest.mark.parametrize("mode", PREVIEW_MODES)
@pytest.mark.parametrize("url", LAN_STREAMS)
async def test_preview_refuses_a_lan_stream_of_a_public_account(upstream, mode, url):
    result, popen = await _preview(url, mode, PUBLIC_ACCOUNT)

    assert isinstance(result, HTTPException)
    assert result.status_code == 403
    assert result.detail == REFUSED_DETAIL
    assert upstream.connected_to == []
    popen.assert_not_called()


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_allows_a_lan_stream_of_a_lan_account(upstream, mode):
    result, _popen = await _preview("http://xteve.lan/live.ts", mode, LAN_ACCOUNT)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20"]


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_allows_a_public_stream_of_a_public_account(upstream, mode):
    result, _popen = await _preview(f"http://{CDN}/live.ts", mode, PUBLIC_ACCOUNT)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == [CDN_IP]


@pytest.mark.parametrize("mode", PREVIEW_MODES)
async def test_preview_allows_a_lan_stream_of_an_uploaded_file_account(upstream, mode):
    """No server_url: the operator uploaded the list, there is no public server."""
    result, _popen = await _preview("http://xteve.lan/live.ts", mode, FILE_ACCOUNT)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20"]


async def test_preview_allows_a_lan_stream_with_no_account(upstream):
    """A custom stream has no M3U account: the operator created it."""
    result, _popen = await _preview("http://xteve.lan/live.ts", "passthrough", None, account_ref=None)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20"]


@pytest.mark.parametrize("account", [UNRESOLVABLE_ACCOUNT, REFUSED_SERVER_ACCOUNT],
                         ids=["lookup-fails", "server-refused"])
async def test_preview_treats_an_unclassifiable_server_as_public(upstream, account):
    result, _popen = await _preview("http://xteve.lan/live.ts", "passthrough", account)

    assert isinstance(result, HTTPException)
    assert result.detail == UNCHECKED_DETAIL
    assert upstream.connected_to == []


async def test_preview_treats_a_failed_account_read_as_public(upstream):
    result, _popen = await _preview(
        "http://xteve.lan/live.ts", "passthrough", None, account_error=RuntimeError("boom"),
    )

    assert isinstance(result, HTTPException)
    assert result.detail == UNCHECKED_DETAIL
    assert upstream.connected_to == []


@pytest.mark.parametrize("account", [UNRESOLVABLE_ACCOUNT, REFUSED_SERVER_ACCOUNT],
                         ids=["lookup-fails", "server-refused"])
async def test_unclassifiable_server_does_not_affect_public_streams(upstream, account):
    result, _popen = await _preview(f"http://{CDN}/live.ts", "passthrough", account)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == [CDN_IP]


@pytest.mark.parametrize("answer", [
    ["192.168.1.50", PUBLIC_IP], [PUBLIC_IP, "192.168.1.50"],
    ["fd12:3456:789a::9", PUBLIC_IP], ["10.0.0.5", "2606:4700::1111"],
], ids=["lan-first", "public-first", "ula-first", "lan-v4-public-v6"])
async def test_a_server_with_any_public_record_is_public(upstream, monkeypatch, answer):
    """A provider adding a LAN record, sorted first, must not make its account LAN."""
    HOSTS_MIXED = {**HOSTS, "mixed.example": answer}
    monkeypatch.setattr(ssrf, "_resolve", lambda host, port: [
        ipaddress.ip_address(a) for a in HOSTS_MIXED[host]
    ])
    result, _popen = await _preview(
        "http://xteve.lan/live.ts", "passthrough", _account("http://mixed.example/"),
    )

    assert isinstance(result, HTTPException)
    assert result.detail == REFUSED_DETAIL
    assert upstream.connected_to == []


async def test_a_server_whose_records_are_all_lan_is_lan(upstream, monkeypatch):
    HOSTS_LAN = {**HOSTS, "lanonly.example": ["192.168.1.50", "fd12:3456:789a::9"]}
    monkeypatch.setattr(ssrf, "_resolve", lambda host, port: [
        ipaddress.ip_address(a) for a in HOSTS_LAN[host]
    ])
    result, _popen = await _preview(
        "http://xteve.lan/live.ts", "passthrough", _account("http://lanonly.example/"),
    )

    assert not isinstance(result, HTTPException), result.detail


async def test_an_unchecked_server_says_so_instead_of_internet(upstream):
    """A server ECM cannot look up is not said to be on the internet."""
    result, _popen = await _preview("http://xteve.lan/live.ts", "passthrough", UNRESOLVABLE_ACCOUNT)

    assert isinstance(result, HTTPException)
    assert result.detail == UNCHECKED_DETAIL


async def test_concurrent_checks_share_one_server_lookup(monkeypatch):
    """Parallel hops of one source look the server up once."""
    lookups = []

    def counting(host, port):
        lookups.append(host)
        return _resolve(host, port)

    monkeypatch.setattr(ssrf, "_resolve", counting)
    source = stream_outbound.M3UAccountSource.for_account(PUBLIC_ACCOUNT)
    results = await asyncio.gather(*(source.is_public() for _ in range(5)))

    assert results == [True] * 5
    assert lookups == [PROVIDER]


async def test_the_server_lookup_does_not_eat_the_stream_connect_budget(monkeypatch):
    """A slow account lookup leaves the LAN stream its own connect timeout."""
    seen = {}
    real = stream_outbound.M3UAccountSource._classify
    clock = {"now": 1000.0}
    monkeypatch.setattr(stream_outbound.time, "monotonic", lambda: clock["now"])

    async def slow(self):
        clock["now"] += 9.0  # the account lookup took 9 of the 10 s connect budget
        return await real(self)

    monkeypatch.setattr(stream_outbound.M3UAccountSource, "_classify", slow)
    pinned = stream_outbound.SSRFPinnedTransport

    def handler(request):
        seen["connect"] = request.extensions["timeout"]["connect"]
        return httpx.Response(200, content=b"media", request=request)

    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(handler), **kwargs
    )):
        source = stream_outbound.M3UAccountSource.for_account(LAN_ACCOUNT)
        with stream_outbound.stream_media_source(source):
            async with stream_outbound.stream_request(
                "http://xteve.lan/live.ts", timeout=httpx.Timeout(10.0),
            ) as response:
                assert await response.aread() == b"media"

    assert seen["connect"] == pytest.approx(10.0)


async def test_server_is_looked_up_only_when_a_stream_hop_is_in_the_lan(upstream, monkeypatch):
    lookups = []

    def counting(host, port):
        lookups.append(host)
        return _resolve(host, port)

    monkeypatch.setattr(ssrf, "_resolve", counting)
    result, _popen = await _preview(f"http://{CDN}/live.ts", "passthrough", PUBLIC_ACCOUNT)

    assert not isinstance(result, HTTPException), result.detail
    assert lookups == [CDN]


async def test_public_account_public_stream_redirecting_into_the_lan_keeps_the_redirect_text(upstream):
    upstream.redirect(CDN, "/live.ts", "http://nas.lan/live.ts")

    result, _popen = await _preview(f"http://{CDN}/live.ts", "passthrough", PUBLIC_ACCOUNT)

    assert isinstance(result, HTTPException)
    assert result.detail == (
        "The stream redirected to a local network address from a public one, "
        "which ECM refuses, so no connection was made."
    )
    assert upstream.connected_to == [CDN_IP]


async def test_lan_account_stream_redirecting_within_the_lan_still_works(upstream):
    upstream.redirect("xteve.lan", "/live.ts", "http://nas.lan/live.ts")

    result, _popen = await _preview("http://xteve.lan/live.ts", "passthrough", LAN_ACCOUNT)

    assert not isinstance(result, HTTPException), result.detail
    assert upstream.connected_to == ["192.168.1.20", "192.168.1.30"]


async def test_public_account_hls_listing_lan_segments_is_still_refused(upstream):
    """Bead 5bjhu still applies under a public account, with its own text."""
    upstream.serve(
        CDN, "/live.m3u8", b"#EXTM3U\n#EXTINF:6,\nhttp://nas.lan/seg.ts\n",
        content_type="application/vnd.apple.mpegurl",
    )
    source = stream_outbound.M3UAccountSource.for_account(PUBLIC_ACCOUNT)
    with stream_outbound.stream_media_source(source):
        async with stream_outbound.validated_subprocess_input(
            f"http://{CDN}/live.m3u8", scheme_downgrade=SchemeDowngrade.ALLOW_STREAM_PROBE,
        ) as relay:
            async with httpx.AsyncClient() as ffmpeg:
                manifest = await ffmpeg.get(relay.argument)
                segment = await ffmpeg.get(manifest.text.splitlines()[2])
            with pytest.raises(PublicToLanRedirectError) as failure:
                await relay.raise_for_relay_failure()

    assert segment.status_code == 502
    assert isinstance(failure.value, PublicToLanRedirectError)
    assert upstream.connected_to == [CDN_IP]


@pytest.mark.parametrize("url,refused", [
    ("udp://192.168.1.20:5000", True),
    ("rtp://xteve.lan:5004", True),
    ("udp://93.184.216.34:5000", False),
])
async def test_direct_input_of_a_public_account_follows_the_rule(url, refused):
    source = stream_outbound.M3UAccountSource.for_account(PUBLIC_ACCOUNT)
    with stream_outbound.stream_media_source(source):
        if refused:
            with pytest.raises(ssrf.PublicAccountLanStreamError) as error:
                async with stream_outbound.validated_subprocess_input(url):
                    pass  # pragma: no cover - refused
            assert str(error.value) == REFUSED
        else:
            async with stream_outbound.validated_subprocess_input(url) as given:
                assert given.argument == url


async def test_the_channel_preview_is_not_affected(upstream):
    """The Dispatcharr channel proxy has no M3U account; a LAN Dispatcharr works."""
    client = AsyncMock(access_token="test-bearer")
    client.get_channel.return_value = {"uuid": "channel"}
    settings = SimpleNamespace(stream_preview_mode="passthrough", stream_user_agent="vlc",
                               url="http://nas.lan")
    with patch.object(preview, "get_client", return_value=client), \
            patch.object(preview, "get_settings", return_value=settings):
        response = await preview.channel_preview(7)
        await response.resources.close()
    assert upstream.connected_to == ["192.168.1.30"]


# -- the probes -------------------------------------------------------------------


def _prober(account, url):
    prober = StreamProber(MagicMock())
    prober._save_probe_result = MagicMock(
        side_effect=lambda *args, **kwargs: {"probe_status": args[3], "error_message": args[4]},
    )
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._measure_stream_bitrate = AsyncMock(return_value=None)
    stream = {"id": 42, "url": url, "m3u_account": account["id"]}
    prober.client.get_stream = AsyncMock(return_value=dict(stream))
    prober.client.get_m3u_accounts = AsyncMock(return_value=[copy.deepcopy(account)])
    prober.client.get_channel_stats = AsyncMock(return_value={"channels": []})
    return prober, stream


class _FakeFfprobe:
    returncode = 0

    async def communicate(self):
        return b'{"streams": [], "format": {}}', b""


async def _probe(account, url):
    prober, stream = _prober(account, url)
    with patch.object(stream_prober.asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_FakeFfprobe())) as spawn:
        result = await prober.probe_stream(42, url, "Channel", stream=stream)
    return result, spawn


@pytest.mark.parametrize("url", LAN_STREAMS + ["udp://192.168.1.20:5000"])
async def test_probe_refuses_a_lan_stream_of_a_public_account(upstream, url):
    result, spawn = await _probe(PUBLIC_ACCOUNT, url)

    assert result == {"probe_status": "error", "error_message": REFUSED}
    assert upstream.connected_to == []
    spawn.assert_not_called()


async def test_probe_allows_a_lan_stream_of_a_lan_account(upstream):
    result, spawn = await _probe(LAN_ACCOUNT, "http://xteve.lan/live.ts")

    assert result["probe_status"] == "success", result
    assert upstream.connected_to == ["192.168.1.20"]
    spawn.assert_called_once()


async def test_probe_allows_a_public_stream_of_a_public_account(upstream):
    result, _spawn = await _probe(PUBLIC_ACCOUNT, f"http://{CDN}/live.ts")

    assert result["probe_status"] == "success", result
    assert upstream.connected_to == [CDN_IP]


async def test_probe_allows_a_lan_stream_of_an_uploaded_file_account(upstream):
    result, _spawn = await _probe(FILE_ACCOUNT, "http://xteve.lan/live.ts")

    assert result["probe_status"] == "success", result


async def test_probe_treats_an_unresolvable_server_as_public(upstream):
    result, _spawn = await _probe(UNRESOLVABLE_ACCOUNT, "http://xteve.lan/live.ts")

    assert result == {"probe_status": "error", "error_message": UNCHECKED}
    assert upstream.connected_to == []


async def test_black_screen_only_scan_of_a_public_accounts_lan_stream_connects_nowhere(upstream):
    prober, stream = _prober(PUBLIC_ACCOUNT, "http://xteve.lan/live.ts")
    with patch.object(stream_prober.asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_FakeFfprobe())) as spawn:
        # The black-screen scan lets a policy refusal propagate (it is not
        # "indeterminate"); the scan task records it.
        with pytest.raises(ssrf.PublicAccountLanStreamError):
            await prober.probe_stream(42, stream["url"], "Channel", stream=stream,
                                      black_screen_only=True)

    assert upstream.connected_to == []
    spawn.assert_not_called()


async def test_a_stream_name_that_rebinds_into_the_lan_mid_probe_is_refused(upstream, monkeypatch):
    """Every fetch of the probe is in scope: the bitrate sample after ffprobe too."""
    answers = {"rebind.example": [[CDN_IP], ["192.168.1.66"]]}

    def rebinding(host, port):
        if host in answers:
            queue = answers[host]
            return [ipaddress.ip_address(a) for a in (queue.pop(0) if len(queue) > 1 else queue[0])]
        return _resolve(host, port)

    monkeypatch.setattr(ssrf, "_resolve", rebinding)
    prober, stream = _prober(PUBLIC_ACCOUNT, "http://rebind.example/live.ts")
    del prober._measure_stream_bitrate  # the real bitrate sample
    with patch.object(stream_prober.asyncio, "create_subprocess_exec",
                      AsyncMock(return_value=_FakeFfprobe())):
        await prober.probe_stream(42, stream["url"], "Channel", stream=stream)

    connected = [ipaddress.ip_address(host) for host in upstream.connected_to]
    assert ipaddress.ip_address("192.168.1.66") not in connected
    assert connected[0] == ipaddress.ip_address(CDN_IP)


async def test_probe_failure_breakdown_names_the_refusal(upstream):
    prober, stream = _prober(PUBLIC_ACCOUNT, "http://xteve.lan/live.ts")
    result = await prober.probe_stream(42, stream["url"], "Channel", stream=stream)
    prober._probe_failed_streams = [{"error": result["error_message"]}]

    assert prober._failure_breakdown() == [{"reason": REFUSED, "count": 1}]


def test_the_refusal_is_operator_safe_by_exact_type():
    exc = ssrf.PublicAccountLanStreamError(REFUSED)
    assert ssrf.PublicAccountLanStreamError in OPERATOR_SAFE_EXCEPTION_TYPES
    assert operator_safe_detail(exc) == REFUSED
    assert stream_outbound.PUBLIC_ACCOUNT_LAN_STREAM_REFUSED == REFUSED
    # It is a public-to-LAN refusal, so every handler of those treats it as one.
    assert isinstance(exc, PublicToLanRedirectError)
    # Not stream evidence: no strike, no alive:false in Dispatcharr.
    assert not stream_prober.is_probe_stream_evidence(exc)


def test_the_refusal_names_no_address_or_url():
    assert stream_outbound.PUBLIC_ACCOUNT_SERVER_UNCHECKED_REFUSED == UNCHECKED
    assert operator_safe_detail(ssrf.PublicAccountLanStreamError(UNCHECKED)) == UNCHECKED
    for text in (REFUSED, REFUSED_DETAIL, UNCHECKED, UNCHECKED_DETAIL):
        # No URL, no address, no host name: parsed, not matched as substrings.
        assert re.search(r"[a-z][a-z0-9+.-]*://", text) is None
        for word in re.findall(r"[\w.:-]+", text):
            token = word.strip(".:")
            try:
                ipaddress.ip_address(token)
            except ValueError:
                pass
            else:
                pytest.fail(f"address in refusal text: {token}")
            assert token.lower() not in {name.lower() for name in HOSTS}
