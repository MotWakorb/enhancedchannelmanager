"""Stream preview bounds FFmpeg's network I/O (bead enhancedchannelmanager-ia19q).

The preview's FFmpeg input gets the same per-protocol I/O timeout as the
stream probes (``security.stream_outbound.input_io_timeout``, beads g0zj1 and
3b5t2): ``-timeout`` for the HTTP relay and UDP, ``-rw_timeout`` for RTMP
(never ``-timeout``, which makes RTMP listen), and ``timeout=`` as the last
URL query parameter for RTP and, besides its option, for UDP (bead ooi0n).
The value matches the relay's own upstream read timeout
(``PREVIEW_TIMEOUT.read``). The decoder's idle bound is tested in
``test_preview_startup.py``.

The tests marked "real" run the image's ffmpeg against loopback fixtures and
skip on hosts without it.
"""

import asyncio
from contextlib import asynccontextmanager
import signal
import socket
import time
from unittest.mock import patch

from fastapi import HTTPException
import pytest

from routers import stream_preview as preview
from security.ssrf import SSRFMode
from security.stream_outbound import ValidatedSubprocessInput
from tests.unit.test_stream_probe_io_timeout import (  # noqa: F401 - fixtures
    FFMPEG,
    PROVIDER_QUERIES,
    PROVIDER_QUERY_IDS,
    _free_udp_port,
    _rtmp_server,
    _rtp_sender,
    direct_inputs_allowed,
    flv,
    mpegts,
    real,
)

RELAY_URL = "http://127.0.0.1:1234/resource/0"
MODES = ["transcode", "video_only"]


def test_preview_io_timeout_matches_the_relay_read_timeout():
    assert preview.PREVIEW_IO_TIMEOUT_MICROSECONDS == 30_000_000
    assert preview.PREVIEW_IO_TIMEOUT_MICROSECONDS == int(preview.PREVIEW_TIMEOUT.read * 1_000_000)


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


async def _preview_command(make_input, url, mode):
    with patch.object(preview, "validated_subprocess_input", make_input), patch.object(
        preview.subprocess, "Popen", side_effect=FileNotFoundError
    ) as spawn:
        with pytest.raises(HTTPException):
            await preview._preview_response(url, mode, {})
    return spawn.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("make_input", "url", "option"),
    [
        (_direct_input, "rtmp://provider.example/live/stream", "-rw_timeout"),
        (_relay_input, "https://provider.example/live.ts", "-timeout"),
    ],
    ids=["rtmp", "relay"],
)
async def test_preview_bounds_input_io_with_the_option_for_its_protocol(make_input, url, option, mode):
    command = await _preview_command(make_input, url, mode)

    argument = RELAY_URL if make_input is _relay_input else url
    assert command[command.index(option) + 1] == "30000000"
    # An input option: it must come before the input it governs.
    assert command.index(option) < command.index("-i") < command.index(argument)
    assert command[command.index("-i") + 1] == argument
    other = "-timeout" if option == "-rw_timeout" else "-rw_timeout"
    assert other not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("url", "bounded"),
    [
        ("rtp://239.0.0.1:5000", "rtp://239.0.0.1:5000?timeout=30000000"),
        ("rtp://239.0.0.1:5000?ttl=4", "rtp://239.0.0.1:5000?ttl=4&timeout=30000000"),
        ("rtp://239.0.0.1:5000?timeout=0", "rtp://239.0.0.1:5000?timeout=0&timeout=30000000"),
    ],
)
async def test_preview_bounds_rtp_input_io_through_its_url(url, bounded, mode):
    command = await _preview_command(_direct_input, url, mode)

    assert command[command.index("-i") + 1] == bounded
    assert "-timeout" not in command and "-rw_timeout" not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("url", "bounded"),
    [
        ("udp://239.0.0.1:1234", "udp://239.0.0.1:1234?timeout=30000000"),
        ("udp://@239.0.0.1:1234?pkt_size=1316", "udp://@239.0.0.1:1234?pkt_size=1316&timeout=30000000"),
        ("udp://239.0.0.1:1234?timeout=0", "udp://239.0.0.1:1234?timeout=0&timeout=30000000"),
        ("udp://239.0.0.1:1234?time%6Fut=0", "udp://239.0.0.1:1234?time%6Fut=0&timeout=30000000"),
    ],
)
async def test_preview_bounds_udp_input_io_with_its_option_and_through_its_url(url, bounded, mode):
    command = await _preview_command(_direct_input, url, mode)

    assert command[command.index("-timeout") + 1] == "30000000"
    assert command.index("-timeout") < command.index("-i")
    assert command[command.index("-i") + 1] == bounded
    assert url not in command
    assert "-rw_timeout" not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["rtp://239.0.0.1:5000#x", "udp://239.0.0.1:1234#x"])
async def test_preview_refuses_an_rtp_or_udp_url_with_a_fragment_before_spawn(url):
    with patch.object(preview, "validated_subprocess_input", _direct_input), patch.object(
        preview.subprocess, "Popen"
    ) as spawn:
        with pytest.raises(HTTPException) as raised:
            await preview._preview_response(url, "transcode", {})
    assert raised.value.status_code == 403
    spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "udp://192.168.50.20:1234?local%61ddr=0.0.0.0",
        "rtp://192.168.50.20:5000?localrtpport=6000",
        "udp://192.168.50.20\t:1234",
    ],
)
async def test_preview_refuses_a_url_setting_local_socket_options_before_spawn(url):
    """Bead enhancedchannelmanager-dragr: the real validator refuses it, and
    preview answers with its usual constant 403."""
    with patch(
        "security.stream_outbound.get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY
    ), patch.object(preview.subprocess, "Popen") as spawn:
        with pytest.raises(HTTPException) as raised:
            await preview._preview_response(url, "transcode", {})
    assert raised.value.status_code == 403
    assert raised.value.detail == "Stream destination is not permitted"
    spawn.assert_not_called()


# ------------------------------------------------------------ real FFmpeg


@pytest.fixture
def short_preview_io_timeout(monkeypatch):
    """A 2 s FFmpeg I/O timeout, far below the decoder's idle bound."""
    monkeypatch.setattr(preview, "PREVIEW_IO_TIMEOUT_MICROSECONDS", 2_000_000)
    assert preview.PREVIEW_IDLE_TIMEOUT_SECONDS >= 30
    return 2.0


async def _first_body(url, mode="video_only"):
    """Preview ``url`` until the first MPEG-TS body chunk, then disconnect."""
    first = asyncio.Event()
    body = bytearray()

    async def send(message):
        if message.get("body"):
            body.extend(message["body"])
            first.set()

    async def receive():
        await first.wait()
        return {"type": "http.disconnect"}

    response = await preview._preview_response(url, mode, {})
    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.0"}}, receive, send), timeout=60
    )
    return bytes(body)


async def _silent_preview_outcome(url):
    """Run a preview of a source that sends nothing; return (outcome, seconds)."""
    messages = []

    async def send(message):
        messages.append(message)

    started = time.monotonic()
    try:
        response = await preview._preview_response(url, "video_only", {})
        await asyncio.wait_for(
            response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send), timeout=25
        )
        outcome = None
    except BaseException as exc:  # noqa: BLE001 - asserted by the caller
        outcome = exc
    return outcome, time.monotonic() - started, messages


def _assert_ended_on_ffmpeg_io_timeout(outcome, elapsed, timeout, caplog):
    # FFmpeg exits non-zero by itself; neither the idle bound ("stalled") nor
    # the test's own 25 s limit (TimeoutError) ended it.
    assert type(outcome) is RuntimeError, repr(outcome)
    assert str(outcome) == "Preview decoder failed"
    assert "[PREVIEW] Decoder exited abnormally" in caplog.text
    assert timeout <= elapsed < timeout + 4.5, elapsed


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
@pytest.mark.parametrize("provider_query", PROVIDER_QUERIES, ids=PROVIDER_QUERY_IDS)
async def test_real_preview_of_a_silent_udp_source_ends_on_its_io_timeout(
    short_preview_io_timeout, caplog, provider_query
):
    """Whatever ``timeout`` the provider's URL carries, FFmpeg's own I/O
    timeout ends the preview, not the decoder's idle bound."""
    outcome, elapsed, _ = await _silent_preview_outcome(
        f"udp://127.0.0.1:{_free_udp_port()}{provider_query}"
    )
    _assert_ended_on_ffmpeg_io_timeout(outcome, elapsed, short_preview_io_timeout, caplog)


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_preview_of_a_silent_rtp_source_ends_on_its_io_timeout(short_preview_io_timeout, caplog):
    outcome, elapsed, _ = await _silent_preview_outcome(f"rtp://127.0.0.1:{_free_udp_port()}")
    _assert_ended_on_ffmpeg_io_timeout(outcome, elapsed, short_preview_io_timeout, caplog)


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_preview_of_a_silent_rtmp_provider_ends_on_its_io_timeout(short_preview_io_timeout, caplog):
    """The provider accepts the connection and never answers the handshake."""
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
    try:
        outcome, elapsed, _ = await _silent_preview_outcome(f"rtmp://127.0.0.1:{port}/live/fixture")
    finally:
        acceptor.cancel()
        for connection in accepted:
            connection.close()
        listener.close()

    assert len(accepted) == 1, "ffmpeg never connected to the provider"
    _assert_ended_on_ffmpeg_io_timeout(outcome, elapsed, short_preview_io_timeout, caplog)


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_preview_plays_a_live_rtp_source(mpegts):
    """ffmpeg accepts the bounded RTP input and remuxes it to MPEG-TS."""
    async with _rtp_sender(mpegts) as url:
        body = await _first_body(url)
    assert body[:1] == b"\x47" and len(body) >= 188


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_preview_plays_a_live_rtmp_source(flv):
    """With ``-timeout`` ffmpeg would listen on the provider's address instead."""
    async with _rtmp_server(flv) as url:
        body = await _first_body(url)
    assert body[:1] == b"\x47" and len(body) >= 188


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_preview_plays_a_live_udp_source(mpegts):
    port = _free_udp_port()
    sender = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(mpegts), "-c", "copy", "-f", "mpegts", f"udp://127.0.0.1:{port}?pkt_size=1316",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        body = await _first_body(f"udp://127.0.0.1:{port}")
    finally:
        if sender.returncode is None:
            sender.send_signal(signal.SIGKILL)
        await sender.wait()
    assert body[:1] == b"\x47" and len(body) >= 188
