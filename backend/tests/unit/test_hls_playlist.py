"""Bead 0m06f.6.8: HLS playlist parsing for segment-sampled media bitrate.

Pure parsing and selection, no I/O. Playlists are synthetic
(``tests/fixtures/mpegts_synth.py``); nothing contacts a provider.
"""

import time

import pytest

import hls_playlist
from hls_playlist import (
    MAX_TAG_LINE_BYTES,
    HlsUnmeasurable,
    MasterPlaylist,
    MediaPlaylist,
    choose_segments,
    choose_variant,
    is_playlist,
    parse_playlist,
)
from tests.fixtures import mpegts_synth as synth

BASE = "https://edge.invalid/live/chan/index.m3u8?token=abc"


def media(entries, **kwargs):
    return parse_playlist(synth.media_playlist(entries, **kwargs), BASE)


# --------------------------------------------------------------- detection

@pytest.mark.parametrize("head,expected", [
    (b"#EXTM3U\n#EXT-X-VERSION:3\n", True),
    (b"\xef\xbb\xbf#EXTM3U\r\n", True),
    (b"  \r\n#EXTM3U\n", True),
    (b"\x47\x40\x00\x10" + bytes(184), False),
    (b"#EXTINF:-1,Channel\nhttp://x/1.ts\n", False),
    (b"", False),
])
def test_is_playlist(head, expected):
    assert is_playlist(head) is expected


# --------------------------------------------------------------- media playlists

def test_media_playlist_resolves_segments_against_the_playlist_url():
    parsed = media([("seg1.ts", 6.0), ("../other/seg2.ts?x=1", 6.006),
                    ("/root/seg3.ts", 5.5), ("https://cdn.invalid/a/seg4.ts", 6.0)])
    assert isinstance(parsed, MediaPlaylist)
    assert [s.uri for s in parsed.segments] == [
        "https://edge.invalid/live/chan/seg1.ts",
        "https://edge.invalid/live/other/seg2.ts?x=1",
        "https://edge.invalid/root/seg3.ts",
        "https://cdn.invalid/a/seg4.ts",
    ]
    assert [s.duration for s in parsed.segments] == pytest.approx([6.0, 6.006, 5.5, 6.0])
    assert parsed.endlist is False


def test_crlf_bom_and_unknown_tags_are_tolerated():
    body = (b"\xef\xbb\xbf#EXTM3U\r\n#EXT-X-TARGETDURATION:4\r\n"
            b"#EXT-X-PROGRAM-DATE-TIME:2026-12-02T00:00:00Z\r\n"
            b"#EXTINF:4,title\r\nseg.ts\r\n#EXT-X-DISCONTINUITY\r\n#EXTINF:4.0,\r\nseg2.ts\r\n")
    parsed = parse_playlist(body, BASE)
    assert [s.uri.rsplit("/", 1)[1] for s in parsed.segments] == ["seg.ts", "seg2.ts"]


def test_endlist_is_recorded():
    assert media([("a.ts", 6.0)], endlist=True).endlist is True


@pytest.mark.parametrize("tag", [
    '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://k"',
    '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="k"',
])
def test_encrypted_playlist_is_unmeasurable(tag):
    with pytest.raises(HlsUnmeasurable, match="encrypted"):
        media([("a.ts", 6.0)], header_tags=(tag,))


def test_key_method_none_is_measurable():
    parsed = media([("a.ts", 6.0)], header_tags=("#EXT-X-KEY:METHOD=NONE",))
    assert len(parsed.segments) == 1


def test_fmp4_init_section_is_unmeasurable():
    with pytest.raises(HlsUnmeasurable, match="fMP4"):
        media([("a.m4s", 6.0)], header_tags=('#EXT-X-MAP:URI="init.mp4"',))


def test_byte_range_segments_are_unmeasurable():
    with pytest.raises(HlsUnmeasurable, match="byte-range"):
        media([("a.ts", 6.0)], header_tags=("#EXT-X-BYTERANGE:1000@0",))


@pytest.mark.parametrize("uri", [
    "file:///etc/passwd", "ftp://edge.invalid/a.ts", "data:video/mp2t;base64,AAAA",
    "gopher://edge.invalid/", "http:///nohost.ts", "javascript:alert(1)",
])
def test_non_http_segment_uri_is_unmeasurable(uri):
    with pytest.raises(HlsUnmeasurable, match="URI"):
        media([("ok.ts", 6.0), (uri, 6.0)])


@pytest.mark.parametrize("body", [
    b"",
    b"#EXTM3U\n#EXT-X-VERSION:3\n",  # no segments
    b"not a playlist\nseg.ts\n",
    b"#EXTM3U\n#EXTINF:6,\n\xff\xfe\n",  # not UTF-8
    b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n#EXTINF:6,\nseg.ts\n',  # mixed
])
def test_malformed_playlists_are_unmeasurable(body):
    with pytest.raises(HlsUnmeasurable):
        parse_playlist(body, BASE)


def test_an_iptv_channel_list_is_not_a_media_playlist():
    """An M3U channel list also starts #EXTM3U; its entries are other live streams."""
    body = (b'#EXTM3U\n#EXTINF:-1 tvg-id="a" group-title="News",Channel A\nhttp://p.invalid/1.ts\n'
            b'#EXTINF:-1,Channel B\nhttp://p.invalid/2.ts\n')
    with pytest.raises(HlsUnmeasurable, match="TARGETDURATION"):
        parse_playlist(body, BASE)


@pytest.mark.parametrize("value", ["abc", "-6", "nan", "inf", ""])
def test_unreadable_extinf_counts_as_zero_seconds(value):
    body = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:{value},\nseg.ts\n".encode()
    assert parse_playlist(body, BASE).segments[0].duration == 0.0


# --------------------------------------------------------------- master playlists

def test_master_playlist_lists_variants_in_order():
    body = synth.master_playlist([("low/index.m3u8", 1_500_000), ("https://cdn.invalid/hi.m3u8", 6_000_000)])
    parsed = parse_playlist(body, BASE)
    assert isinstance(parsed, MasterPlaylist)
    assert [(v.uri, v.bandwidth) for v in parsed.variants] == [
        ("https://edge.invalid/live/chan/low/index.m3u8", 1_500_000),
        ("https://cdn.invalid/hi.m3u8", 6_000_000),
    ]


def test_first_listed_variant_is_chosen():
    """The first variant is the one ffprobe's first video stream describes."""
    body = synth.master_playlist([("b.m3u8", 6_000_000), ("a.m3u8", 1_500_000), ("c.m3u8", 9_000_000)])
    assert choose_variant(parse_playlist(body, BASE)).endswith("/b.m3u8")


def test_i_frame_and_media_renditions_are_not_variants():
    body = (b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="audio.m3u8"\n'
            b'#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=90000,URI="iframe.m3u8"\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=3000000\nvideo.m3u8\n')
    parsed = parse_playlist(body, BASE)
    assert [v.uri.rsplit("/", 1)[1] for v in parsed.variants] == ["video.m3u8"]


def test_master_session_key_is_unmeasurable():
    body = synth.master_playlist([("v.m3u8", 1)], header_tags=('#EXT-X-SESSION-KEY:METHOD=AES-128,URI="k"',))
    with pytest.raises(HlsUnmeasurable, match="encrypted"):
        parse_playlist(body, BASE)


def test_non_http_variant_uri_is_unmeasurable():
    with pytest.raises(HlsUnmeasurable, match="URI"):
        parse_playlist(synth.master_playlist([("file:///etc/passwd", 1)]), BASE)


# --------------------------------------------------------------- segment selection

def names(segments):
    return [s.uri.rsplit("/", 1)[1] for s in segments]


def test_live_playlist_takes_the_newest_segments_covering_the_target_plus_one():
    parsed = media([(f"s{i}.ts", 6.0) for i in range(10)])
    # 6 + 6 >= 10 s, plus one segment of margin; oldest first.
    assert names(choose_segments(parsed, target_seconds=10, max_segments=16)) == ["s7.ts", "s8.ts", "s9.ts"]


def test_vod_playlist_takes_segments_from_the_start():
    parsed = media([(f"s{i}.ts", 6.0) for i in range(10)], endlist=True)
    assert names(choose_segments(parsed, target_seconds=10, max_segments=16)) == ["s0.ts", "s1.ts", "s2.ts"]


def test_selection_is_capped():
    parsed = media([(f"s{i}.ts", 1.0) for i in range(100)])
    chosen = choose_segments(parsed, target_seconds=30, max_segments=16)
    assert len(chosen) == 16
    assert names(chosen)[-1] == "s99.ts"


def test_short_playlist_returns_everything():
    parsed = media([("a.ts", 2.0), ("b.ts", 2.0)])
    assert names(choose_segments(parsed, target_seconds=10, max_segments=16)) == ["a.ts", "b.ts"]


def test_zero_durations_fall_back_to_the_cap():
    body = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n" + b"".join(b"#EXTINF:x,\ns%d.ts\n" % i for i in range(40))
    chosen = choose_segments(parse_playlist(body, BASE), target_seconds=10, max_segments=16)
    assert len(chosen) == 16


# --------------------------------------------------------------- hostile input (review H-1)
# The parser runs synchronously on the event loop, so super-linear work on a
# hostile playlist would stall all of ECM where asyncio.timeout cannot fire.

NEAR_CAP = hls_playlist.MAX_PLAYLIST_BYTES - 64


def timed(call):
    started = time.perf_counter()
    result = call()
    return result, time.perf_counter() - started


@pytest.mark.parametrize("run", ["A" * NEAR_CAP, "A," * (NEAR_CAP // 2), "-" * NEAR_CAP,
                                 "A9-" * (NEAR_CAP // 3), '",A="' * (NEAR_CAP // 5)])
def test_attribute_parsing_is_linear_on_long_runs(run):
    attributes, seconds = timed(lambda: hls_playlist._attributes(run))
    assert seconds < 1.0
    assert "BANDWIDTH" not in attributes


def test_anchored_attributes_still_parse_quoted_commas():
    value = 'BANDWIDTH=6000000,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,X-A-1=v'
    assert hls_playlist._attributes(value) == {
        "BANDWIDTH": "6000000", "CODECS": "avc1.640028,mp4a.40.2",
        "RESOLUTION": "1920x1080", "X-A-1": "v",
    }


@pytest.mark.parametrize("tag", ["#EXT-X-STREAM-INF:", "#EXT-X-KEY:", "#EXT-X-SESSION-KEY:"])
def test_near_cap_attribute_line_is_refused_quickly(tag):
    body = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n{tag}{'A' * NEAR_CAP}\nv.m3u8\n".encode()
    assert len(body) <= hls_playlist.MAX_PLAYLIST_BYTES
    started = time.perf_counter()
    with pytest.raises(HlsUnmeasurable, match="tag line"):
        parse_playlist(body, BASE)
    assert time.perf_counter() - started < 1.0


def test_any_over_cap_tag_line_is_unmeasurable():
    line = "#EXT-X-PROGRAM-DATE-TIME:" + "x" * MAX_TAG_LINE_BYTES
    body = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n{line}\n#EXTINF:6,\nseg.ts\n".encode()
    with pytest.raises(HlsUnmeasurable, match="tag line"):
        parse_playlist(body, BASE)


def test_a_tag_line_at_the_cap_is_still_parsed():
    line = "#EXT-X-STREAM-INF:BANDWIDTH=1,X-PAD=" + "p" * (MAX_TAG_LINE_BYTES - 37)
    assert len(line.encode()) <= MAX_TAG_LINE_BYTES
    parsed = parse_playlist(f"#EXTM3U\n{line}\nv.m3u8\n".encode(), BASE)
    assert parsed.variants[0].bandwidth == 1


def test_an_entry_dense_playlist_is_refused_quickly():
    """About a million one-byte URI lines took 3.8 s of event-loop time to resolve."""
    body = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n" + b"a\n" * (NEAR_CAP // 2)
    started = time.perf_counter()
    with pytest.raises(HlsUnmeasurable, match="entries"):
        parse_playlist(body, BASE)
    assert time.perf_counter() - started < 1.0


def test_a_playlist_at_the_entry_cap_is_parsed():
    body = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n" + b"#EXTINF:6,\na.ts\n" * hls_playlist.MAX_PLAYLIST_ENTRIES
    assert len(parse_playlist(body, BASE).segments) == hls_playlist.MAX_PLAYLIST_ENTRIES


def test_long_non_tag_lines_are_linear():
    """A near-cap URI line, and a near-cap run of blank-ish lines, parse in linear time."""
    uri = "a" * NEAR_CAP
    body = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\n{uri}\n".encode()
    parsed, seconds = timed(lambda: parse_playlist(body, BASE))
    assert seconds < 1.0 and len(parsed.segments) == 1
    body = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n" + b"#\n" * (NEAR_CAP // 2)
    started = time.perf_counter()
    with pytest.raises(HlsUnmeasurable):
        parse_playlist(body[: hls_playlist.MAX_PLAYLIST_BYTES], BASE)
    assert time.perf_counter() - started < 1.0
