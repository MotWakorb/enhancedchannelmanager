"""Regression tests for the ffmpeg/ffprobe protocol whitelist in stream_prober.

Background: ppe28.1 added -protocol_whitelist to ffmpeg_builder/probe.py and
routers/stream_preview.py but missed the scheduled probing path in
backend/stream_prober.py (_run_ffprobe and _detect_black_screen). Bead v3xfl
closed that gap. These tests exist so that any future refactor of those cmd
arrays that drops the whitelist fails loudly in CI — the string-level assertion
is intentional. Do not "soften" these assertions without re-doing the threat
model: the whitelist is the control that stops file://, concat:, subfile:,
data:, etc. from being dereferenced against the ECM host.

GH-106 update: tls and crypto were missing from the whitelist, which broke
every HTTPS stream ("Protocol 'tls' not on whitelist"). tls is the TLS
handshake chained from https; crypto is the HLS AES-128 segment demuxer.

Bead enhancedchannelmanager-043iy: HTTP(S) inputs now always reach FFmpeg
through ECM's loopback relay, which terminates TLS itself and runs FFmpeg
with RELAY_PROTOCOL_WHITELIST (http,tcp,crypto). FFPROBE_PROTOCOL_WHITELIST
serves only the direct UDP/RTP/RTMP inputs, so it is exactly tcp,udp,rtp,rtmp.
The GH-106 assertions below moved with that: tls is asserted absent from the
direct list (HTTPS never takes it), and crypto is asserted on the relay list,
where AES-128 HLS segments are read.
"""
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

from stream_prober import FFPROBE_PROTOCOL_WHITELIST, RELAY_PROTOCOL_WHITELIST, StreamProber
from security.stream_outbound import ValidatedSubprocessInput


EXPECTED_WHITELIST = "tcp,udp,rtp,rtmp"
DIRECT_URL = "udp://239.0.0.1:1234"


@pytest.fixture(autouse=True)
def _allow_synthetic_subprocess_destination():
    @asynccontextmanager
    async def allowed(url, **_kwargs):
        yield ValidatedSubprocessInput(argument=url)

    with patch("stream_prober.validated_subprocess_input", allowed):
        yield


def _make_prober(**kwargs) -> StreamProber:
    """Build a StreamProber with test-friendly defaults."""
    mock_client = MagicMock()
    defaults = {
        "probe_timeout": 1,
        "black_screen_detection_enabled": True,
        "black_screen_sample_duration": 1,
    }
    defaults.update(kwargs)
    return StreamProber(client=mock_client, **defaults)


def _make_mock_process(stdout: bytes = b"{}", stderr: bytes = b"", returncode: int = 0):
    """Build an awaitable mock subprocess for asyncio.create_subprocess_exec."""
    mock_process = AsyncMock()

    async def mock_communicate():
        return (stdout, stderr)

    mock_process.communicate = mock_communicate
    mock_process.kill = Mock()
    mock_process.wait = AsyncMock()
    mock_process.returncode = returncode
    return mock_process


def test_protocol_whitelist_constant_matches_canonical_value():
    """The constant must match the value used in probe.py and stream_preview.py.

    Consistency is the point — divergent whitelists across sites create confusion
    and increase the odds someone "fixes" one and forgets the others.
    """
    assert FFPROBE_PROTOCOL_WHITELIST == EXPECTED_WHITELIST


def test_preview_direct_whitelist_matches_the_probe_direct_whitelist():
    """Previews of direct UDP/RTP/RTMP inputs take the same narrow list."""
    from routers.stream_preview import FFMPEG_PROTOCOL_WHITELIST

    assert FFMPEG_PROTOCOL_WHITELIST == EXPECTED_WHITELIST


@pytest.mark.asyncio
async def test_run_ffprobe_includes_protocol_whitelist():
    """_run_ffprobe must pass -protocol_whitelist to ffprobe.

    Without this flag an attacker who can write a stream URL into Dispatcharr
    can coerce the scheduled prober into dereferencing file://, concat:,
    subfile:, data:, etc. on the ECM host.
    """
    prober = _make_prober()
    captured_cmd = []

    async def fake_create_subprocess_exec(*args, **_kwargs):
        captured_cmd.extend(args)
        return _make_mock_process(stdout=b'{"streams": [], "format": {}}')

    with patch(
        "stream_prober.asyncio.create_subprocess_exec",
        side_effect=fake_create_subprocess_exec,
    ):
        await prober._run_ffprobe(DIRECT_URL)

    assert captured_cmd[0] == "ffprobe"
    assert "-protocol_whitelist" in captured_cmd, (
        f"-protocol_whitelist missing from ffprobe cmd: {captured_cmd}"
    )
    idx = captured_cmd.index("-protocol_whitelist")
    assert captured_cmd[idx + 1] == EXPECTED_WHITELIST


@pytest.mark.asyncio
async def test_detect_black_screen_includes_protocol_whitelist():
    """_detect_black_screen must pass -protocol_whitelist to ffmpeg.

    Same threat model as _run_ffprobe — the black-screen scan runs ffmpeg
    against URLs from Dispatcharr and must not dereference unsafe protocols.
    """
    prober = _make_prober()
    captured_cmd = []

    async def fake_create_subprocess_exec(*args, **_kwargs):
        captured_cmd.extend(args)
        return _make_mock_process(stderr=b"lavfi.signalstats.YAVG=50.0\n")

    with patch(
        "stream_prober.asyncio.create_subprocess_exec",
        side_effect=fake_create_subprocess_exec,
    ):
        await prober._detect_black_screen(DIRECT_URL)

    assert captured_cmd[0] == "ffmpeg"
    assert "-protocol_whitelist" in captured_cmd, (
        f"-protocol_whitelist missing from ffmpeg cmd: {captured_cmd}"
    )
    idx = captured_cmd.index("-protocol_whitelist")
    assert captured_cmd[idx + 1] == EXPECTED_WHITELIST


def test_direct_whitelist_carries_no_http_or_tls():
    """GH-106, moved (bead 043iy): HTTPS streams no longer need tls here.

    Every HTTP(S) input goes through the relay, where ECM's own client does
    the TLS handshake; FFmpeg only reads plain http from loopback. A direct
    input therefore has no use for http, https or tls.
    """
    protocols = set(FFPROBE_PROTOCOL_WHITELIST.split(","))
    assert protocols.isdisjoint({"http", "https", "tls", "crypto", "pipe"}), protocols


def test_relay_whitelist_includes_crypto_for_hls_aes_segments():
    """crypto is required for HLS variants with AES-128 encrypted segments.

    HLS reaches FFmpeg only through the relay, so crypto is locked into the
    relay whitelist (many IPTV providers use HLS+AES).
    """
    assert RELAY_PROTOCOL_WHITELIST.split(",") == ["http", "tcp", "crypto"]


def test_protocol_whitelist_excludes_dangerous_protocols():
    """Defence-in-depth: confirm the whitelist still blocks dangerous schemes.

    The GH-106 fix adds tls/crypto but MUST NOT add file://, data:, concat:,
    subfile:, async:, ffrtmphttp: etc., which are the protocols an attacker
    could weaponise by writing an exploit URL into Dispatcharr.
    """
    protocols = set(FFPROBE_PROTOCOL_WHITELIST.split(","))
    dangerous = {"file", "data", "concat", "concatf", "subfile", "async", "ffrtmphttp"}
    leaked = protocols & dangerous
    assert not leaked, (
        f"whitelist must not include dangerous protocols, found: {leaked}"
    )
