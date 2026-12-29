"""Keep HLS demuxer checks without exposing provider URLs (n3efz/x1xne, yupfg)."""

import asyncio
from contextlib import asynccontextmanager
import json
import re
import shutil
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from aiohttp import web
from security import stream_outbound
from tests.fixtures import mpegts_synth

REQUEST = SimpleNamespace(scheme="http", host="127.0.0.1:12345")
TOKEN = r"/resource/[0-9a-f]{32}"


@pytest.mark.parametrize(
    ("path", "suffix"),
    [
        ("master.m3u8", ".m3u8"),
        ("segment.ts", ".ts"),
        ("segment.TS", ".ts"),
        ("fragment.m4s", ".m4s"),
        ("init.mp4", ".mp4"),
        ("audio.aac", ".aac"),
        ("audio.ac3", ".ac3"),
        ("captions.vtt", ".vtt"),
        ("captions.webvtt", ".webvtt"),
        ("segment", ""),
        ("secret.private", ""),
        ("secret.php", ""),
        ("file.ts/secret", ""),
        ("file%2Ets", ""),
    ],
)
def test_local_url_keeps_only_known_media_suffix(path, suffix):
    upstream = f"https://user:password@provider.invalid/private/{path}?token=credential"
    relay = stream_outbound._LocalStreamRelay(
        "https://provider.invalid/master.m3u8", {}, 1
    )
    request = SimpleNamespace(scheme="http", host="127.0.0.1:12345")

    local = relay._local_url(request, upstream)

    token = local.rsplit("/", 1)[-1]
    assert re.fullmatch(r"[0-9a-f]{32}" + re.escape(suffix), token)
    assert relay._targets[token] == upstream
    assert relay._local_url(request, upstream) == local
    assert local.startswith("http://127.0.0.1:12345/resource/")
    for private in ("user", "password", "provider.invalid", "private", "credential"):
        assert private not in local


def test_manifest_retains_media_types_but_not_provider_paths_or_credentials():
    relay = stream_outbound._LocalStreamRelay(
        "https://provider.invalid/master.m3u8", {}, 1
    )
    request = SimpleNamespace(scheme="http", host="127.0.0.1:12345")
    manifest = (
        b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="../secrets/key.php?token=key-secret"\n'
        b'#EXT-X-MAP:URI="init.mp4?token=init-secret"\n'
        b"#EXTINF:1,\nsegment.ts?token=segment-secret\n#EXT-X-ENDLIST\n"
    )

    rewritten = relay._rewrite_hls(
        request, manifest, "https://provider.invalid/media/list.m3u8"
    ).decode()

    assert re.search(r"/resource/[0-9a-f]{32}\.ts\n", rewritten)
    assert re.search(r'/resource/[0-9a-f]{32}\.mp4"', rewritten)
    assert re.search(r'/resource/[0-9a-f]{32}"', rewritten)
    assert set(relay._targets.values()) == {
        "https://provider.invalid/master.m3u8",
        "https://provider.invalid/secrets/key.php?token=key-secret",
        "https://provider.invalid/media/init.mp4?token=init-secret",
        "https://provider.invalid/media/segment.ts?token=segment-secret",
    }
    for private in (
        "provider.invalid",
        "key-secret",
        "init-secret",
        "segment-secret",
        "key.php",
        "segment.ts",
    ):
        assert private not in rewritten


@pytest.mark.asyncio
async def test_suffix_substitution_is_unknown_token_and_never_fetches(monkeypatch):
    relay = stream_outbound._LocalStreamRelay(
        "https://provider.invalid/master.m3u8", {}, 1
    )
    token = relay._register("https://provider.invalid/segment.ts")
    assert token.endswith(".ts")
    forged = token.removesuffix(".ts") + ".mp4"
    fetch = Mock(
        side_effect=AssertionError("unknown token must not initiate upstream traffic")
    )
    monkeypatch.setattr(stream_outbound, "stream_request", fetch)

    with pytest.raises(web.HTTPNotFound):
        await relay._handle(SimpleNamespace(match_info={"token": forged}))

    fetch.assert_not_called()


def test_collision_and_resource_limit_still_apply_to_suffixed_tokens(monkeypatch):
    values = iter(["a" * 32, "b" * 32, "b" * 32, "c" * 32])
    monkeypatch.setattr(stream_outbound.secrets, "token_hex", lambda size: next(values))
    relay = stream_outbound._LocalStreamRelay(
        "https://provider.invalid/master.m3u8", {}, 1
    )
    first = relay._register("https://provider.invalid/one.ts")
    second = relay._register("https://provider.invalid/two.ts")
    assert first == "b" * 32 + ".ts"
    assert second == "c" * 32 + ".ts"
    monkeypatch.setattr(stream_outbound, "_MAX_RELAY_RESOURCES", 3)
    with pytest.raises(stream_outbound.SSRFError, match="resource limit"):
        relay._register("https://provider.invalid/three.ts")


# ------------------------------------------------------------------ GH #1151 (yupfg)
# FFmpeg's HLS demuxer rejects a segment whose URL carries no allowed media
# extension ("URL ... is not in allowed_segment_extensions"). Providers often
# name segments without one, so when the upstream path has no known media
# suffix the relay takes the public hint from the resource's playlist role.

EDGE = "https://edge.invalid/hls/abc/index.m3u8?tok=1"
EDGE_DIR = "https://edge.invalid/hls/abc/"


def _relay():
    return stream_outbound._LocalStreamRelay(
        "https://provider.invalid/live/user/pass/1151.ts", {}, 1
    )


def _rewrite(relay, manifest: str) -> str:
    return relay._rewrite_hls(REQUEST, manifest.encode(), EDGE).decode()


def _token_for(relay, upstream: str) -> str:
    return relay._tokens_by_target[upstream]


@pytest.mark.parametrize(
    ("segment", "upstream", "suffix"),
    [
        ("segment", EDGE_DIR + "segment", ".ts"),
        ("seg.php?id=7", EDGE_DIR + "seg.php?id=7", ".ts"),
        ("get?file=seg7.ts", EDGE_DIR + "get?file=seg7.ts", ".ts"),
        ("seg/123", EDGE_DIR + "seg/123", ".ts"),
        ("chunk.jpg", EDGE_DIR + "chunk.jpg", ".ts"),
        ("https://cdn.invalid/a/b/c", "https://cdn.invalid/a/b/c", ".ts"),
        ("http://cdn.invalid/a/b/c?x=1", "http://cdn.invalid/a/b/c?x=1", ".ts"),
        # A known upstream media suffix still wins over the role hint.
        ("seg.ts?token=x", EDGE_DIR + "seg.ts?token=x", ".ts"),
        ("audio.aac", EDGE_DIR + "audio.aac", ".aac"),
        ("frag.m4s", EDGE_DIR + "frag.m4s", ".m4s"),
    ],
)
def test_media_segment_without_media_suffix_gets_ts_hint(segment, upstream, suffix):
    relay = _relay()
    rewritten = _rewrite(
        relay, f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{segment}\n"
    )

    token = _token_for(relay, upstream)
    assert re.fullmatch(r"[0-9a-f]{32}" + re.escape(suffix), token)
    assert f"\nhttp://127.0.0.1:12345/resource/{token}\n" in rewritten
    for private in ("edge.invalid", "cdn.invalid", "seg.php", "file=", "chunk"):
        assert private not in rewritten


def test_fmp4_playlist_hints_init_section_and_fragments_but_not_keys():
    relay = _relay()
    _rewrite(
        relay,
        '#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="init?v=1"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="key?id=1"\n'
        "#EXTINF:2,\nfrag/1\n#EXTINF:2,\nfrag/2.m4s\n#EXTINF:2,\nfrag/3.ts\n",
    )

    assert re.fullmatch(r"[0-9a-f]{32}\.mp4", _token_for(relay, EDGE_DIR + "init?v=1"))
    assert _token_for(relay, EDGE_DIR + "frag/1").endswith(".m4s")
    assert _token_for(relay, EDGE_DIR + "frag/2.m4s").endswith(".m4s")
    assert _token_for(relay, EDGE_DIR + "frag/3.ts").endswith(".ts")
    # Keys are not segments: FFmpeg applies no extension check to them, and
    # an extension would only advertise a media type the key does not have.
    assert re.fullmatch(r"[0-9a-f]{32}", _token_for(relay, EDGE_DIR + "key?id=1"))


def test_master_playlist_hints_variants_and_renditions_as_playlists():
    relay = _relay()
    _rewrite(
        relay,
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="audio/en"\n'
        '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=1,URI="iframe?id=1"\n'
        "#EXT-X-STREAM-INF:BANDWIDTH=800000\nvariant?id=1\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=900000\nhd.m3u8\n",
    )

    for upstream in ("audio/en", "iframe?id=1", "variant?id=1", "hd.m3u8"):
        token = _token_for(relay, EDGE_DIR + upstream)
        assert re.fullmatch(r"[0-9a-f]{32}\.m3u8", token), upstream


class _ChunkedResponse:
    """An upstream response whose body arrives in exactly the given chunks."""

    def __init__(self, chunks, content_type, logical_url=None):
        self._chunks = list(chunks)
        self.status_code = 200
        self.headers = {"content-type": content_type} if content_type else {}
        self.extensions = {"ssrf_logical_url": logical_url} if logical_url else {}

    def raise_for_status(self):
        return None

    async def aiter_bytes(self, chunk_size):
        for chunk in self._chunks:
            yield chunk


async def _get_through_relay(url, chunks, content_type):
    @asynccontextmanager
    async def fake_request(_url, **_kwargs):
        yield _ChunkedResponse(chunks, content_type)

    with patch.object(stream_outbound, "stream_request", fake_request):
        async with stream_outbound.validated_subprocess_input(url) as subprocess_input:
            async with httpx.AsyncClient() as client:
                return await client.get(subprocess_input.argument)


UNLABELLED_PLAYLIST = (
    b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
    b"#EXTINF:2,\nhttp://10.0.0.5/seg/1\n#EXTINF:2,\nhttps://cdn.invalid/seg/2\n"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["text/plain", "application/octet-stream", ""])
@pytest.mark.parametrize(
    "chunks",
    [
        [UNLABELLED_PLAYLIST],
        # BOM and leading whitespace, with the marker split across chunks.
        [b"\xef\xbb\xbf \r\n#EX", b"TM3U" + UNLABELLED_PLAYLIST[7:]],
    ],
    ids=["one-chunk", "split-marker"],
)
async def test_unlabelled_playlist_is_rewritten_so_ffmpeg_never_sees_upstream(
    content_type, chunks
):
    """A nested playlist with no .m3u8 path and no mpegurl type is still a
    playlist: it is rewritten like any other, so FFmpeg sees only relay
    tokens (GH #1151, "Protocol 'https' not on whitelist")."""
    response = await _get_through_relay(
        "https://provider.invalid/plv/variant?id=1", chunks, content_type
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    uris = [
        line for line in response.text.splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert len(uris) == 2
    for uri in uris:
        assert re.fullmatch(r"http://127\.0\.0\.1:\d+" + TOKEN + r"\.ts", uri)
    assert "10.0.0.5" not in response.text
    assert "cdn.invalid" not in response.text


TS_PACKETS = (b"\x47" + bytes(187)) * 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [[TS_PACKETS], [TS_PACKETS[:3], TS_PACKETS[3:]], [b"abc"], [b""], [b"  \n", b"#"]],
    ids=["ts", "ts-split", "short", "empty", "whitespace"],
)
async def test_media_bodies_still_pass_through_byte_identical(chunks):
    response = await _get_through_relay(
        "https://provider.invalid/s/segment", chunks, "video/mp2t"
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp2t"
    assert response.content == b"".join(chunks)


@pytest.mark.asyncio
async def test_sniffed_playlist_keeps_the_manifest_size_limit():
    body = b"#EXTM3U\n" + b"#" * stream_outbound._MAX_HLS_MANIFEST_BYTES
    chunks = [body[i:i + 65536] for i in range(0, len(body), 65536)]

    response = await _get_through_relay(
        "https://provider.invalid/plv/variant", chunks, "text/plain"
    )

    assert response.status_code == 413


FFPROBE = shutil.which("ffprobe")


@pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")
@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["extensionless", "script", "variant-text-plain"])
async def test_real_ffprobe_probes_relayed_hls_with_opaque_segment_urls(shape):
    """The reporter's shape end to end: an Xtream .ts URL whose response is an
    HLS playlist with absolute https:// segments that carry no media
    extension. Runs StreamProber's real ffprobe invocation (relay whitelist,
    FFmpeg's segment-extension checks left on) against the relay; upstream is
    an in-process fake, so nothing leaves the host."""
    import stream_prober

    segments = mpegts_synth.hls_segments(
        mpegts_synth.frames_for(mpegts_synth.Profile(name="gh1151", video_bps=400_000), 6.0),
        2.0,
    )
    initial = "https://provider.invalid/live/user/pass/1151.ts"
    if shape == "script":
        segment_urls = [f"https://cdn.invalid/seg.php?i={i}" for i in range(len(segments))]
    else:
        segment_urls = [f"https://cdn.invalid/s/{i}" for i in range(len(segments))]
    media = mpegts_synth.media_playlist(
        [(url, duration) for url, (_, duration) in zip(segment_urls, segments)], endlist=True
    )
    bodies = {url: ([data], "video/mp2t") for url, (data, _) in zip(segment_urls, segments)}
    if shape == "variant-text-plain":
        variant = "https://edge.invalid/hls/1151/variant?id=1"
        bodies[initial] = (
            [mpegts_synth.master_playlist([(variant, 800_000)])],
            "application/vnd.apple.mpegurl",
        )
        bodies[variant] = ([media], "text/plain")
    else:
        bodies[initial] = ([media], "application/vnd.apple.mpegurl")
    requested = []

    @asynccontextmanager
    async def fake_request(url, **_kwargs):
        requested.append(url)
        chunks, content_type = bodies[url]
        yield _ChunkedResponse(chunks, content_type, logical_url=url)

    class Prober:
        probe_timeout = 15
        _subprocess_http_timeout = staticmethod(
            stream_prober.StreamProber._subprocess_http_timeout
        )

    with patch.object(stream_outbound, "stream_request", fake_request):
        result = await asyncio.wait_for(
            stream_prober.StreamProber._run_ffprobe_once(
                Prober(), initial, user_agent="ECM-test"
            ),
            timeout=30,
        )

    assert result["format"]["format_name"] == "hls", json.dumps(result)[:500]
    # The synthetic segments carry zero-filled payloads, so ffprobe reports
    # their two MPEG-TS elementary streams without codecs. Only demuxed
    # segment bytes can produce them; a playlist alone yields no streams.
    streams = result["streams"]
    assert len(streams) == 2
    assert all(stream["time_base"] == "1/90000" for stream in streams)
    assert set(segment_urls) & set(requested)


# ------------------------------------------------------------------ yupfg review F1
# The relay reads a playlist the way FFmpeg will: every URI attribute form is
# relayed, a playlist with control bytes is refused, and the rewritten output
# must reference nothing but relay tokens or the whole playlist is refused.

X = "http://10.0.0.5"
F1_REWRITTEN = {
    "unquoted-key": (
        f"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI={X}/key\n#EXTINF:1,\nseg.ts\n",
        [f"{X}/key"],
    ),
    "unquoted-map": (
        f"#EXTM3U\n#EXT-X-MAP:URI={X}/init.mp4\n#EXTINF:1,\nseg\n",
        [f"{X}/init.mp4"],
    ),
    "unquoted-media": (
        f'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI={X}/child\n'
        "#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n",
        [f"{X}/child"],
    ),
    "space-separated": (
        f"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128 URI={X}/key2 IV=0x00\n#EXTINF:1,\nseg.ts\n",
        [f"{X}/key2"],
    ),
    "escaped-quote": (
        f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{X}/k\\"ey",IV=0x00\n#EXTINF:1,\nseg.ts\n',
        [f'{X}/k"ey'],
    ),
    "leading-space-line": (
        f"#EXTM3U\n#EXTINF:1,\n   {X}/lead.ts\n",
        [f"{X}/lead.ts"],
    ),
}


def _ffmpeg_lines(text: str):
    """Lines as FFmpeg's ff_get_line splits them (CR, LF and NUL)."""
    return [line.rstrip(" \t") for line in re.split(r"[\r\n\x00]", text)]


@pytest.mark.parametrize("case", sorted(F1_REWRITTEN))
def test_every_uri_form_ffmpeg_accepts_is_relayed(case):
    manifest, upstreams = F1_REWRITTEN[case]
    relay = _relay()

    rewritten = _rewrite(relay, manifest)

    assert "10.0.0.5" not in rewritten
    for upstream in upstreams:
        assert upstream in relay._tokens_by_target
    for line in _ffmpeg_lines(rewritten):
        if line and not line.startswith("#"):
            assert re.fullmatch(r"http://127\.0\.0\.1:12345" + TOKEN + r"(\.\w+)?", line)


def test_unquoted_uri_keeps_its_role_suffix():
    relay = _relay()
    _rewrite(relay, F1_REWRITTEN["unquoted-map"][0])
    assert _token_for(relay, f"{X}/init.mp4").endswith(".mp4")
    relay = _relay()
    _rewrite(relay, F1_REWRITTEN["unquoted-media"][0])
    assert _token_for(relay, f"{X}/child").endswith(".m3u8")


@pytest.mark.parametrize(
    "manifest",
    [
        f"#EXTM3U\n#EXTINF:1,\x00{X}/nul.ts\n",
        f"#EXTM3U\n#EXTINF:1,\n{X}/a.ts\x00{X}/b.ts\n",
        f"#EXTM3U\n#EXTINF:1,\x1f\n{X}/us.ts\n",
        f"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\x01{X}/key\n",
    ],
    ids=["nul-in-tag", "nul-in-uri", "unit-separator", "soh-in-attr"],
)
def test_playlist_with_control_bytes_is_refused(manifest):
    relay = _relay()
    before = dict(relay._targets)

    with pytest.raises(stream_outbound.SSRFError) as exc_info:
        _rewrite(relay, manifest)

    assert relay._targets == before
    assert "10.0.0.5" not in str(exc_info.value)


@pytest.mark.parametrize(
    "body",
    [
        "#EXTM3U\n#EXTINF:1,Caf\xe9 \xc0 la carte\nseg.ts\n".encode("latin-1"),
        b"#EXTM3U\n#EXTINF:1,\xff\xfe\nseg.ts\n",
        b"#EXTM3U\n#EXTINF:1,title\x0c\n\x0c\nseg.ts\n",
        b"#EXTM3U\n#EXTINF:1,title\x0b\nseg.ts\n",
        "#EXTM3U\n#EXTINF:1,Café\nseg.ts\n".encode("utf-8"),
    ],
    ids=["latin-1", "invalid-utf8", "form-feed", "vertical-tab", "utf-8"],
)
def test_playlists_ffmpeg_accepts_are_relayed_with_text_bytes_kept(body):
    """FFmpeg reads playlists as bytes; non-UTF-8 titles and whitespace that
    does not end a line are accepted and passed through unchanged."""
    relay = _relay()

    rewritten = relay._rewrite_hls(REQUEST, body, EDGE)

    title = body.split(b"\n")[1].rstrip(b" \t\x0b\x0c")
    assert title in rewritten
    assert re.search(rb"\nhttp://127\.0\.0\.1:12345/resource/[0-9a-f]{32}\.ts\n", rewritten)


@pytest.mark.parametrize(
    "tag",
    [
        '#EXT-X-SESSION-DATA:DATA-ID="x",VALUE="https://cdn.invalid/v"',
        '#EXT-X-CONTENT-STEERING:SERVER-URI="https://steer.invalid/s.json",PATHWAY-ID="a"',
        '#EXT-X-DATERANGE:ID="https://ids.invalid/ad/1",START-DATE="2026-01-01T00:00:00Z"',
        '#EXT-X-DEFINE:NAME="base",VALUE="https://cdn.invalid/"',
        '#EXT-X-DATERANGE:ID="ad",START-DATE="2026-01-01T00:00:00Z",'
        'X-ASSET-URI="https://ads.invalid/a.m3u8"',
    ],
    ids=["session-data", "content-steering", "daterange-id", "define", "daterange-asset"],
)
def test_url_valued_attributes_ffmpeg_never_fetches_are_left_alone(tag):
    """FFmpeg takes resource URLs only from URI attributes and URI lines, so
    other URL-valued attributes neither get relayed nor refuse the playlist."""
    relay = _relay()

    rewritten = _rewrite(relay, f"#EXTM3U\n{tag}\n#EXTINF:1,\nseg.ts\n")

    assert f"\n{tag}\n" in rewritten
    for host in ("cdn.invalid", "steer.invalid", "ids.invalid", "ads.invalid"):
        assert not any(host in target for target in relay._targets.values())


@pytest.mark.parametrize("case", ["unquoted-key", "leading-space-line"])
def test_final_check_refuses_output_if_the_rewriter_misses_a_reference(case, monkeypatch):
    """Mutant guard: with attribute/line rewriting disabled, the output check
    alone must refuse the playlist rather than pass a provider URL to FFmpeg."""
    monkeypatch.setattr(
        stream_outbound._LocalStreamRelay, "_rewrite_hls_text",
        lambda self, request, text, base_url, *args, **kwargs: text,
    )
    relay = _relay()
    with pytest.raises(stream_outbound.SSRFError):
        _rewrite(relay, F1_REWRITTEN[case][0])


def _padded(tag: str, uri: str, keep: int) -> str:
    """A tag line padded with a client attribute to a length set by ``keep``."""
    relay_url_prefix = len('URI="')
    head = f'{tag}:X-PAD="'
    tail = f'",URI={uri}'
    pad = stream_outbound._FFMPEG_LINE_LIMIT - len(head) - len('",') - relay_url_prefix - keep
    return head + "A" * pad + tail


RELAY_URL_PREFIXES = {
    "p16": len("http://127.0.0.1"),
    "p18": len("http://127.0.0.1:1"),
    "p23": len("http://127.0.0.1:12345/"),
    "p32": len("http://127.0.0.1:12345/resource/"),
    "p48": len("http://127.0.0.1:12345/resource/") + 16,
    "p64": len("http://127.0.0.1:12345/resource/") + 32,
}


@pytest.mark.parametrize("keep", sorted(RELAY_URL_PREFIXES))
@pytest.mark.parametrize(
    ("tag", "uri"),
    [
        ("#EXT-X-MAP", "init"),
        ("#EXT-X-MEDIA", "child"),
        ("#EXT-X-KEY", "key?id=1"),
    ],
    ids=["map", "media", "key"],
)
def test_rewritten_lines_are_validated_as_ffmpeg_reads_them(tag, uri, keep):
    relay = _relay()
    line = _padded(tag, uri, RELAY_URL_PREFIXES[keep])
    if tag == "#EXT-X-KEY" and keep == "p64":
        pytest.skip("key tokens carry no suffix")

    with pytest.raises(stream_outbound.SSRFError):
        _rewrite(relay, f"#EXTM3U\n{line}\n#EXTINF:1,\nseg.ts\n")


@pytest.mark.parametrize(
    ("length", "refused"),
    [(4094, False), (4095, False), (4096, False), (4097, True), (4110, True), (4300, False)],
)
def test_lines_of_many_lengths_are_read_as_ffmpeg_reads_them(length, refused):
    relay = _relay()
    probe = relay._rewrite_hls(REQUEST, b'#EXTM3U\n#EXT-X-MAP:URI="init"\n', EDGE).decode()
    map_line = next(line for line in probe.splitlines() if line.startswith("#EXT-X-MAP"))
    pad = length - len(map_line) - len('X-PAD="",')
    line = f'#EXT-X-MAP:X-PAD="{"A" * pad}",URI="init"'
    relay = _relay()
    manifest = f"#EXTM3U\n{line}\n#EXTINF:1,\nseg.ts\n"

    if refused:
        with pytest.raises(stream_outbound.SSRFError):
            _rewrite(relay, manifest)
    else:
        rewritten = _rewrite(relay, manifest)
        out_line = next(line for line in rewritten.splitlines() if line.startswith("#EXT-X-MAP"))
        assert len(out_line.encode()) == length


@pytest.mark.parametrize(
    "line",
    [
        "#EXT-X-CUE-OUT-CONT:ElapsedTime=5,Duration=30,SCTE35=" + "A" * 5000,
        "#EXTINF:2," + "T" * 5000,
        "#EXT-X-DATERANGE:ID=\"x\",SCTE35-OUT=0x" + "F" * 6000,
    ],
    ids=["cue-out-cont", "long-title", "daterange-scte35"],
)
def test_long_comment_and_tag_lines_still_pass(line):
    relay = _relay()
    rewritten = _rewrite(relay, f"#EXTM3U\n{line}\n#EXTINF:2,\nseg.ts\n")
    assert line in rewritten


def test_long_provider_segment_url_becomes_a_short_relay_line():
    relay = _relay()
    rewritten = _rewrite(relay, "#EXTM3U\n#EXTINF:2,\nhttps://cdn.invalid/" + "a" * 5000 + "\n")
    assert all(len(line) < 200 for line in rewritten.splitlines())


def test_multibyte_text_is_read_as_ffmpeg_reads_it():
    relay = _relay()
    probe = relay._rewrite_hls(REQUEST, b'#EXTM3U\n#EXT-X-MAP:URI="init"\n', EDGE).decode()
    map_line = next(line for line in probe.splitlines() if line.startswith("#EXT-X-MAP"))
    # Two-byte UTF-8 characters: as text the line fits, as bytes it does not.
    chars = (4097 - len(map_line) - len('X-PAD="",')) // 2 + 1
    body = f'#EXTM3U\n#EXT-X-MAP:X-PAD="{"é" * chars}",URI="init"\n#EXTINF:1,\nseg.ts\n'.encode()

    with pytest.raises(stream_outbound.SSRFError):
        relay._rewrite_hls(REQUEST, body, EDGE)


def test_subtitle_rendition_segments_get_the_webvtt_hint():
    relay = _relay()
    _rewrite(
        relay,
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="en",URI="subs"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="audio"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=1,SUBTITLES="s",AUDIO="a"\nvideo\n',
    )
    child = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\npart1\n"

    for name, suffix in (("subs", ".vtt"), ("audio", ".ts"), ("video", ".ts")):
        url = EDGE_DIR + name
        relay._rewrite_hls(REQUEST, child, url, url=url)
        token = _token_for(relay, EDGE_DIR + "part1")
        assert token.endswith(suffix), name
        del relay._targets[token]
        del relay._tokens_by_target[EDGE_DIR + "part1"]


@pytest.mark.asyncio
async def test_relay_answers_502_and_records_the_refusal_for_a_malformed_playlist():
    failure = None
    with patch.object(stream_outbound, "stream_request", _fake_request(
        [f"#EXTM3U\n#EXTINF:1,\x00{X}/nul.ts\n".encode()], "application/vnd.apple.mpegurl",
    )):
        async with stream_outbound.validated_subprocess_input(
            "https://provider.invalid/live.m3u8"
        ) as subprocess_input:
            async with httpx.AsyncClient() as client:
                response = await client.get(subprocess_input.argument)
            try:
                await subprocess_input.raise_for_relay_failure()
            except stream_outbound.SSRFError as exc:
                failure = exc

    assert response.status_code == 502
    assert "10.0.0.5" not in response.text
    assert isinstance(failure, stream_outbound.SSRFError)


def _fake_request(chunks, content_type):
    @asynccontextmanager
    async def fake_request(_url, **_kwargs):
        yield _ChunkedResponse(chunks, content_type)

    return fake_request


@pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["unquoted-key", "unquoted-map", "unquoted-media", "space-separated", "nul"]
)
async def test_real_ffprobe_makes_no_direct_fetch_for_any_uri_form(case):
    """A loopback canary stands in for the provider's direct address: FFmpeg
    must never reach it, whatever the probe's outcome."""
    import stream_prober

    hits = []

    async def canary(request):
        hits.append(request.path)
        return web.Response(body=(b"\x47" + bytes(187)) * 50)

    app = web.Application()
    app.router.add_get("/{tail:.*}", canary)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    direct = f"http://127.0.0.1:{port}"
    manifest = {
        "unquoted-key": f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-KEY:METHOD=AES-128,URI={direct}/key\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n",
        "unquoted-map": f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:URI={direct}/init.mp4\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n",
        "unquoted-media": f'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="x",DEFAULT=YES,URI={direct}/child.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="a"\nv.m3u8\n',
        "space-separated": f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:BYTERANGE=1 URI={direct}/init2.mp4\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n",
        "nul": f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1,\x00{direct}/nul.ts\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n",
    }[case].encode()
    segment = mpegts_synth.hls_segments(
        mpegts_synth.frames_for(mpegts_synth.Profile(name="f1", video_bps=400_000), 2.0), 2.0
    )[0][0]
    initial = "https://provider.invalid/live/p.m3u8"

    @asynccontextmanager
    async def fake_request(url, **_kwargs):
        # The relay's own fetch: never forwarded to the canary.
        if url == initial:
            body, content_type = manifest, "application/vnd.apple.mpegurl"
        elif url.endswith("v.m3u8") or url.endswith("child.m3u8"):
            body = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n"
            content_type = "application/vnd.apple.mpegurl"
        else:
            body, content_type = segment, "video/mp2t"
        yield _ChunkedResponse([body], content_type, logical_url=url)

    class Prober:
        probe_timeout = 10
        _subprocess_http_timeout = staticmethod(
            stream_prober.StreamProber._subprocess_http_timeout
        )

    try:
        with patch.object(stream_outbound, "stream_request", fake_request):
            try:
                await asyncio.wait_for(
                    stream_prober.StreamProber._run_ffprobe_once(
                        Prober(), initial, user_agent="ECM-test"
                    ),
                    timeout=30,
                )
            except Exception:  # noqa: BLE001 - only the canary matters here
                pass
    finally:
        await runner.cleanup()

    assert hits == []


class _RealProber:
    probe_timeout = 10

    @staticmethod
    def _subprocess_http_timeout(read_timeout):
        import stream_prober

        return stream_prober.StreamProber._subprocess_http_timeout(read_timeout)


async def _probe_through_relay(bodies):
    """Run StreamProber's real ffprobe invocation; ``bodies`` maps upstream
    URL -> (bytes, content type). Returns (result or exception, requested)."""
    import stream_prober

    requested = []

    @asynccontextmanager
    async def fake_request(url, **_kwargs):
        requested.append(url)
        body, content_type = bodies[url]
        yield _ChunkedResponse([body], content_type, logical_url=url)

    with patch.object(stream_outbound, "stream_request", fake_request):
        try:
            outcome = await asyncio.wait_for(
                stream_prober.StreamProber._run_ffprobe_once(
                    _RealProber(), next(iter(bodies)), user_agent="ECM-test"
                ),
                timeout=30,
            )
        except Exception as exc:  # noqa: BLE001 - callers assert on the outcome
            outcome = exc
    return outcome, requested


@pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")
@pytest.mark.asyncio
@pytest.mark.parametrize("keep", ["p16", "p18", "p23", "p48"])
@pytest.mark.parametrize("tag", ["#EXT-X-MAP", "#EXT-X-MEDIA", "#EXT-X-KEY"])
async def test_real_ffprobe_reads_only_validated_playlist_lines(tag, keep):
    hits = []

    class Canary:
        async def __call__(self, request):
            hits.append(request.path)
            return web.Response(body=b"\x47" + bytes(187))

    app = web.Application()
    app.router.add_get("/{tail:.*}", Canary())
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 80).start()
    except OSError:
        pass  # Unprivileged: the relay refusal below is still asserted.
    initial = "https://provider.invalid/live/p.m3u8"
    line = _padded(tag, "res", RELAY_URL_PREFIXES[keep])
    manifest = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{line}\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n"
    try:
        outcome, requested = await _probe_through_relay(
            {initial: (manifest.encode(), "application/vnd.apple.mpegurl")}
        )
    finally:
        await runner.cleanup()

    assert isinstance(outcome, stream_outbound.SSRFError), repr(outcome)
    assert requested == [initial]
    assert hits == []


@pytest.mark.skipif(FFPROBE is None, reason="ffprobe not installed (present in the ECM image)")
@pytest.mark.asyncio
async def test_real_ffprobe_probes_a_subtitle_rendition_with_opaque_segment_urls():
    segment = mpegts_synth.hls_segments(
        mpegts_synth.frames_for(mpegts_synth.Profile(name="vtt", video_bps=400_000), 2.0), 2.0
    )[0][0]
    base = "https://edge.invalid/hls/"
    media = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nvseg\n#EXT-X-ENDLIST\n"
    subs = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nsseg\n#EXT-X-ENDLIST\n"
    master = (
        b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="en",DEFAULT=YES,'
        b'AUTOSELECT=YES,URI="subs"\n'
        b'#EXT-X-STREAM-INF:BANDWIDTH=800000,SUBTITLES="s"\nvideo\n'
    )
    mpegurl = "application/vnd.apple.mpegurl"
    outcome, requested = await _probe_through_relay({
        base + "master": (master, mpegurl),
        base + "video": (media, mpegurl),
        base + "subs": (subs, mpegurl),
        base + "vseg": (segment, "video/mp2t"),
        base + "sseg": (b"WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n", "text/vtt"),
    })

    assert isinstance(outcome, dict), repr(outcome)
    assert outcome["format"]["format_name"] == "hls"
