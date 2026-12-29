"""RTP probes bind their control socket to the stream's address.

Bead ``enhancedchannelmanager-almrn``. FFmpeg 8.1.3's RTP protocol
(``rtp_open``, libavformat/rtpproto.c) opens two UDP sockets for a direct
``rtp://host:port`` input: the RTP socket on ``port``, read-only, and the RTCP
socket on ``port + 1``, opened for reading and writing. ``udp_open``
(libavformat/udp.c) binds a read-only unicast socket to the URL's host, but a
socket opened for writing as well is bound to the ``localaddr`` option, or to
any address when that is unset. For a multicast group both sockets bind the
group address first. The RTP demuxer (``rtp_read_header`` and
``sdp_read_header``, libavformat/rtsp.c) opens the URL twice and carries
``localaddr`` from the URL's query into the second open.

So for a unicast host ECM appends ``localaddr=<host>`` to a direct RTP URL,
after validation and before ECM's ``timeout``: both sockets then bind the
address FFmpeg already binds the RTP socket to. A multicast group gets no
``localaddr``: FFmpeg also uses it as the interface to join the group on, and a
group address there fails the join (measured: ``IP_ADD_MEMBERSHIP: No such
device``). A stream URL's own query may not set ``localaddr`` (bead
``enhancedchannelmanager-dragr``), so ECM's value is the only one.

The tests marked "real" run the image's FFmpeg (8.1.3) and skip without it.
"""

import asyncio
from contextlib import asynccontextmanager
import ipaddress
import random
import shutil
import socket
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from security.ssrf import SSRFError
from security.stream_outbound import input_io_timeout
from stream_prober import StreamProber
from routers import stream_preview as preview
from tests.routers.test_preview_io_timeout import _preview_command
from tests.unit.test_stream_probe_io_timeout import (  # noqa: F401 - fixtures
    _RealProber,
    _direct_input,
    _resdet_process,
    direct_inputs_allowed,
    isolated_resdet_lock,
    mpegts,
)

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

HOST_MESSAGE = "RTP stream URL host cannot be used as its local address"


# ------------------------------------------------------------- the rewrite


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("rtp://192.168.50.20:5000", "rtp://192.168.50.20:5000?localaddr=192.168.50.20&timeout=3000000"),
        ("rtp://127.0.0.1:5000", "rtp://127.0.0.1:5000?localaddr=127.0.0.1&timeout=3000000"),
        ("RTP://10.0.0.5:5000?", "RTP://10.0.0.5:5000?localaddr=10.0.0.5&timeout=3000000"),
        ("rtp://[2001:db8::1]:5000", "rtp://[2001:db8::1]:5000?localaddr=2001:db8::1&timeout=3000000"),
        ("rtp://[::1]:5000", "rtp://[::1]:5000?localaddr=::1&timeout=3000000"),
        ("rtp://user@10.0.0.5:5000", "rtp://user@10.0.0.5:5000?localaddr=10.0.0.5&timeout=3000000"),
        # FFmpeg binds the RTP socket to the host name as written, so the
        # control socket gets the same name.
        (
            "rtp://provider.example:5000/feed",
            "rtp://provider.example:5000/feed?localaddr=provider.example&timeout=3000000",
        ),
        ("rtp://Provider.Example:5000", "rtp://Provider.Example:5000?localaddr=provider.example&timeout=3000000"),
        # The provider's query is kept byte for byte, in front of ECM's values.
        (
            "rtp://10.0.0.5:5000?sources=10.0.0.9&ttl=4",
            "rtp://10.0.0.5:5000?sources=10.0.0.9&ttl=4&localaddr=10.0.0.5&timeout=3000000",
        ),
        ("rtp://10.0.0.5:5000?a=1&", "rtp://10.0.0.5:5000?a=1&&localaddr=10.0.0.5&timeout=3000000"),
    ],
)
def test_a_unicast_rtp_input_binds_both_sockets_to_its_host(url, expected):
    options, argument = input_io_timeout(url, 3_000_000)
    assert (options, argument) == ([], expected)


@pytest.mark.parametrize(
    "url",
    [
        "rtp://239.0.0.1:5000",
        "rtp://224.0.0.1:5000",
        "rtp://@239.255.1.1:5000",
        "rtp://[ff0e::1]:5000",
        "rtp://239.0.0.1:5000?sources=192.0.2.7",
    ],
)
def test_a_multicast_rtp_input_gets_no_local_address(url):
    """FFmpeg binds both sockets to the group and joins it on the
    ``localaddr`` interface, so the group address there would fail the join."""
    head, _sep, query = url.partition("?")
    expected = f"{head}?" + (f"{query}&" if query else "") + "timeout=3000000"
    assert input_io_timeout(url, 3_000_000) == ([], expected)


@pytest.mark.parametrize(
    "url",
    [
        "rtp://[fe80::1%25eth0]:5000",  # a zone index carries '%'
        "rtp://prövider.example:5000",
        "rtp://a+b.example:5000",
    ],
)
def test_an_rtp_host_that_is_not_a_plain_address_or_name_is_refused(url):
    """The host is copied into the query: only characters that need no
    escaping there, and that FFmpeg reads back unchanged, are used."""
    with pytest.raises(SSRFError) as raised:
        input_io_timeout(url, 3_000_000)
    assert str(raised.value) == HOST_MESSAGE


@pytest.mark.parametrize("url", ["udp://127.0.0.1:1234", "udp://192.168.50.20:1234?pkt_size=1316"])
def test_a_udp_input_gets_no_local_address(url):
    """A read-only UDP socket already binds the URL's host."""
    _options, argument = input_io_timeout(url, 3_000_000)
    assert "localaddr" not in argument


def test_the_local_address_passes_the_rewrite_recheck():
    """The scheme, host, port and path stay byte-identical to the URL that
    passed validation, and ECM's timeout stays the last parameter."""
    url = "rtp://10.0.0.5:5000/feed?ttl=4"
    _options, argument = input_io_timeout(url, 3_000_000)
    assert argument.startswith(url + "&")
    assert argument.endswith("&timeout=3000000")


# ------------------------------------------------------- every spawn uses it

UNICAST = "rtp://192.168.50.20:5000?ttl=4"


def _bounded(microseconds: int) -> str:
    return f"{UNICAST}&localaddr=192.168.50.20&timeout={microseconds}"


@pytest.mark.asyncio
async def test_the_metadata_probe_passes_the_local_address():
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b'{"streams": []}', b""))
    spawn = AsyncMock(return_value=process)
    with patch("stream_prober.validated_subprocess_input", _direct_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        await StreamProber(MagicMock(), probe_timeout=12)._run_ffprobe_once(UNICAST, user_agent="ECM-test")
    assert _bounded(12_000_000) in spawn.await_args.args
    assert UNICAST not in spawn.await_args.args


@pytest.mark.asyncio
async def test_black_screen_detection_passes_the_local_address():
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b"", b"lavfi.signalstats.YAVG=50.0"))
    spawn = AsyncMock(return_value=process)
    with patch("stream_prober.validated_subprocess_input", _direct_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        await StreamProber(MagicMock())._detect_black_screen(UNICAST)
    assert _bounded(15_000_000) in spawn.await_args.args


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_resdet_lock")
async def test_resdet_frame_extraction_passes_the_local_address():
    frame = b"YUV4MPEG2 W2 H2 F25:1 Ip A1:1 C420\nFRAME\n" + b"\0" * 6
    calls = []

    async def spawn(*args, **_kwargs):
        calls.append(args)
        return _resdet_process(frame if "ffmpeg" in args else b"1280 720\n")

    prober = StreamProber(MagicMock(), use_resdet_for_resolution=True, probe_timeout=20)
    with patch("stream_prober.validated_subprocess_input", _direct_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", AsyncMock(side_effect=spawn)
    ):
        assert await prober._run_resdet(UNICAST, user_agent="ECM-test") == (1280, 720)
    assert _bounded(20_000_000) in calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["transcode", "video_only"])
async def test_preview_passes_the_local_address(mode):
    command = await _preview_command(_direct_input, UNICAST, mode)
    assert command[command.index("-i") + 1] == _bounded(preview.PREVIEW_IO_TIMEOUT_MICROSECONDS)


@pytest.mark.asyncio
async def test_preview_refuses_an_rtp_host_that_is_not_plain_before_spawn():
    from fastapi import HTTPException

    with patch.object(preview, "validated_subprocess_input", _direct_input), patch.object(
        preview.subprocess, "Popen"
    ) as spawn:
        with pytest.raises(HTTPException) as raised:
            await preview._preview_response("rtp://a+b.example:5000", "transcode", {})
    assert raised.value.status_code == 403
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_the_metadata_probe_refuses_an_rtp_host_that_is_not_plain_before_spawn():
    spawn = AsyncMock()
    with patch("stream_prober.validated_subprocess_input", _direct_input), patch(
        "stream_prober.asyncio.create_subprocess_exec", spawn
    ):
        with pytest.raises(SSRFError):
            await StreamProber(MagicMock())._run_ffprobe_once(
                "rtp://a+b.example:5000", user_agent="ECM-test"
            )
    spawn.assert_not_awaited()


# ----------------------------------------------------------- real FFmpeg 8.1.3

FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")
real = pytest.mark.skipif(
    FFPROBE is None or FFMPEG is None,
    reason="ffprobe/ffmpeg not installed (present in the ECM image)",
)


def _proc_address(hex_address: str) -> str:
    """/proc/net/udp{,6} local address (host byte order words) as text."""
    raw = bytes.fromhex(hex_address)
    if len(raw) == 4:
        return str(ipaddress.IPv4Address(raw[::-1]))
    words = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
    return str(ipaddress.IPv6Address(words))


def _binds(ports: tuple[int, ...]) -> set[tuple[str, int]]:
    """(local address, port) of every UDP socket bound to one of ``ports``."""
    found = set()
    for table in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            with open(table, encoding="ascii") as rows:
                lines = rows.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            address, port = line.split()[1].split(":")
            if int(port, 16) in ports:
                found.add((_proc_address(address), int(port, 16)))
    return found


@asynccontextmanager
async def _sampling_binds(ports: tuple[int, ...]):
    """Union of the binds on ``ports`` seen every 5 ms while the body runs."""
    seen: set[tuple[str, int]] = set()
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            seen.update(_binds(ports))
            stop.wait(0.005)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        yield seen
    finally:
        stop.set()
        sampler.join()


def _free_pair(family: int, address: str) -> int:
    """An even port whose next port is also free on ``address``.

    Probes on the very address the caller's FFmpeg will bind (a loopback
    address or a multicast group), never on a wildcard: that is refused.
    """
    if ipaddress.ip_address(address).is_unspecified:
        raise ValueError("probe a concrete address, not a wildcard")
    for _ in range(50):
        with socket.socket(family, socket.SOCK_DGRAM) as rtp:
            rtp.bind((address, 0))
            port = rtp.getsockname()[1]
            if port % 2 or port >= 65535:
                continue
            with socket.socket(family, socket.SOCK_DGRAM) as rtcp:
                try:
                    rtcp.bind((address, port + 1))
                except OSError:
                    continue
            return port
    raise AssertionError("no free RTP/RTCP port pair")


@asynccontextmanager
async def _rtp_sender(ts_path, destination: str):
    sender = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(ts_path), "-c", "copy", "-f", "rtp_mpegts", destination,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield
    finally:
        if sender.returncode is None:
            sender.kill()
        await sender.wait()


def _has_ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


async def _probe_live(mpegts_path, url: str, sender_destination: str, ports):
    async with _rtp_sender(mpegts_path, sender_destination):
        async with _sampling_binds(ports) as seen:
            outcome = await asyncio.wait_for(
                StreamProber._run_ffprobe_once(_RealProber(), url, user_agent="ECM-test"),
                timeout=60,
            )
    return outcome, seen


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
@pytest.mark.parametrize("family", ["ipv4", "ipv6"])
async def test_real_unicast_probe_binds_its_control_socket_to_the_stream_address(mpegts, family):
    """The whole probe (both of the demuxer's opens) binds the RTP and RTCP
    ports on the stream's address only, and still measures the stream."""
    if family == "ipv6" and not _has_ipv6_loopback():
        pytest.skip("no IPv6 loopback")
    af, host, url_host = (
        (socket.AF_INET, "127.0.0.1", "127.0.0.1")
        if family == "ipv4"
        else (socket.AF_INET6, "::1", "[::1]")
    )
    port = _free_pair(af, host)
    outcome, seen = await _probe_live(
        mpegts, f"rtp://{url_host}:{port}", f"rtp://{url_host}:{port}", (port, port + 1)
    )

    assert outcome["format"]["format_name"] == "rtp"
    assert "video" in {stream["codec_type"] for stream in outcome["streams"]}
    assert seen == {(host, port), (host, port + 1)}, seen


def _multicast_loopback_group() -> str | None:
    """A group whose packets reach this host over loopback, or None."""
    group = f"239.255.{random.randint(1, 254)}.{random.randint(1, 254)}"
    request = socket.inet_aton(group) + socket.inet_aton("0.0.0.0")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, request)
    except OSError:
        return None
    return group


@real
@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_inputs_allowed")
async def test_real_multicast_probe_still_joins_and_binds_the_group(mpegts):
    """Needs a multicast route (for example ``ip route add 224.0.0.0/4 dev
    lo`` in an isolated network namespace); skips without one."""
    group = _multicast_loopback_group()
    if group is None:
        pytest.skip("no multicast route on this host")
    # FFmpeg binds both sockets to the group (asserted below), so probe the
    # pair on the group itself: free there means free for FFmpeg's binds.
    port = _free_pair(socket.AF_INET, group)
    outcome, seen = await _probe_live(
        mpegts, f"rtp://{group}:{port}", f"rtp://{group}:{port}?ttl=1", (port, port + 1)
    )

    assert outcome["format"]["format_name"] == "rtp"
    assert seen == {(group, port), (group, port + 1)}, seen


@real
@pytest.mark.usefixtures("direct_inputs_allowed")
def test_the_premise_ffmpeg_binds_the_control_socket_to_localaddr():
    """Without ``localaddr`` FFmpeg 8.1.3 binds the RTCP port on any address;
    with it, on that address. If an FFmpeg upgrade changes this, the rewrite
    above needs revisiting."""

    async def binds_while_silent(url: str, ports):
        async with _sampling_binds(ports) as seen:
            process = await asyncio.create_subprocess_exec(
                FFPROBE, "-v", "quiet", "-protocol_whitelist", "udp,rtp", url,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(process.wait(), timeout=30)
        return seen

    port = _free_pair(socket.AF_INET, "127.0.0.1")
    plain = asyncio.run(binds_while_silent(f"rtp://127.0.0.1:{port}?timeout=1000000", (port, port + 1)))
    assert plain == {("127.0.0.1", port), ("0.0.0.0", port + 1)}, plain
    _options, bounded = input_io_timeout(f"rtp://127.0.0.1:{port}", 1_000_000)
    assert asyncio.run(binds_while_silent(bounded, (port, port + 1))) == {
        ("127.0.0.1", port), ("127.0.0.1", port + 1)
    }
