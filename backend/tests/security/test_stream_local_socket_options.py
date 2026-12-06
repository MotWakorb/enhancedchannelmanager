"""Direct UDP/RTP URLs may not set FFmpeg's local socket options.

Bead ``enhancedchannelmanager-dragr``. A direct ``udp://`` or ``rtp://`` input
makes FFmpeg bind a local socket, by default to the URL's host and port. FFmpeg
8.1.3's ``udp`` and ``rtp`` protocols also read options from the URL query
(``ff_parse_opts_from_query_string``, libavformat/utils.c), and some of them
move that bind: ``localaddr``, ``localport``/``local_port`` and, for RTP,
``local_rtpport``/``localrtpport``/``local_rtcpport``/``localrtcpport``;
``reuse``/``reuse_socket`` set ``SO_REUSEADDR``. FFmpeg URL-decodes each key
(``find_opt`` -> ``ff_urldecode_len`` with ``+`` decoding) before matching it,
and the name is a C string, so it ends at a decoded NUL.

``validate_stream_subprocess_url`` refuses such a URL after the address check.
It also refuses control characters (and a leading space) anywhere in a direct
stream URL, before ``urlsplit`` reads it: ``urlsplit`` drops tab, CR and LF
and strips leading C0 characters and spaces, so Python and FFmpeg would read
different URLs. A ``sources``/``block`` value must be a plain address list:
the RTP protocol copies the decoded value into the inner UDP URL it opens.

The tests marked "real" run the image's FFmpeg (8.1.3) and skip without it.
"""

import asyncio
from contextlib import contextmanager
import shutil
import socket
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from security import stream_outbound
from security.ssrf import SSRFError, SSRFMode
from security.stream_outbound import (
    _ffmpeg_query_option_names,
    _ffmpeg_urldecode,
    input_io_timeout,
    validate_stream_subprocess_url,
    validated_subprocess_input,
)

HOST = "192.168.50.20"  # LAN literal: allowed in LAN_FRIENDLY mode, no DNS.

LOCAL_SOCKET_MESSAGE = "Direct UDP or RTP stream URL sets a local socket option"
SOURCE_FILTER_MESSAGE = "Direct UDP or RTP stream URL has an invalid source filter"
CONTROL_MESSAGE = "Stream URL contains a control character or leading whitespace"

# Every query key FFmpeg 8.1.3 maps to a local bind address/port or to
# SO_REUSEADDR, under either protocol (udp.c options[] and rtpproto.c options[]).
REFUSED_KEYS = [
    "localaddr",
    "localport",
    "local_port",
    "reuse",
    "reuse_socket",
    "local_rtpport",
    "localrtpport",
    "local_rtcpport",
    "localrtcpport",
]


@pytest.fixture(autouse=True)
def lan_friendly():
    with patch.object(stream_outbound, "get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY):
        yield


def _encode_first(key: str) -> str:
    return f"%{ord(key[0]):02X}{key[1:]}"


def _encode_all_lower_hex(key: str) -> str:
    return "".join(f"%{ord(c):02x}" for c in key)


def _encode_last(key: str) -> str:
    return f"{key[:-1]}%{ord(key[-1]):02X}"


def _refused(url: str, message: str = LOCAL_SOCKET_MESSAGE) -> None:
    with pytest.raises(SSRFError) as raised:
        validate_stream_subprocess_url(url)
    assert str(raised.value) == message


# ------------------------------------------------------------ refused keys


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
@pytest.mark.parametrize("key", REFUSED_KEYS)
@pytest.mark.parametrize(
    "spell",
    [
        pytest.param(lambda k: k, id="plain"),
        pytest.param(_encode_first, id="first-char-encoded"),
        pytest.param(_encode_last, id="last-char-encoded"),
        pytest.param(_encode_all_lower_hex, id="all-encoded-lower-hex"),
        pytest.param(lambda k: f"{k}%00junk", id="decoded-nul-ends-name"),
        pytest.param(str.upper, id="upper-case"),
        pytest.param(lambda k: k[0].upper() + k[1:], id="mixed-case"),
    ],
)
def test_a_local_socket_option_is_refused(scheme, key, spell):
    _refused(f"{scheme}://{HOST}:5000?{spell(key)}=1")


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
@pytest.mark.parametrize("key", REFUSED_KEYS)
@pytest.mark.parametrize(
    "query",
    [
        "{key}",  # a bool option with no value: FFmpeg sets it to 1
        "{key}&pkt_size=1316",  # no value, not last
        "fifo_size=1000&{key}=0.0.0.0",  # after a harmless option
        "a=b%26c&{key}=1",  # an encoded '&' does not split; the raw one does
        "fifo_size=1000&&{key}=1",  # empty segment
        "{key}=",  # empty value
    ],
)
def test_a_local_socket_option_is_refused_wherever_it_sits(scheme, key, query):
    _refused(f"{scheme}://{HOST}:5000?{query.format(key=key)}")


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
def test_the_query_is_found_the_way_ffmpeg_finds_it(scheme):
    """FFmpeg takes the query from the first '?' (``strchr``) and has no
    fragment, so a '#' cannot hide an option from the check."""
    _refused(f"{scheme}://{HOST}:5000#?localaddr=0.0.0.0")
    _refused(f"{scheme}://{HOST}:5000/path#x?localport=5001")


def test_the_refusal_comes_after_the_address_check():
    with patch.object(stream_outbound, "get_ssrf_mode", return_value=SSRFMode.PUBLIC_ONLY):
        with pytest.raises(SSRFError) as raised:
            validate_stream_subprocess_url(f"udp://{HOST}:5000?localaddr=0.0.0.0")
    # The LAN address is denied first, by the address policy's own message.
    assert str(raised.value) != LOCAL_SOCKET_MESSAGE


# ------------------------------------------------------- source filter values


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
@pytest.mark.parametrize("key", ["sources", "block", "s%6Furces", "SOURCES"])
@pytest.mark.parametrize(
    "value",
    [
        "192.0.2.1%26localaddr%3D0.0.0.0",  # decodes to an '&' the RTP protocol re-embeds
        "192.0.2.1%2526localaddr%253D0.0.0.0",  # decodes to '%26', decoded again downstream
        "192.0.2.1+x",  # '+' decodes to a space
        '"192.0.2.1"',  # av_get_token quoting
        "192.0.2.1\\,x",  # av_get_token escaping
        "192.0.2.1?x",
        "192.0.2.1=x",
    ],
)
def test_a_source_filter_must_be_a_plain_address_list(scheme, key, value):
    _refused(f"{scheme}://{HOST}:5000?{key}={value}", SOURCE_FILTER_MESSAGE)


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
@pytest.mark.parametrize(
    "value",
    ["192.0.2.1", "192.0.2.1,198.51.100.7", "2001:db8::1", "source-1.provider.example", ""],
)
def test_a_plain_source_filter_is_allowed(scheme, value):
    validate_stream_subprocess_url(f"{scheme}://{HOST}:5000?sources={value}")
    validate_stream_subprocess_url(f"{scheme}://{HOST}:5000?block={value}")


# ---------------------------------------------------------- allowed queries


@pytest.mark.parametrize("scheme", ["udp", "rtp"])
@pytest.mark.parametrize(
    "query",
    [
        "",
        "?fifo_size=1000000",
        "?pkt_size=1316",
        "?overrun_nonfatal=1&fifo_size=50000&buffer_size=65536",
        "?timeout=0",
        "?connect=1",
        "?ttl=4",
        "?sources=192.0.2.1",
        "?x=localaddr",  # the name as a value, not a key
        "?a=b?localaddr=1",  # FFmpeg splits only on '&': this is a's value
        "?localaddrx=1",
        "?xlocaladdr=1",
        "?local+addr=1",  # '+' decodes to a space: "local addr"
        "?local+port=5001",  # '+' decodes to a space: "local port"
        "?local%zzaddr=1",  # an invalid escape is copied as-is
        # FFmpeg ignores a key whose raw name is 128 bytes or more (find_opt's
        # 128-byte buffer), so this never reaches the option table.
        "?localaddr%00" + "a" * 116 + "=0.0.0.0",
    ],
)
def test_harmless_and_needed_options_are_allowed(scheme, query):
    validate_stream_subprocess_url(f"{scheme}://{HOST}:5000{query}")


def test_multicast_forms_pass_the_option_check():
    """Multicast destinations are refused by the address policy itself; the
    option check on its own lets their usual forms through."""
    for url in (
        "udp://@239.1.1.1:5000",
        "udp://239.1.1.1:5000?sources=192.0.2.1&fifo_size=1000000&overrun_nonfatal=1",
        "rtp://239.1.1.1:5000?sources=192.0.2.1",
    ):
        stream_outbound._refuse_local_socket_options(url)


def test_rtmp_queries_are_not_read_as_socket_options():
    """RTMP builds its own TCP URL and never parses these keys."""
    validate_stream_subprocess_url(f"rtmp://{HOST}/live/stream?localport=1")


# ------------------------------------------------------------ strict UTF-8

UTF8_MESSAGE = "Stream URL is not valid UTF-8"


@pytest.mark.parametrize("scheme", ["udp", "rtp", "rtmp"])
def test_a_url_that_is_not_strict_utf8_is_refused(scheme):
    """POSIX argv encodes with os.fsencode (surrogateescape): each lone
    surrogate U+DC80..U+DCFF reaches FFmpeg as ONE byte. This name is 52
    bytes for FFmpeg (it reads ``localaddr``) but would be 132 bytes under a
    surrogatepass encoding, past the 128-byte "ignored name" rule."""
    url = f"{scheme}://{HOST}:5?localaddr%00" + "\udc80" * 40 + "=0.0.0.0"
    assert len(("localaddr%00" + "\udc80" * 40).encode("utf-8", "surrogateescape")) == 52
    with patch.object(stream_outbound, "validate_outbound_url") as address_check:
        _refused(url, UTF8_MESSAGE)
    address_check.assert_not_called()


# ------------------------------------------------------- control characters


@pytest.mark.parametrize("scheme", ["udp", "rtp", "rtmp"])
@pytest.mark.parametrize(
    "template",
    [
        "{scheme}://{host}\t:5000",
        "{scheme}://{host}:50\r00",
        "{scheme}://{host}:5000?pkt_size=1316\n",
        "{scheme}://{host}:5000?local\taddr=0.0.0.0",
        "{scheme}://{host}\x00:5000",
        "{scheme}://{host}:5000\x01",
        "{scheme}://{host}:5000?x=\x1f",
        "{scheme}://{host}:5000?x=\x7f",
        "\t{scheme}://{host}:5000",
        "\x01{scheme}://{host}:5000",
        " {scheme}://{host}:5000",
        "{sch}\t{eme}://{host}:5000",
    ],
)
def test_control_characters_are_refused_before_the_url_is_parsed(scheme, template):
    url = template.format(scheme=scheme, host=HOST, sch=scheme[:2], eme=scheme[2:])
    with patch.object(stream_outbound, "validate_outbound_url") as address_check:
        _refused(url, CONTROL_MESSAGE)
    address_check.assert_not_called()


# --------------------------------------------- the spawn path and ECM's timeout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        f"udp://{HOST}:5000?local%61ddr=0.0.0.0",
        f"rtp://{HOST}:5000?localrtpport=6000",
        f"udp://{HOST}\t:5000",
    ],
)
async def test_validated_subprocess_input_refuses_before_yielding(url):
    entered = False
    with pytest.raises(SSRFError):
        async with validated_subprocess_input(url):
            entered = True
    assert entered is False


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["udp", "rtp"])
async def test_an_allowed_query_still_gets_ecm_timeout_last(scheme):
    url = f"{scheme}://{HOST}:5000?fifo_size=1000&pkt_size=1316"
    async with validated_subprocess_input(url) as subprocess_input:
        _options, argument = input_io_timeout(subprocess_input.argument, 3_000_000)
    # A unicast RTP host is also ECM's own local address for the RTP sockets
    # (bead enhancedchannelmanager-almrn); the provider's query cannot set it.
    ecm_query = f"localaddr={HOST}&timeout=3000000" if scheme == "rtp" else "timeout=3000000"
    assert argument == f"{url}&{ecm_query}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("vlc_stream_user_agent")
@pytest.mark.parametrize("method", ["_run_ffprobe", "_run_resdet", "_detect_black_screen"])
@pytest.mark.parametrize(
    "url", [f"udp://{HOST}:5000?local%61ddr=0.0.0.0", f"rtp://{HOST}:5000?reuse=1"]
)
async def test_the_prober_refuses_before_spawning_ffmpeg(method, url, tmp_path):
    from stream_prober import StreamProber

    prober = StreamProber(MagicMock(), _resdet_lock_path=tmp_path / "resdet.pipeline.lock")
    spawn = AsyncMock()
    with patch("stream_prober.asyncio.create_subprocess_exec", spawn):
        with pytest.raises(SSRFError) as raised:
            await getattr(prober, method)(url)
    assert str(raised.value) == LOCAL_SOCKET_MESSAGE
    spawn.assert_not_awaited()


# ------------------------------------------------- FFmpeg's decoding, ported


@pytest.mark.parametrize(
    "raw,decoded",
    [
        (b"local%61ddr", b"localaddr"),
        (b"%6c%6F", b"lo"),
        (b"a+b", b"a b"),
        (b"%zz", b"%zz"),  # invalid escape: all three bytes copied
        (b"%4", b"%4"),  # too short to be an escape
        (b"%", b"%"),
        (b"x%4", b"x%4"),
        (b"%41%", b"A%"),
        (b"%%41", b"%%41"),  # '%' + '%4' is invalid; then '1' is literal
        (b"%00", b"\x00"),
    ],
)
def test_urldecode_matches_ffmpeg(raw, decoded):
    assert _ffmpeg_urldecode(raw) == decoded


def test_option_names_follow_find_opt():
    names = list(
        _ffmpeg_query_option_names(
            "udp://h:1?a=1&local%61ddr%00x=2&&" + "b" * 127 + "=3&" + "c" * 128 + "=4#&reuse"
        )
    )
    assert names == [b"a", b"localaddr", b"", b"b" * 127, None, b"reuse"]
    assert list(_ffmpeg_query_option_names("udp://h:1")) == []


# ----------------------------------------------------------- real FFmpeg 8.1.3

FFPROBE = shutil.which("ffprobe")
real = pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")


def _udp_binds(port: int) -> set[str]:
    """Local addresses (hex, /proc/net/udp form) bound to ``port``."""
    try:
        with open("/proc/net/udp", encoding="ascii") as table:
            rows = table.read().splitlines()[1:]
    except OSError:
        pytest.skip("no /proc/net/udp")
    suffix = f":{port:04X}"
    return {row.split()[1] for row in rows if row.split()[1].endswith(suffix)}


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _ffprobe_reading(url: str):
    process = subprocess.Popen(
        [FFPROBE, "-v", "quiet", "-protocol_whitelist", "udp,rtp", "-timeout", "5000000", url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        process.kill()
        process.wait()


def _bound_while_reading(url: str, port: int) -> set[str]:
    with _ffprobe_reading(url):
        for _ in range(100):
            bound = _udp_binds(port)
            if bound:
                return bound
            time.sleep(0.05)
    return set()


@real
@pytest.mark.parametrize(
    "query", ["?localaddr=0.0.0.0", "?local%61ddr=0.0.0.0", "?localaddr%00x=0.0.0.0"]
)
def test_real_ffmpeg_binds_all_interfaces_for_localaddr_and_ecm_refuses_it(query):
    """The premise, measured: FFmpeg 8.1.3 binds 0.0.0.0 for these keys."""
    port = _free_udp_port()
    assert _bound_while_reading(f"udp://127.0.0.1:{port}", port) == {f"0100007F:{port:04X}"}
    assert _bound_while_reading(f"udp://127.0.0.1:{port}{query}", port) == {
        f"00000000:{port:04X}"
    }
    with patch.object(stream_outbound, "validate_outbound_url"):
        _refused(f"udp://127.0.0.1:{port}{query}")


@real
def test_real_ffmpeg_ignores_an_upper_case_key():
    """FFmpeg's option lookup is case-sensitive; ECM refuses it anyway."""
    port = _free_udp_port()
    assert _bound_while_reading(f"udp://127.0.0.1:{port}?LOCALADDR=0.0.0.0", port) == {
        f"0100007F:{port:04X}"
    }


@real
@pytest.mark.parametrize(
    "scheme,key",
    [
        ("udp", "localport"),
        ("udp", "local%5Fport"),
        ("rtp", "localrtpport"),
        ("rtp", "local%72tpport"),
        ("rtp", "localport"),
    ],
)
def test_real_ffmpeg_moves_the_bind_port_and_ecm_refuses_it(scheme, key):
    port, moved = _free_udp_port(), _free_udp_port()
    url = f"{scheme}://127.0.0.1:{port}?{key}={moved}"
    assert _bound_while_reading(url, moved) == {f"0100007F:{moved:04X}"}
    with patch.object(stream_outbound, "validate_outbound_url"):
        _refused(url)


@pytest.fixture(scope="module")
def mpegts(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed (present in the ECM image)")
    path = tmp_path_factory.mktemp("dragr") / "fixture.ts"
    try:
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25", "-t", "4",
             "-c:v", "mpeg2video", "-f", "mpegts", str(path)],
            check=True, timeout=120, capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"ffmpeg cannot build the MPEG-TS fixture (exit {exc.returncode})")
    return path


@real
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    ["", "?fifo_size=100000", "?pkt_size=1316", "?sources=127.0.0.1", "?overrun_nonfatal=1"],
)
async def test_real_ffprobe_reads_an_allowed_udp_url_through_the_guard(mpegts, query):
    """Allowed forms pass the full validator (address policy stubbed for the
    loopback fixture) and FFmpeg reads them with ECM's timeout appended."""
    ffmpeg = shutil.which("ffmpeg")
    port = _free_udp_port()
    sender = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "quiet", "-re", "-stream_loop", "-1",
        "-i", str(mpegts), "-c", "copy", "-f", "mpegts", f"udp://127.0.0.1:{port}?pkt_size=1316",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        with patch.object(stream_outbound, "validate_outbound_url"):
            async with validated_subprocess_input(f"udp://127.0.0.1:{port}{query}") as given:
                options, argument = input_io_timeout(given.argument, 5_000_000)
        probe = await asyncio.create_subprocess_exec(
            FFPROBE, "-v", "error", "-protocol_whitelist", "udp", *options, argument,
            "-show_entries", "format=format_name", "-of", "csv=p=0",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(probe.communicate(), timeout=30)
    finally:
        if sender.returncode is None:
            sender.kill()
        await sender.wait()
    assert out.decode().strip() == "mpegts"
