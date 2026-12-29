"""A direct UDP URL's ``fifo_size`` is bounded.

Bead ``enhancedchannelmanager-vkckc``. FFmpeg 8.1.3's UDP protocol reads
``fifo_size`` (udp.c ``options[]``: packets of 188 bytes, default
``7*4096`` = 28672, about 5.4 MB, range 0 to INT_MAX) from the URL query and,
for an input, allocates a ring buffer of that many packets when it opens
(``udp_open``: ``circular_buffer_size *= 188``, then ``av_fifo_alloc2``).
FFmpeg sets the value with ``av_opt_set``, which also accepts expressions and
suffixes (``10M``, ``0x989680``, ``1e6``).

ECM accepts a ``fifo_size`` whose value, URL-decoded as FFmpeg decodes it, is
plain decimal digits no larger than 1,000,000 packets (188 MB): the value
commonly given in provider URLs. Any other value is refused, as is a key
spelled in another case or percent-encoded. RTP is unaffected: its protocol has
no ``fifo_size`` option and opens its inner UDP URLs with ``fifo_size=0``
(rtpproto.c ``build_udp_url``).

The tests marked "real" run the image's FFmpeg (8.1.3) and skip without it.
"""

import asyncio
import shutil
import socket
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
import pytest

from routers import stream_preview as preview
from security import stream_outbound
from security.ssrf import SSRFError, SSRFMode
from security.stream_outbound import validate_stream_subprocess_url

HOST = "192.168.50.20"  # LAN literal: allowed in LAN_FRIENDLY mode, no DNS.
FIFO_MESSAGE = "Direct UDP stream URL sets fifo_size above ECM's limit or not as a plain number"


@pytest.fixture(autouse=True)
def lan_friendly():
    with patch.object(stream_outbound, "get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY):
        yield


def test_the_bound_is_one_million_packets():
    assert stream_outbound.MAX_UDP_FIFO_SIZE_PACKETS == 1_000_000


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?fifo_size=0",
        "?fifo_size=28672",
        "?fifo_size=1000000",
        "?fifo_size=1000000&overrun_nonfatal=1",
        "?fifo_size=0001000000",
        "?fifo%5Fsize=50000",
        "?fifo_size=%31%30%30",  # "100", decoded as FFmpeg decodes it
        "?pkt_size=1316",
    ],
)
def test_a_fifo_size_within_the_bound_is_allowed(query):
    validate_stream_subprocess_url(f"udp://{HOST}:1234{query}")


@pytest.mark.parametrize(
    "query",
    [
        "?fifo_size=1000001",
        "?fifo_size=11000000",
        "?fifo_size=2147483647",
        "?fifo_size=99999999999999999999",
        "?fifo_size=" + "9" * 5000,  # past Python's int-string limit
        # av_opt_set evaluates these: 10,000,000, 10,000,000 and 1,000,000.
        "?fifo_size=10M",
        "?fifo_size=0x989680",
        "?fifo_size=1e6",
        "?fifo_size=-1",
        "?fifo_size=+1000",  # '+' decodes to a space
        "?fifo_size=1%2C000",
        "?fifo_size=1000%00",
        "?fifo_size=",
        "?fifo_size",
        # The key as FFmpeg decodes it, and in any case.
        "?fifo%5Fsize=2000000",
        "?fif%6F_size=2000000",
        "?FIFO_SIZE=2000000",
        # Every occurrence is checked, not only the one FFmpeg keeps.
        "?fifo_size=5000000&fifo_size=10",
        "?fifo_size=10&fifo_size=5000000",
    ],
)
def test_any_other_fifo_size_is_refused(query):
    with pytest.raises(SSRFError) as raised:
        validate_stream_subprocess_url(f"udp://{HOST}:1234{query}")
    assert str(raised.value) == FIFO_MESSAGE


def test_the_refusal_comes_after_the_address_check():
    with pytest.raises(SSRFError) as raised:
        validate_stream_subprocess_url("udp://169.254.169.254:1234?fifo_size=5000000")
    assert str(raised.value) != FIFO_MESSAGE


@pytest.mark.parametrize("query", ["?fifo_size=11000000", "?fifo_size=10M"])
def test_rtp_ignores_fifo_size_so_it_is_not_checked(query):
    validate_stream_subprocess_url(f"rtp://{HOST}:5000{query}")


@pytest.mark.asyncio
@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("method", ["_run_ffprobe", "_run_resdet", "_detect_black_screen"])
async def test_the_prober_refuses_before_spawning_ffmpeg(method, tmp_path):
    from stream_prober import StreamProber

    prober = StreamProber(MagicMock(), _resdet_lock_path=tmp_path / "resdet.pipeline.lock")
    spawn = AsyncMock()
    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(SSRFError) as raised:
            await getattr(prober, method)(f"udp://{HOST}:1234?fifo_size=5000000")
    assert str(raised.value) == FIFO_MESSAGE
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_refuses_before_spawn():
    with patch.object(preview.subprocess, "Popen") as spawn:
        with pytest.raises(HTTPException) as raised:
            await preview._preview_response(
                f"udp://{HOST}:1234?fifo_size=5000000", "transcode", {}
            )
    assert raised.value.status_code == 403
    assert raised.value.detail == "Stream destination is not permitted"
    spawn.assert_not_called()


# ----------------------------------------------------------- real FFmpeg 8.1.3

FFPROBE = shutil.which("ffprobe")
real = pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _peak_vm_size_kib(url: str) -> int:
    """Peak VmSize of ffprobe reading a silent ``url`` for about a second."""
    process = await asyncio.create_subprocess_exec(
        FFPROBE, "-v", "quiet", "-protocol_whitelist", "udp,rtp", url,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    peak = 0
    try:
        for _ in range(20):
            try:
                with open(f"/proc/{process.pid}/status", encoding="ascii") as status:
                    for line in status:
                        if line.startswith("VmSize:"):
                            peak = max(peak, int(line.split()[1]))
            except OSError:
                break
            await asyncio.sleep(0.05)
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    return peak


@real
@pytest.mark.asyncio
async def test_real_ffmpeg_reserves_the_ring_buffer_and_reads_suffixes():
    """The premise, measured: FFmpeg 8.1.3 maps fifo_size * 188 bytes for a
    UDP input, reads ``10M`` as 10,000,000 packets, and RTP ignores the key."""

    async def size(scheme: str, query: str) -> int:
        return await _peak_vm_size_kib(f"{scheme}://127.0.0.1:{_free_udp_port()}?timeout=3000000{query}")

    baseline = await size("udp", "&fifo_size=0")
    for query in ("&fifo_size=10000000", "&fifo_size=10M"):
        # 10,000,000 * 188 bytes is about 1.75 GiB.
        assert await size("udp", query) - baseline > 1_700_000, query
    assert await size("udp", "&fifo_size=1000000") - baseline < 200_000

    rtp_baseline = await size("rtp", "")
    assert abs(await size("rtp", "&fifo_size=10000000") - rtp_baseline) < 50_000
