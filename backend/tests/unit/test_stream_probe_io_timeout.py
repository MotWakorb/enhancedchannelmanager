"""Direct RTMP probes connect to the provider (bead enhancedchannelmanager-g0zj1).

FFmpeg's ``-timeout`` input option means something different per protocol
(FFmpeg 8.1.3, ``ffprobe -h protocol=<name>``):

* ``http`` (the relay) and ``udp``: socket I/O / read timeout in microseconds.
* ``rtp``: the RTP demuxer opens its URL itself, so the option never reaches
  the protocol; ECM's wall-clock bound around the subprocess ends a silent RTP
  input. The argv is unchanged for it.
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
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import stream_prober as stream_prober_module
from security import stream_outbound
from security.stream_outbound import ValidatedSubprocessInput, input_io_timeout_options
from stream_prober import ProbeNetworkRouteError, StreamProber

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

RELAY_URL = "http://127.0.0.1:1234/resource/0"


# ------------------------------------------------------------ option per scheme


@pytest.mark.parametrize(
    "argument",
    [RELAY_URL, "udp://239.0.0.1:1234", "UDP://239.0.0.1:1234", "rtp://239.0.0.1:5000"],
)
def test_inputs_whose_timeout_is_an_io_timeout_keep_it(argument):
    assert input_io_timeout_options(argument, 15_000_000) == ["-timeout", "15000000"]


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
    assert command[command.index(option) + 1] == value
    # An input option: it must come before the input it governs.
    assert command.index(option) < command.index(argument)
    other = "-timeout" if option == "-rw_timeout" else "-rw_timeout"
    assert other not in command


CASES = [
    (_direct_input, "rtmp://provider.example/live/stream", "-rw_timeout"),
    (_direct_input, "udp://239.0.0.1:1234", "-timeout"),
    (_direct_input, "rtp://239.0.0.1:5000", "-timeout"),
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
