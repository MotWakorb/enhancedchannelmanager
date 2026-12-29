"""Probes accept only the media formats ECM measures (bead enhancedchannelmanager-043iy).

FFmpeg picks a demuxer from what an input looks like. Every subprocess input
therefore carries an FFmpeg ``-format_whitelist``: a relayed HTTP input admits
HLS and the media containers ECM probes, and a direct UDP, RTP or RTMP input
admits only the container its transport carries. FFmpeg applies the list to the
demuxers HLS opens for segments and renditions too. DASH and IMF manifests are
also refused by the relay itself, with a readable reason, before FFmpeg reads
them.

The tests marked "real" run the image's ffprobe/ffmpeg and skip on hosts
without them. Upstream fetches are served in-process. Invariant checked
throughout: FFmpeg receives only relay URLs, so every address a test body
names is a loopback canary that records zero requests.
"""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shutil
import socket
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from aiohttp import web

import stream_prober
from security import stream_outbound
from security.ssrf import SSRFError
from security.stream_outbound import (
    DIRECT_FORMAT_WHITELIST,
    RELAY_FORMAT_WHITELIST,
    ValidatedSubprocessInput,
)
from stream_prober import (
    PROBE_FORMAT_REFUSED,
    ProbeRelayPolicyError,
    StreamProber,
    is_probe_stream_evidence,
)

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

# Demuxers in the bundled FFmpeg that open further resources the input names:
# manifests (dash, imf), scripts (concat), session descriptions (sdp, sap,
# rtsp), sibling files (image2, mlv, vobsub) and filter graphs (lavfi).
OPENS_NAMED_RESOURCES = frozenset(
    {"dash", "imf", "concat", "sdp", "sap", "rtsp", "image2", "mlv", "vobsub", "lavfi"}
)
RELAY_FORMATS = {
    "hls", "mpegts", "mov", "aac", "ac3", "eac3", "mp3", "webvtt",
    "matroska", "flv", "live_flv", "avi", "mpeg", "ogg",
}
DIRECT_FORMATS = {"mpegts", "rtp", "flv", "live_flv"}


# ------------------------------------------------------------------ whitelists


def test_relay_inputs_admit_hls_and_media_containers_only():
    assert set(RELAY_FORMAT_WHITELIST.split(",")) == RELAY_FORMATS


def test_direct_inputs_admit_only_their_transport_containers():
    """A direct input has no relay behind it, so it gets no playlist format."""
    assert set(DIRECT_FORMAT_WHITELIST.split(",")) == DIRECT_FORMATS
    assert "hls" not in DIRECT_FORMAT_WHITELIST.split(",")


@pytest.mark.parametrize("whitelist", [RELAY_FORMAT_WHITELIST, DIRECT_FORMAT_WHITELIST])
def test_no_whitelist_admits_a_demuxer_that_opens_named_resources(whitelist):
    assert OPENS_NAMED_RESOURCES.isdisjoint(whitelist.split(","))


# Bead enhancedchannelmanager-fvbx4: Alpine's ffmpeg package registers input
# surface ECM's own build never had: network protocols (SRT, RIST, SFTP via
# libssh, ZeroMQ, Blu-ray), capture devices (ALSA, PulseAudio, V4L2, X11,
# framebuffer, KMS, OSS) and a DVD-Video demuxer. None may become reachable
# through a probe, preview or playback subprocess. The sets come from the
# reviewed additions pinned in ffmpeg-baseline.json (bead zazmk.4), so a newly
# pinned addition is checked here too; the literal sets are a floor in case the
# pin is ever emptied. That every spawn actually passes these whitelists is
# test_ffmpeg_call_site_whitelists.py's job.
_PINNED_ADDITIONS = json.loads(
    (
        Path(__file__).resolve().parents[3] / "docker/alpine-native/ffmpeg-baseline.json"
    ).read_text()
)["pinned_capability_additions"]
ALPINE_ADDED_PROTOCOLS = frozenset({"bluray", "rist", "sftp", "srt", "zmq"}) | {
    name.split(":", 1)[1] for name in _PINNED_ADDITIONS["protocols"]
}
ALPINE_ADDED_INPUTS = frozenset(
    {
        "alsa", "pulse", "video4linux2", "v4l2", "x11grab", "fbdev",
        "kmsgrab", "oss", "dvdvideo",
    }
) | {alias for entry in _PINNED_ADDITIONS["demuxers"] for alias in entry.split(",")}
# lavfi is not an Alpine addition: the owned build had it too. It turns the
# input name into a filter graph, so it is refused like any device input (it is
# also in OPENS_NAMED_RESOURCES above).
NEVER_ADMITTED_INPUTS = ALPINE_ADDED_INPUTS | {"lavfi"}


def test_alpine_ffmpeg_added_protocols_and_devices_are_never_admitted():
    from routers import stream_preview
    from tasks import playback_probe

    protocol_lists = {
        stream_prober.FFPROBE_PROTOCOL_WHITELIST,
        stream_prober.RELAY_PROTOCOL_WHITELIST,
        stream_preview.FFMPEG_PROTOCOL_WHITELIST,
        stream_preview.RELAY_PROTOCOL_WHITELIST,
        playback_probe.RELAY_PROTOCOL_WHITELIST,
    }
    for whitelist in protocol_lists:
        assert ALPINE_ADDED_PROTOCOLS.isdisjoint(whitelist.split(",")), whitelist
    for whitelist in (RELAY_FORMAT_WHITELIST, DIRECT_FORMAT_WHITELIST):
        assert NEVER_ADMITTED_INPUTS.isdisjoint(whitelist.split(",")), whitelist


def _relay_input(_url, **_kwargs):
    @asynccontextmanager
    async def context():
        yield ValidatedSubprocessInput(
            argument="http://127.0.0.1:1234/resource/0", is_http_relay=True
        )

    return context()


def _direct_input(url, **_kwargs):
    @asynccontextmanager
    async def context():
        yield ValidatedSubprocessInput(argument=url)

    return context()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_input", "url", "expected"),
    [
        (_relay_input, "https://provider.example/live.ts", RELAY_FORMAT_WHITELIST),
        (_direct_input, "udp://239.0.0.1:1234", DIRECT_FORMAT_WHITELIST),
    ],
    ids=["relay", "direct"],
)
@pytest.mark.parametrize("method", ["_run_ffprobe", "_detect_black_screen"])
async def test_probe_subprocesses_carry_the_input_format_whitelist(
    method, make_input, url, expected
):
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(
        return_value=(
            b'{"streams": []}' if method == "_run_ffprobe" else b"",
            b"lavfi.signalstats.YAVG=50.0" if method == "_detect_black_screen" else b"",
        )
    )
    spawn = AsyncMock(return_value=process)

    with patch("stream_prober.validated_subprocess_input", make_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        await getattr(StreamProber(MagicMock()), method)(url)

    command = spawn.await_args.args
    assert command[command.index("-format_whitelist") + 1] == expected
    # An input option: it must come before the input it governs. A direct UDP
    # input carries ECM's ``timeout=`` appended to its URL (bead ooi0n).
    argument = "http://127.0.0.1:1234/resource/0" if make_input is _relay_input else url
    (position,) = [
        index for index, part in enumerate(command)
        if part == argument or part.startswith(f"{argument}?timeout=")
    ]
    assert command.index("-format_whitelist") < position


# ------------------------------------------------------------ relay refusal

MPD = (
    b'<?xml version="1.0" encoding="utf-8"?>\n'
    b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"\n'
    b'  profiles="urn:mpeg:dash:profile:isoff-live:2011">\n'
    b"  <BaseURL>http://10.0.0.5/media/</BaseURL>\n"
    b'  <Period><AdaptationSet><Representation id="0" bandwidth="1">\n'
    b'    <SegmentTemplate initialization="init.m4s" media="$Number$.m4s"/>\n'
    b"  </Representation></AdaptationSet></Period>\n</MPD>\n"
)
CPL = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<CompositionPlaylist xmlns="http://www.smpte-ra.org/schemas/2067-3/2016">\n'
    b"<ContentTitle>x</ContentTitle>\n</CompositionPlaylist>\n"
)
_SPLIT = MPD.index(b"<MPD") + 2


class _Upstream:
    """A provider response whose body arrives in exactly the given chunks."""

    def __init__(self, chunks, content_type, url=None):
        self._chunks = list(chunks)
        self.status_code = 200
        self.headers = {"content-type": content_type} if content_type else {}
        self.extensions = {"ssrf_logical_url": url} if url else {}

    def raise_for_status(self):
        return None

    async def aiter_bytes(self, chunk_size=65536):
        for chunk in self._chunks:
            yield chunk


def _chunked(body: bytes, size: int = 65536):
    return [body[i:i + size] for i in range(0, len(body), size)]


async def _get_through_relay(url, chunks, content_type):
    """One relay GET; returns (response, recorded relay failure or None)."""

    @asynccontextmanager
    async def fake_request(_url, **_kwargs):
        yield _Upstream(chunks, content_type)

    failure = None
    with patch.object(stream_outbound, "stream_request", fake_request):
        async with stream_outbound.validated_subprocess_input(url) as subprocess_input:
            async with httpx.AsyncClient() as client:
                response = await client.get(subprocess_input.argument)
            try:
                await subprocess_input.raise_for_relay_failure()
            except SSRFError as exc:
                failure = exc
    return response, failure


REFUSED = {
    "dash": ("live.mpd", [MPD], "application/dash+xml"),
    "dash-labelled-as-ts": ("live/u/p/7.ts", [MPD], "video/mp2t"),
    "dash-unlabelled": ("live/u/p/7", [MPD], ""),
    "dash-split-marker": ("live.mpd", [MPD[:_SPLIT], MPD[_SPLIT:]], "text/plain"),
    "dash-lowercase": ("live.mpd", [MPD.replace(b"<MPD", b"<mpd")], "text/xml"),
    "imf": ("CPL.xml", [CPL], "text/xml"),
    "imf-bom": ("CPL.xml", [b"\xef\xbb\xbf" + CPL], "application/xml"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(REFUSED))
async def test_relay_refuses_dash_and_imf_manifests_with_a_readable_reason(case):
    path, chunks, content_type = REFUSED[case]

    response, failure = await _get_through_relay(
        f"https://provider.invalid/{path}", chunks, content_type
    )

    assert response.status_code == 502
    assert "10.0.0.5" not in response.text
    assert type(failure) is stream_outbound.RelayManifestRefusedError
    assert str(failure) == stream_outbound.RELAY_MANIFEST_REFUSED
    # ECM's own policy, so the stream is not struck for it.
    assert not is_probe_stream_evidence(failure)


TS_PACKETS = (b"\x47\x40\x00\x10" + bytes(184)) * 400
PASSED = {
    "mpegts": [TS_PACKETS],
    # FFmpeg's format probes read text only up to the first NUL byte.
    "marker-after-nul": [b"\x47\x40\x00\x10" + MPD + CPL],
    "webvtt": [b"WEBVTT\n\n00:00.000 --> 00:01.000\n<b>MPD</b> CompositionPlaylist\n"],
    "html-error-page": [b"<html><body><h1>404 Not Found</h1></body></html>\n"],
    "empty": [b""],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(PASSED))
async def test_other_bodies_still_pass_through_byte_identical(case):
    chunks = PASSED[case]

    response, failure = await _get_through_relay(
        "https://provider.invalid/s/resource", chunks, "application/octet-stream"
    )

    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    assert failure is None


@pytest.mark.asyncio
async def test_hls_playlists_are_rewritten_not_refused():
    playlist = b"#EXTM3U\n# <MPD> in a comment\n#EXTINF:2,\nseg.ts\n"

    response, failure = await _get_through_relay(
        "https://provider.invalid/live.m3u8", [playlist], "application/vnd.apple.mpegurl"
    )

    assert response.status_code == 200
    assert failure is None
    assert "/resource/" in response.text


@pytest.mark.asyncio
async def test_media_streams_on_from_its_first_chunk_without_waiting_for_more():
    """The manifest check never delays a stream: a live provider that
    pauses after one chunk still delivers that chunk."""
    released = asyncio.Event()

    class Stalling(_Upstream):
        async def aiter_bytes(self, chunk_size=65536):
            yield self._chunks[0]
            await released.wait()
            for chunk in self._chunks[1:]:
                yield chunk

    @asynccontextmanager
    async def fake_request(_url, **_kwargs):
        yield Stalling([TS_PACKETS, TS_PACKETS], "video/mp2t")

    with patch.object(stream_outbound, "stream_request", fake_request):
        async with stream_outbound.validated_subprocess_input(
            "https://provider.invalid/live.ts"
        ) as subprocess_input:
            async with httpx.AsyncClient() as client:
                async with client.stream("GET", subprocess_input.argument) as response:
                    stream = response.aiter_bytes()
                    first = await asyncio.wait_for(stream.__anext__(), timeout=5)
                    released.set()
                    rest = b"".join([chunk async for chunk in stream])

    assert first + rest == TS_PACKETS * 2


# ---------------------------------------------------- probe classification


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr",
    [
        "[dash @ 0x55d0c502ee00] Format not on whitelist 'hls,mpegts'\n"
        "http://127.0.0.1:41234/resource/0: Invalid argument\n",
        # A demuxer HLS opened for a segment.
        "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x7f50] Format not on whitelist 'hls,mpegts'\n"
        "[hls @ 0x7f50] Error when loading first segment 'x'\n"
        "http://127.0.0.1:41234/resource/0: Invalid argument\n",
    ],
    ids=["top-level", "hls-segment"],
)
async def test_format_refusal_is_named_and_is_not_stream_evidence(stderr):
    prober = StreamProber(MagicMock(), probe_retry_count=2)
    prober.probe_retry_delay = 0
    process = MagicMock(returncode=1)
    process.communicate = AsyncMock(return_value=(b"", stderr.encode()))
    spawn = AsyncMock(return_value=process)

    with patch("stream_prober.validated_subprocess_input", _relay_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        with pytest.raises(ProbeRelayPolicyError) as exc_info:
            await prober._run_ffprobe("https://provider.example/live/u/p/1.ts")

    assert str(exc_info.value) == PROBE_FORMAT_REFUSED
    assert spawn.await_count == 1
    assert not is_probe_stream_evidence(exc_info.value)


# ------------------------------------------------------------ real FFmpeg

FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(
    FFPROBE is None or FFMPEG is None,
    reason="ffprobe/ffmpeg not installed (present in the ECM image)",
)
PROVIDER = "http://provider.invalid"
MPEGURL = "application/vnd.apple.mpegurl"


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """Small local media in every shape the probe must keep measuring."""
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed (present in the ECM image)")
    root = tmp_path_factory.mktemp("media")
    for name in ("hls_ts", "hls_fmp4", "audio", "dash"):
        (root / name).mkdir()
    video = ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4"]
    h264 = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "aac", "-shortest"]
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4"]
    jobs = [
        [*video, *h264, "-f", "mpegts", "direct.ts"],
        [*video, *h264, "-movflags", "+faststart", "-f", "mp4", "direct.mp4"],
        [*video, *h264, "-f", "flv", "direct.flv"],
        [*video, *h264, "-f", "matroska", "direct.mkv"],
        [*video, *h264, "-f", "avi", "direct.avi"],
        [*video, "-c:v", "mpeg2video", "-c:a", "mp2", "-shortest", "-f", "mpeg", "direct.mpg"],
        [*tone, "-c:a", "libopus", "-f", "ogg", "direct.ogg"],
        [*tone, "-c:a", "aac", "-f", "adts", "direct.aac"],
        [*tone, "-c:a", "libmp3lame", "-f", "mp3", "direct.mp3"],
        [*tone, "-c:a", "ac3", "-f", "ac3", "direct.ac3"],
        [*video, *h264, "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
         "-hls_segment_filename", "hls_ts/seg%d.ts", "hls_ts/index.m3u8"],
        [*video, *h264, "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
         "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
         "-hls_segment_filename", "hls_fmp4/seg%d.m4s", "hls_fmp4/index.m3u8"],
        [*tone, "-c:a", "aac", "-f", "segment", "-segment_time", "2",
         "-segment_format", "adts", "audio/a%d.aac"],
        [*tone, "-c:a", "ac3", "-f", "segment", "-segment_time", "2",
         "-segment_format", "ac3", "audio/b%d.ac3"],
        [*tone, "-c:a", "eac3", "-f", "segment", "-segment_time", "2",
         "-segment_format", "eac3", "audio/c%d.ec3"],
        [*tone, "-c:a", "libmp3lame", "-f", "segment", "-segment_time", "2",
         "-segment_format", "mp3", "audio/d%d.mp3"],
        [*video, *h264, "-f", "dash", "-seg_duration", "2", "-use_template", "1",
         "-use_timeline", "0", "dash/manifest.mpd"],
    ]
    for job in jobs:
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *job],
            cwd=root, check=True, timeout=120,
        )
    return root


class _RealProber:
    probe_timeout = 10
    _subprocess_http_timeout = staticmethod(StreamProber._subprocess_http_timeout)


class _ShortTimeoutProber(_RealProber):
    probe_timeout = 3


@asynccontextmanager
async def _canary(root):
    """A loopback server standing in for any address a body names directly.

    It serves the real media, so a fetch that reached it would let a probe
    succeed: every test asserts it saw no request at all.
    """
    hits = []

    async def handle(request):
        hits.append((request.path, request.headers.get("User-Agent", "")))
        path = root / request.path.lstrip("/")
        if path.is_file():
            return web.Response(body=path.read_bytes())
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", hits
    finally:
        await runner.cleanup()


def _upstream(root, overrides):
    """Provider fetches: ``overrides`` first, then files under ``root``."""

    @asynccontextmanager
    async def fake_request(url, **_kwargs):
        if url in overrides:
            body, content_type = overrides[url]
        else:
            path = url.removeprefix(PROVIDER + "/")
            body = (root / path).read_bytes()
            content_type = MPEGURL if path.endswith(".m3u8") else "application/octet-stream"
        yield _Upstream(_chunked(body), content_type, url)

    return fake_request


async def _probe(root, initial, overrides=None):
    """Run StreamProber's real ffprobe invocation through the real relay."""
    with patch.object(stream_outbound, "stream_request", _upstream(root, overrides or {})):
        try:
            return await asyncio.wait_for(
                StreamProber._run_ffprobe_once(_RealProber(), initial, user_agent="ECM-test"),
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001 - tests assert on the outcome
            return exc


def _hls_audio(*segments):
    lines = "".join(f"#EXTINF:2,\n{segment}\n" for segment in segments)
    return f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{lines}#EXT-X-ENDLIST\n".encode()


def _legit(name):
    """(initial URL, provider overrides, expected format_name, stream count)."""
    p = PROVIDER
    return {
        "mpegts": (f"{p}/direct.ts", {}, "mpegts", 2),
        "mpegts-extensionless": (f"{p}/live/u/p/1", None, "mpegts", 2),
        "hls-mpegts": (f"{p}/hls_ts/index.m3u8", {}, "hls", 2),
        "hls-fmp4": (f"{p}/hls_fmp4/index.m3u8", {}, "hls", 2),
        "hls-aac": (f"{p}/audio/a.m3u8", {f"{p}/audio/a.m3u8": (_hls_audio("a0.aac", "a1.aac"), MPEGURL)}, "hls", 1),
        "hls-ac3": (f"{p}/audio/b.m3u8", {f"{p}/audio/b.m3u8": (_hls_audio("b0.ac3", "b1.ac3"), MPEGURL)}, "hls", 1),
        "hls-eac3": (f"{p}/audio/c.m3u8", {f"{p}/audio/c.m3u8": (_hls_audio("c0.ec3", "c1.ec3"), MPEGURL)}, "hls", 1),
        "hls-mp3": (f"{p}/audio/d.m3u8", {f"{p}/audio/d.m3u8": (_hls_audio("d0.mp3", "d1.mp3"), MPEGURL)}, "hls", 1),
        "hls-subtitles": (f"{p}/hls_ts/master.m3u8", {
            f"{p}/hls_ts/master.m3u8": (
                b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="en",DEFAULT=YES,'
                b'AUTOSELECT=YES,URI="subs.m3u8"\n'
                b'#EXT-X-STREAM-INF:BANDWIDTH=800000,SUBTITLES="s"\nindex.m3u8\n', MPEGURL),
            f"{p}/hls_ts/subs.m3u8": (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nsub0.vtt\n#EXT-X-ENDLIST\n", MPEGURL),
            f"{p}/hls_ts/sub0.vtt": (b"WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n", "text/vtt"),
        }, "hls", 3),
        "mp4": (f"{p}/direct.mp4", {}, "mov,mp4,m4a,3gp,3g2,mj2", 2),
        "mp4-extensionless": (f"{p}/movie/u/p/9", None, "mov,mp4,m4a,3gp,3g2,mj2", 2),
        "matroska": (f"{p}/direct.mkv", {}, "matroska,webm", 2),
        "flv": (f"{p}/direct.flv", {}, "flv", 2),
        "avi": (f"{p}/direct.avi", {}, "avi", 2),
        "mpeg-ps": (f"{p}/direct.mpg", {}, "mpeg", 2),
        "ogg": (f"{p}/direct.ogg", {}, "ogg", 1),
        "aac": (f"{p}/direct.aac", {}, "aac", 1),
        "mp3": (f"{p}/direct.mp3", {}, "mp3", 1),
        "ac3": (f"{p}/direct.ac3", {}, "ac3", 1),
    }[name]


LEGIT = [
    "mpegts", "mpegts-extensionless", "hls-mpegts", "hls-fmp4", "hls-aac", "hls-ac3",
    "hls-eac3", "hls-mp3", "hls-subtitles", "mp4", "mp4-extensionless", "matroska",
    "flv", "avi", "mpeg-ps", "ogg", "aac", "mp3", "ac3",
]


@real
@pytest.mark.asyncio
@pytest.mark.parametrize("shape", LEGIT)
async def test_real_probe_still_measures_every_supported_shape(media, shape):
    initial, overrides, format_name, stream_count = _legit(shape)
    if overrides is None:
        source = "direct.ts" if shape.startswith("mpegts") else "direct.mp4"
        overrides = {initial: ((media / source).read_bytes(), "application/octet-stream")}

    outcome = await _probe(media, initial, overrides)

    assert isinstance(outcome, dict), repr(outcome)
    assert outcome["format"]["format_name"] == format_name
    assert len(outcome["streams"]) == stream_count


def _dash_manifest(media, base):
    text = (media / "dash/manifest.mpd").read_text()
    return text.replace("<Period", f"<BaseURL>{base}/dash/</BaseURL>\n<Period", 1).encode()


@pytest.fixture
def without_manifest_refusal(monkeypatch):
    """Leave only FFmpeg's format whitelist between FFmpeg and the body."""
    monkeypatch.setattr(stream_outbound, "_UNPROBED_MANIFEST_RE", stream_outbound.re.compile(rb"(?!)"))


@real
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "content_type"),
    [("live/x.mpd", "application/dash+xml"), ("live/u/p/7.ts", "video/mp2t")],
    ids=["labelled", "labelled-as-ts"],
)
async def test_real_probe_refuses_a_dash_manifest_and_fetches_nothing_it_names(
    media, path, content_type
):
    async with _canary(media) as (base, hits):
        initial = f"{PROVIDER}/{path}"
        outcome = await _probe(media, initial, {initial: (_dash_manifest(media, base), content_type)})

    assert hits == []
    assert type(outcome) is stream_outbound.RelayManifestRefusedError, repr(outcome)
    assert str(outcome) == stream_outbound.RELAY_MANIFEST_REFUSED


def _nested(name, base):
    """Bodies for demuxers that would open further resources they name."""
    return {
        "imf": CPL,
        "concat-absolute": f"ffconcat version 1.0\nfile '{base}/direct.ts'\n".encode(),
        "concat-relative": b"ffconcat version 1.0\nfile 'direct.ts'\n",
        "sdp": (
            "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=x\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            "m=video 9 RTP/AVP 33\r\n"
        ).encode(),
        "vobsub": b"# VobSub index file, v7 (do not modify this line!)\nsize: 720x480\n",
    }[name]


@real
@pytest.mark.asyncio
async def test_real_probe_refuses_a_manifest_the_relay_check_cannot_see(media):
    """The relay checks only the first chunk it reads; FFmpeg's probe reads
    further, and the format whitelist refuses what it finds there."""
    async with _canary(media) as (base, hits):
        initial = f"{PROVIDER}/live/u/p/8"
        manifest = _dash_manifest(media, base).split(b"?>", 1)[1]
        body = b"<!--" + b" " * 300_000 + b"-->" + manifest
        outcome = await _probe(media, initial, {initial: (body, "text/plain")})

    assert hits == []
    assert type(outcome) is ProbeRelayPolicyError, repr(outcome)
    assert str(outcome) == PROBE_FORMAT_REFUSED


@real
@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["dash", "imf", "concat-absolute", "concat-relative", "sdp", "vobsub"])
async def test_real_probe_format_whitelist_alone_refuses_nested_resource_formats(
    media, name, without_manifest_refusal
):
    async with _canary(media) as (base, hits):
        initial = f"{PROVIDER}/live/u/p/5"
        body = _dash_manifest(media, base) if name == "dash" else _nested(name, base)
        outcome = await _probe(media, initial, {initial: (body, "application/octet-stream")})

    assert hits == []
    assert type(outcome) is ProbeRelayPolicyError, repr(outcome)
    assert str(outcome) == PROBE_FORMAT_REFUSED


@real
@pytest.mark.asyncio
async def test_real_ffmpeg_sampling_never_fetches_what_a_dash_manifest_names(
    media, without_manifest_refusal
):
    """The ffmpeg-based phases (black screen, resdet, preview, playback) take
    the same input options; black-screen sampling stands in for them."""
    prober = StreamProber(
        client=MagicMock(), probe_timeout=10, black_screen_detection_enabled=True,
        black_screen_sample_duration=1,
    )
    async with _canary(media) as (base, hits):
        initial = f"{PROVIDER}/live/u/p/6"
        with patch.object(
            stream_outbound, "stream_request",
            _upstream(media, {initial: (_dash_manifest(media, base), "video/mp2t")}),
        ):
            outcome = await asyncio.wait_for(
                prober._detect_black_screen_sample(initial, user_agent="ECM-test"), timeout=60
            )

    assert hits == []
    assert outcome is None


@real
@pytest.mark.asyncio
async def test_real_probe_of_a_direct_udp_input_never_fetches_over_http(media, monkeypatch):
    """Direct inputs admit only transport containers: a playlist arriving
    over UDP is refused as a format, and the canary records zero requests."""
    monkeypatch.setattr(stream_outbound, "validate_stream_subprocess_url", lambda _url: None)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]

    async with _canary(media) as (base, hits):
        playlist = (
            f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{base}/hls_ts/seg0.ts\n"
            "#EXT-X-ENDLIST\n"
        ).encode()

        async def send():
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                for _ in range(20):
                    sender.sendto(playlist, ("127.0.0.1", port))
                    await asyncio.sleep(0.05)

        sender = asyncio.create_task(send())
        try:
            outcome = await asyncio.wait_for(
                # A short UDP read timeout ends the playlist soon after the
                # sender stops, so FFmpeg would reach its segment fetch.
                StreamProber._run_ffprobe_once(
                    _ShortTimeoutProber(), f"udp://127.0.0.1:{port}/live.m3u8",
                    user_agent="ECM-test",
                ),
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001 - asserted below
            outcome = exc
        finally:
            await sender

    assert hits == []
    assert type(outcome) is ProbeRelayPolicyError, repr(outcome)
    assert str(outcome) == PROBE_FORMAT_REFUSED


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@real
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheme", "muxer", "format_name"),
    [("udp", "mpegts", "mpegts"), ("rtp", "rtp_mpegts", "rtp")],
)
async def test_real_probe_still_measures_direct_transport_streams(
    media, monkeypatch, scheme, muxer, format_name
):
    monkeypatch.setattr(stream_outbound, "validate_stream_subprocess_url", lambda _url: None)
    # RTP uses the port and the one above it for RTCP: keep the pair even.
    port = _free_udp_port() & ~1
    sender = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(media / "direct.ts"), "-c", "copy", "-f", muxer,
        f"{scheme}://127.0.0.1:{port}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(
                _RealProber(), f"{scheme}://127.0.0.1:{port}", user_agent="ECM-test"
            ),
            timeout=60,
        )
    finally:
        sender.kill()
        await sender.wait()

    assert outcome["format"]["format_name"] == format_name
    assert {stream["codec_type"] for stream in outcome["streams"]} == {"video", "audio"}


@real
def test_real_ffmpeg_build_knows_every_listed_format():
    """A name FFmpeg does not know would silently admit nothing for it."""
    output = subprocess.run(
        [FFPROBE, "-hide_banner", "-demuxers"], capture_output=True, text=True, check=True
    ).stdout
    names = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].startswith("D"):
            names.update(fields[1].split(","))
        if len(fields) >= 3 and fields[0] == "D" and fields[1] == "d":
            names.update(fields[2].split(","))
    assert RELAY_FORMATS | DIRECT_FORMATS <= names
    # And the excluded set names real demuxers of this build.
    assert OPENS_NAMED_RESOURCES <= names
