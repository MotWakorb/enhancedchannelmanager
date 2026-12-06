"""Direct RTMP probes connect to the provider (bead enhancedchannelmanager-g0zj1).

FFmpeg's ``-timeout`` input option means something different per protocol
(FFmpeg 8.1.3, ``ffprobe -h protocol=<name>``):

* ``http`` (the relay) and ``udp``: socket I/O / read timeout in microseconds.
  FFmpeg's UDP protocol also reads ``timeout`` from its URL query, after the
  option and in its place, so ECM appends it there as well, as the last
  parameter (bead enhancedchannelmanager-ooi0n).
* ``rtp``: the RTP demuxer opens its URL itself, so the option never reaches
  the protocol, and once packets arrive ffmpeg rejects the unused option
  ("Option not found"), so it could not read a live RTP input at all. The
  RTP protocol reads ``timeout`` from its URL query instead, so ECM appends
  it there, as the last parameter, after SSRF validation and passes no input
  option (bead enhancedchannelmanager-3b5t2).
* ``rtmp``: "Maximum timeout (in seconds) to wait for incoming connections ...
  Implies -rtmp_listen 1". With ECM's microsecond value, ffprobe listened on
  the provider's address instead of connecting to it.

So an RTMP input gets the generic ``-rw_timeout`` (microseconds, every
protocol, never a mode switch) instead, and any scheme ECM has not measured
does too. The tests marked "real" run the image's ffprobe/ffmpeg against a
loopback RTMP fixture and skip on hosts without them.
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.parse import parse_qsl, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import stream_prober as stream_prober_module
from security import stream_outbound
from security.ssrf import SSRFError
from security.stream_outbound import (
    ValidatedSubprocessInput,
    input_io_timeout,
    input_io_timeout_options,
)
from stream_prober import ProbeNetworkRouteError, StreamProber

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

RELAY_URL = "http://127.0.0.1:1234/resource/0"


# ------------------------------------------------------------ option per scheme


@pytest.mark.parametrize(
    "argument",
    [RELAY_URL, "udp://239.0.0.1:1234", "UDP://239.0.0.1:1234"],
)
def test_inputs_whose_timeout_is_an_io_timeout_keep_it(argument):
    assert input_io_timeout_options(argument, 15_000_000) == ["-timeout", "15000000"]
    assert input_io_timeout(argument, 15_000_000)[0] == ["-timeout", "15000000"]


def test_the_relay_input_is_passed_unchanged():
    assert input_io_timeout(RELAY_URL, 15_000_000) == (["-timeout", "15000000"], RELAY_URL)


@pytest.mark.parametrize("argument", ["rtp://239.0.0.1:5000", "RTP://239.0.0.1:5000"])
def test_rtp_inputs_get_no_input_option(argument):
    # ffmpeg rejects a live RTP input that carries -timeout or -rw_timeout.
    assert input_io_timeout_options(argument, 15_000_000) == []


@pytest.mark.parametrize(
    "argument",
    [
        "rtmp://provider.example/live/stream",
        "RTMP://provider.example:1935/live/stream",
        # Schemes ECM has not measured get the generic option, never one
        # whose meaning differs per protocol.
        "rtmps://provider.example/live/stream",
        "tcp://provider.example:9000",
        "",
    ],
)
def test_other_inputs_use_the_generic_io_timeout(argument):
    options = input_io_timeout_options(argument, 15_000_000)
    assert options == ["-rw_timeout", "15000000"]
    assert "-timeout" not in options
    assert input_io_timeout(argument, 15_000_000) == (options, argument)


# ------------------------------------------------- RTP: timeout in the URL query


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("rtp://239.0.0.1:5000", "rtp://239.0.0.1:5000?timeout=15000000"),
        ("RTP://239.0.0.1:5000", "RTP://239.0.0.1:5000?timeout=15000000"),
        ("rtp://239.0.0.1:5000?", "rtp://239.0.0.1:5000?timeout=15000000"),
        # A unicast host is also the local address of both RTP sockets, just
        # before ECM's timeout (bead enhancedchannelmanager-almrn).
        (
            "rtp://[2001:db8::1]:5000",
            "rtp://[2001:db8::1]:5000?localaddr=2001:db8::1&timeout=15000000",
        ),
        (
            "rtp://provider.example:5000/feed",
            "rtp://provider.example:5000/feed?localaddr=provider.example&timeout=15000000",
        ),
        # An existing query is preserved byte for byte, before ECM's value.
        (
            "rtp://239.0.0.1:5000?sources=192.0.2.7&ttl=4",
            "rtp://239.0.0.1:5000?sources=192.0.2.7&ttl=4&timeout=15000000",
        ),
        # FFmpeg 8.1.3 applies the query left to right, so the last
        # ``timeout`` (key names URL-decoded) is the one in effect: ECM's.
        (
            "rtp://239.0.0.1:5000?timeout=0&localport=5002",
            "rtp://239.0.0.1:5000?timeout=0&localport=5002&timeout=15000000",
        ),
        ("rtp://239.0.0.1:5000?time%6Fut=0", "rtp://239.0.0.1:5000?time%6Fut=0&timeout=15000000"),
        ("rtp://239.0.0.1:5000?a=%3F%26&b", "rtp://239.0.0.1:5000?a=%3F%26&b&timeout=15000000"),
        # A query ending in "&": FFmpeg skips the empty key between the two.
        ("rtp://h:5000?a=1&", "rtp://h:5000?a=1&&localaddr=h&timeout=15000000"),
    ],
)
def test_rtp_input_carries_the_timeout_as_the_last_query_parameter(url, expected):
    options, argument = input_io_timeout(url, 15_000_000)
    assert (options, argument) == ([], expected)
    # The validated scheme, host and port are byte-identical, and the URL as
    # given is kept whole as a prefix.
    assert argument.split("?", 1)[0] == url.split("?", 1)[0]
    assert argument.startswith(url.rstrip("?"))
    before, after = urlsplit(url), urlsplit(argument)
    assert (after.scheme, after.netloc, after.hostname, after.port, after.path) == (
        before.scheme, before.netloc, before.hostname, before.port, before.path
    )
    assert parse_qsl(after.query, keep_blank_values=True)[-1] == ("timeout", "15000000")


@pytest.mark.parametrize(
    "url",
    [
        "rtp://239.0.0.1:5000#x", "rtp://239.0.0.1:5000#x?timeout=0", "rtp://h:5000?a=1#f",
        "udp://239.0.0.1:1234#x", "udp://239.0.0.1:1234#x?timeout=0", "udp://h:1234?a=1#f",
    ],
)
def test_rtp_or_udp_input_with_a_fragment_is_refused(url):
    # FFmpeg's RTP and UDP protocols take their query from the first "?" and
    # ignore "#", so Python and FFmpeg would read different queries.
    with pytest.raises(SSRFError):
        input_io_timeout(url, 15_000_000)


# ------------------------------------------- UDP: timeout in the URL query too


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("udp://239.0.0.1:1234", "udp://239.0.0.1:1234?timeout=15000000"),
        ("UDP://239.0.0.1:1234", "UDP://239.0.0.1:1234?timeout=15000000"),
        ("udp://239.0.0.1:1234?", "udp://239.0.0.1:1234?timeout=15000000"),
        ("udp://@239.0.0.1:1234", "udp://@239.0.0.1:1234?timeout=15000000"),
        ("udp://[2001:db8::1]:1234", "udp://[2001:db8::1]:1234?timeout=15000000"),
        ("udp://provider.example:1234/feed", "udp://provider.example:1234/feed?timeout=15000000"),
        # An existing query is preserved byte for byte, before ECM's value.
        (
            "udp://239.0.0.1:1234?fifo_size=1000000&overrun_nonfatal=1",
            "udp://239.0.0.1:1234?fifo_size=1000000&overrun_nonfatal=1&timeout=15000000",
        ),
        # FFmpeg 8.1.3's udp_open applies the query left to right after the
        # -timeout option, URL-decoding each key, so the last ``timeout`` is
        # the one in effect: ECM's.
        (
            "udp://239.0.0.1:1234?timeout=0&pkt_size=1316",
            "udp://239.0.0.1:1234?timeout=0&pkt_size=1316&timeout=15000000",
        ),
        ("udp://239.0.0.1:1234?time%6Fut=0", "udp://239.0.0.1:1234?time%6Fut=0&timeout=15000000"),
        ("udp://239.0.0.1:1234?a=%3F%26&b", "udp://239.0.0.1:1234?a=%3F%26&b&timeout=15000000"),
        # A query ending in "&": FFmpeg skips the empty key between the two.
        ("udp://h:1234?a=1&", "udp://h:1234?a=1&&timeout=15000000"),
    ],
)
def test_udp_input_keeps_its_option_and_carries_the_timeout_as_the_last_query_parameter(
    url, expected
):
    options, argument = input_io_timeout(url, 15_000_000)
    # The option stays: FFmpeg reads the URL query after it, so with ECM's
    # value last in the query both say the same thing.
    assert (options, argument) == (["-timeout", "15000000"], expected)
    assert argument.startswith(url.rstrip("?"))
    before, after = urlsplit(url), urlsplit(argument)
    assert (after.scheme, after.netloc, after.hostname, after.port, after.path) == (
        before.scheme, before.netloc, before.hostname, before.port, before.path
    )
    assert parse_qsl(after.query, keep_blank_values=True)[-1] == ("timeout", "15000000")


@pytest.mark.parametrize("microseconds", [0, -1, 1.5, 3e6, True, "3000000", None])
def test_timeout_must_be_a_positive_integer(microseconds):
    for url in ("rtp://239.0.0.1:5000", "udp://239.0.0.1:1234", "rtmp://h/live/s"):
        with pytest.raises((TypeError, ValueError)):
            input_io_timeout(url, microseconds)


# --------------------------------------------------------------- call sites


def _direct_input(url, **_kwargs):
    @asynccontextmanager
    async def context():
        yield ValidatedSubprocessInput(argument=url)

    return context()


def _relay_input(_url, **_kwargs):
    @asynccontextmanager
    async def context():
        yield ValidatedSubprocessInput(argument=RELAY_URL, is_http_relay=True)

    return context()


def _assert_input_option(command, argument, option, value):
    bounded = f"{argument}?timeout={value}"
    if option is None:
        # RTP: the value is in the URL query and no input option is passed.
        assert "-timeout" not in command and "-rw_timeout" not in command
        assert bounded in command
        assert argument not in command
        return
    if argument.startswith("udp://"):
        # UDP: the option, and the value last in the URL query as well.
        assert argument not in command
        argument = bounded
    assert command[command.index(option) + 1] == value
    # An input option: it must come before the input it governs.
    assert command.index(option) < command.index(argument)
    other = "-timeout" if option == "-rw_timeout" else "-rw_timeout"
    assert other not in command


CASES = [
    (_direct_input, "rtmp://provider.example/live/stream", "-rw_timeout"),
    (_direct_input, "udp://239.0.0.1:1234", "-timeout"),
    (_direct_input, "rtp://239.0.0.1:5000", None),
    (_relay_input, "https://provider.example/live.ts", "-timeout"),
]
CASE_IDS = ["rtmp", "udp", "rtp", "relay"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("make_input", "url", "option"), CASES, ids=CASE_IDS)
async def test_metadata_probe_bounds_io_with_the_option_for_its_protocol(make_input, url, option):
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b'{"streams": []}', b""))
    spawn = AsyncMock(return_value=process)
    prober = StreamProber(MagicMock(), probe_timeout=12)

    with patch("stream_prober.validated_subprocess_input", make_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        await prober._run_ffprobe_once(url, user_agent="ECM-test")

    argument = RELAY_URL if make_input is _relay_input else url
    _assert_input_option(spawn.await_args.args, argument, option, "12000000")


@pytest.mark.asyncio
@pytest.mark.parametrize(("make_input", "url", "option"), CASES, ids=CASE_IDS)
async def test_black_screen_detection_bounds_io_with_the_option_for_its_protocol(
    make_input, url, option
):
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b"", b"lavfi.signalstats.YAVG=50.0"))
    spawn = AsyncMock(return_value=process)

    with patch("stream_prober.validated_subprocess_input", make_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        await StreamProber(MagicMock())._detect_black_screen(url)

    argument = RELAY_URL if make_input is _relay_input else url
    _assert_input_option(spawn.await_args.args, argument, option, "15000000")


@pytest.fixture
def isolated_resdet_lock(tmp_path: Path, monkeypatch):
    production_lock = stream_prober_module.ResdetPipelineLock

    def lock_factory(path):
        if path == stream_prober_module.RESDET_PIPELINE_LOCK_PATH:
            path = tmp_path / "resdet.pipeline.lock"
        return production_lock(path, poll_interval=0.001)

    monkeypatch.setattr(stream_prober_module, "ResdetPipelineLock", lock_factory)


def _resdet_process(stdout: bytes):
    reader = asyncio.StreamReader()
    reader.feed_data(stdout)
    reader.feed_eof()
    process = MagicMock(returncode=0)
    process.pid = 4321
    process.stdout = reader
    process.wait = AsyncMock(return_value=0)
    return process


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_resdet_lock")
@pytest.mark.parametrize(("make_input", "url", "option"), CASES, ids=CASE_IDS)
async def test_resdet_frame_extraction_bounds_io_with_the_option_for_its_protocol(
    make_input, url, option
):
    frame = b"YUV4MPEG2 W2 H2 F25:1 Ip A1:1 C420\nFRAME\n" + b"\0" * 6
    calls = []

    async def spawn(*args, **_kwargs):
        calls.append(args)
        return _resdet_process(frame if "ffmpeg" in args else b"1280 720\n")

    prober = StreamProber(MagicMock(), use_resdet_for_resolution=True, probe_timeout=20)
    with patch("stream_prober.validated_subprocess_input", make_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", AsyncMock(side_effect=spawn)
    ):
        assert await prober._run_resdet(url, user_agent="ECM-test") == (1280, 720)

    argument = RELAY_URL if make_input is _relay_input else url
    _assert_input_option(calls[0], argument, option, "20000000")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "rtp://239.0.0.1:5000",
        "rtp://239.0.0.1:5000?sources=connection-to-192.0.2.7",
        "rtp://192.168.50.20:5000",  # carries localaddr= too
        "udp://239.0.0.1:1234",
        "udp://239.0.0.1:1234?sources=connection-to-192.0.2.7",
    ],
)
async def test_rtp_or_udp_probe_diagnostic_redacts_the_url_ffmpeg_was_given(url):
    """FFmpeg prints the URL it was given, which now carries ``timeout=``.
    Left in the diagnostic, that text (or a provider query) would read as a
    network failure."""
    bounded = input_io_timeout(url, 12_000_000)[1]
    process = MagicMock(returncode=1)
    process.communicate = AsyncMock(
        return_value=(b"", f"{bounded}: Invalid data found when processing input\n".encode())
    )
    prober = StreamProber(MagicMock(), probe_timeout=12)
    with patch("stream_prober.validated_subprocess_input", _direct_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", AsyncMock(return_value=process)
    ):
        with pytest.raises(RuntimeError) as raised:
            await prober._run_ffprobe_once(url, user_agent="ECM-test")
    assert type(raised.value) is RuntimeError, repr(raised.value)


# ------------------------------------------------------------ real FFmpeg

FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(
    FFPROBE is None or FFMPEG is None,
    reason="ffprobe/ffmpeg not installed (present in the ECM image)",
)


class _RealProber:
    probe_timeout = 10
    _subprocess_http_timeout = staticmethod(StreamProber._subprocess_http_timeout)


class _SilentProviderProber(_RealProber):
    # Short, so FFmpeg's own I/O timeout (probe_timeout) and ECM's wall-clock
    # kill (probe_timeout + 5) are far apart relative to the timeout itself.
    probe_timeout = 2


@pytest.fixture(scope="module")
def flv(tmp_path_factory):
    """A short H.264/AAC FLV, the container RTMP carries."""
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed (present in the ECM image)")
    path = tmp_path_factory.mktemp("rtmp") / "fixture.flv"
    try:
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "aac",
             "-shortest", "-f", "flv", str(path)],
            check=True, timeout=120, capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        # An FFmpeg build without libx264, lavfi or the AAC encoder cannot
        # make the fixture; that is the host's build, not ECM's behaviour.
        pytest.skip(f"ffmpeg cannot build the FLV fixture (exit {exc.returncode})")
    return path


@pytest.fixture
def direct_inputs_allowed(monkeypatch):
    """Loopback fixtures stand in for the provider; address policy is tested elsewhere."""
    monkeypatch.setattr(stream_outbound, "validate_stream_subprocess_url", lambda _url: None)


def _free_tcp_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _until_listening(port: int, process) -> None:
    """Wait until something holds ``port`` without connecting to it.

    FFmpeg's RTMP server accepts one client, so a readiness connection would
    take the probe's place. A bind that fails means the server is listening.
    """
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        assert process.returncode is None, "fixture RTMP server exited"
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                return
        await asyncio.sleep(0.05)
    raise AssertionError("fixture RTMP server never listened")


@asynccontextmanager
async def _rtmp_server(flv_path: Path):
    """FFmpeg's own RTMP server (``-listen 1``) playing the fixture on loopback."""
    port = _free_tcp_port()
    server = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(flv_path), "-c", "copy", "-f", "flv", "-listen", "1",
        f"rtmp://127.0.0.1:{port}/live/fixture",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _until_listening(port, server)
        yield f"rtmp://127.0.0.1:{port}/live/fixture"
    finally:
        if server.returncode is None:
            server.kill()
        await server.wait()


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_probe_connects_to_an_rtmp_provider_and_measures_it(flv):
    async with _rtmp_server(flv) as url:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(_RealProber(), url, user_agent="ECM-test"),
            timeout=60,
        )

    assert outcome["format"]["format_name"] == "flv"
    assert {stream["codec_type"] for stream in outcome["streams"]} == {"video", "audio"}


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_black_screen_detection_reads_an_rtmp_provider(flv):
    prober = StreamProber(MagicMock(), black_screen_sample_duration=3)
    async with _rtmp_server(flv) as url:
        # testsrc2 is bright: False means FFmpeg read and measured the stream.
        assert await asyncio.wait_for(prober._detect_black_screen(url), timeout=60) is False


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_probe_of_a_silent_rtmp_provider_ends_on_its_own_io_timeout():
    """A provider that accepts the connection and never answers the RTMP
    handshake: ffprobe connects to it, then gives up after ``probe_timeout``
    seconds by itself, well before ECM's wall-clock kill."""
    accepted = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.setblocking(False)
    port = listener.getsockname()[1]

    async def accept_and_stay_silent():
        connection, _ = await asyncio.get_running_loop().sock_accept(listener)
        accepted.append(connection)

    acceptor = asyncio.create_task(accept_and_stay_silent())
    prober = _SilentProviderProber()
    started = time.monotonic()
    try:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(
                prober, f"rtmp://127.0.0.1:{port}/live/fixture", user_agent="ECM-test"
            ),
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - asserted below
        outcome = exc
    finally:
        elapsed = time.monotonic() - started
        acceptor.cancel()
        for connection in accepted:
            connection.close()
        listener.close()

    assert len(accepted) == 1, "ffprobe never connected to the provider"
    # ECM's own kill would surface as asyncio.TimeoutError, not this.
    assert type(outcome) is ProbeNetworkRouteError, repr(outcome)
    # ECM kills at probe_timeout + 5 seconds. FFmpeg's -rw_timeout ended the
    # probe first; the 4.5 s allowance absorbs a loaded runner and stays
    # below ECM's kill.
    assert prober.probe_timeout <= elapsed < prober.probe_timeout + 4.5, elapsed


# ------------------------------------------------------- real FFmpeg: RTP input


@pytest.fixture(scope="module")
def mpegts(tmp_path_factory):
    """A short H.264 MPEG-TS, the payload IPTV RTP carries (``rtp_mpegts``)."""
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed (present in the ECM image)")
    path = tmp_path_factory.mktemp("rtp") / "fixture.ts"
    try:
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25", "-t", "4",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
             "-f", "mpegts", str(path)],
            check=True, timeout=120, capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"ffmpeg cannot build the MPEG-TS fixture (exit {exc.returncode})")
    return path


# A provider URL's own ``timeout`` (0 = wait forever), plain and with a
# percent-encoded key, which FFmpeg decodes before matching.
PROVIDER_QUERIES = ["", "?timeout=0", "?time%6Fut=0"]
PROVIDER_QUERY_IDS = ["no-query", "provider-timeout-0", "provider-encoded-timeout-0"]


def _free_udp_port() -> int:
    # RTP uses the port and the next one (RTCP); find a free even pair.
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtp:
            rtp.bind(("127.0.0.1", 0))
            port = rtp.getsockname()[1]
            if port % 2 or port >= 65535:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtcp:
                try:
                    rtcp.bind(("127.0.0.1", port + 1))
                except OSError:
                    continue
            return port
    raise AssertionError("no free RTP/RTCP port pair")


@asynccontextmanager
async def _rtp_sender(ts_path: Path):
    """Loop the fixture as RTP-wrapped MPEG-TS to a loopback port.

    UDP needs no listener, so the sender starts first and the receiver joins
    the stream whenever it binds, as with a provider's live RTP feed.
    """
    port = _free_udp_port()
    sender = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(ts_path), "-c", "copy", "-f", "rtp_mpegts",
        f"rtp://127.0.0.1:{port}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield f"rtp://127.0.0.1:{port}"
    finally:
        if sender.returncode is None:
            sender.kill()
        await sender.wait()


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_probe_measures_a_live_rtp_provider(mpegts):
    async with _rtp_sender(mpegts) as url:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(_RealProber(), url, user_agent="ECM-test"),
            timeout=60,
        )

    assert outcome["format"]["format_name"] == "rtp"
    assert "video" in {stream["codec_type"] for stream in outcome["streams"]}


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_black_screen_detection_reads_a_live_rtp_provider(mpegts):
    """With ``-timeout`` as an input option ffmpeg refused the live RTP input
    ("Option not found") and detection was indeterminate (None)."""
    prober = StreamProber(MagicMock(), black_screen_sample_duration=3)
    async with _rtp_sender(mpegts) as url:
        # testsrc2 is bright: False means ffmpeg read and measured the stream.
        assert await asyncio.wait_for(prober._detect_black_screen(url), timeout=60) is False


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
@pytest.mark.parametrize("provider_query", PROVIDER_QUERIES, ids=PROVIDER_QUERY_IDS)
async def test_real_probe_of_a_silent_rtp_provider_ends_on_its_own_io_timeout(provider_query):
    """Nothing is sent to the RTP port. ffprobe gives up after
    ``probe_timeout`` seconds by itself, well before ECM's wall-clock kill
    (probe_timeout + 5), which used to end it, whatever ``timeout`` the
    provider's own URL carries."""
    prober = _SilentProviderProber()
    url = f"rtp://127.0.0.1:{_free_udp_port()}{provider_query}"
    started = time.monotonic()
    try:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(prober, url, user_agent="ECM-test"), timeout=60
        )
    except Exception as exc:  # noqa: BLE001 - asserted below
        outcome = exc
    elapsed = time.monotonic() - started

    # ECM's own kill would surface as asyncio.TimeoutError, not this.
    assert type(outcome) is ProbeNetworkRouteError, repr(outcome)
    assert prober.probe_timeout <= elapsed < prober.probe_timeout + 4.5, elapsed


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed", "isolated_resdet_lock")
@pytest.mark.skipif(not Path("/usr/bin/timeout").exists(), reason="needs /usr/bin/timeout")
@pytest.mark.parametrize("provider_query", PROVIDER_QUERIES, ids=PROVIDER_QUERY_IDS)
async def test_real_resdet_frame_extraction_of_a_silent_rtp_provider_ends_on_its_own_io_timeout(
    provider_query,
):
    """ffmpeg fails by itself after ``probe_timeout`` seconds ("frame
    extraction failed"); ECM's ``timeout --signal=KILL`` at probe_timeout + 5
    reports "timed out" instead."""
    prober = StreamProber(MagicMock(), use_resdet_for_resolution=True, probe_timeout=2)
    url = f"rtp://127.0.0.1:{_free_udp_port()}{provider_query}"
    started = time.monotonic()
    with pytest.raises(stream_prober_module.ResolutionDetectionError) as raised:
        await asyncio.wait_for(prober._run_resdet(url, user_agent="ECM-test"), timeout=60)
    elapsed = time.monotonic() - started

    assert str(raised.value) == "resdet frame extraction failed"
    assert prober.probe_timeout <= elapsed < prober.probe_timeout + 4.5, elapsed


# ------------------------------------------------------- real FFmpeg: UDP input


@asynccontextmanager
async def _udp_sender(ts_path: Path):
    """Loop the fixture as plain MPEG-TS over UDP to a loopback port."""
    port = _free_udp_port()
    sender = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(ts_path), "-c", "copy", "-f", "mpegts",
        f"udp://127.0.0.1:{port}?pkt_size=1316",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield f"udp://127.0.0.1:{port}"
    finally:
        if sender.returncode is None:
            sender.kill()
        await sender.wait()


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_probe_measures_a_live_udp_provider_through_its_bounded_url(mpegts):
    """ffprobe accepts the URL with ECM's ``timeout`` appended to a provider query."""
    async with _udp_sender(mpegts) as url:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(
                _RealProber(), f"{url}?timeout=0&overrun_nonfatal=1", user_agent="ECM-test"
            ),
            timeout=60,
        )

    assert outcome["format"]["format_name"] == "mpegts"
    assert "video" in {stream["codec_type"] for stream in outcome["streams"]}


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
@pytest.mark.parametrize("provider_query", PROVIDER_QUERIES, ids=PROVIDER_QUERY_IDS)
async def test_real_probe_of_a_silent_udp_provider_ends_on_its_own_io_timeout(provider_query):
    """Nothing is sent to the UDP port. ffprobe gives up after
    ``probe_timeout`` seconds by itself, before ECM's wall-clock kill
    (probe_timeout + 5), whatever ``timeout`` the provider's own URL carries:
    FFmpeg reads the URL query after the ``-timeout`` option."""
    prober = _SilentProviderProber()
    url = f"udp://127.0.0.1:{_free_udp_port()}{provider_query}"
    started = time.monotonic()
    try:
        outcome = await asyncio.wait_for(
            StreamProber._run_ffprobe_once(prober, url, user_agent="ECM-test"), timeout=60
        )
    except Exception as exc:  # noqa: BLE001 - asserted below
        outcome = exc
    elapsed = time.monotonic() - started

    # ffprobe's own exit ("I/O error" for UDP); ECM's kill would surface as
    # asyncio.TimeoutError instead.
    assert type(outcome) is RuntimeError, repr(outcome)
    assert prober.probe_timeout <= elapsed < prober.probe_timeout + 4.5, elapsed


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed", "isolated_resdet_lock")
@pytest.mark.skipif(not Path("/usr/bin/timeout").exists(), reason="needs /usr/bin/timeout")
@pytest.mark.parametrize("provider_query", PROVIDER_QUERIES, ids=PROVIDER_QUERY_IDS)
async def test_real_resdet_frame_extraction_of_a_silent_udp_provider_ends_on_its_own_io_timeout(
    provider_query,
):
    """ffmpeg fails by itself after ``probe_timeout`` seconds ("frame
    extraction failed"); ECM's ``timeout --signal=KILL`` at probe_timeout + 5
    reports "timed out" instead."""
    prober = StreamProber(MagicMock(), use_resdet_for_resolution=True, probe_timeout=2)
    url = f"udp://127.0.0.1:{_free_udp_port()}{provider_query}"
    started = time.monotonic()
    with pytest.raises(stream_prober_module.ResolutionDetectionError) as raised:
        await asyncio.wait_for(prober._run_resdet(url, user_agent="ECM-test"), timeout=60)
    elapsed = time.monotonic() - started

    assert str(raised.value) == "resdet frame extraction failed"
    assert prober.probe_timeout <= elapsed < prober.probe_timeout + 4.5, elapsed
