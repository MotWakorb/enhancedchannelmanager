"""HLS playlist parsing for segment-sampled media bitrate (bead 0m06f.6.8).

An HLS stream URL serves a text playlist, so the probe's bitrate sample of
that URL carries no MPEG-TS timestamps and the stream used to keep ffprobe's
declared peak (``BANDWIDTH``). The prober now reads the playlist, follows at
most one master-to-media hop, fetches a bounded run of segments one at a time
and feeds them to the same media-time estimator TS streams use
(``media_bitrate.TsMediaBitrateEstimator``). This module is the pure part:
parse, resolve and choose. It does no I/O.

Rules:

* Only a playlist whose first non-blank line is ``#EXTM3U`` is parsed.
* URIs are resolved against the URL the playlist was actually served from
  (after redirects). Every resolved URI must be ``http`` or ``https`` with a
  host, or the playlist is not measured: no other scheme is ever handed to
  the fetcher, which also validates every request (SSRF policy, pinned DNS,
  bounded redirects) exactly as it does for the stream URL itself.
* Master playlists: the FIRST listed ``#EXT-X-STREAM-INF`` variant is
  chosen. ffprobe's first video stream, which supplies the probe's
  resolution, codec and Low Bitrate classification, describes that same
  variant, so the measured rate and the stored resolution belong to one
  rendition. ``#EXT-X-MEDIA`` renditions and I-frame playlists are ignored.
* Not measured (the probe keeps the declared peak): encrypted playlists
  (``#EXT-X-KEY`` or ``#EXT-X-SESSION-KEY`` with a method other than NONE;
  keys are never fetched), fMP4/CMAF (``#EXT-X-MAP``) and byte-range
  segments (``#EXT-X-BYTERANGE``), a playlist mixing variants and segments,
  one with no segments, a media playlist without ``#EXT-X-TARGETDURATION``
  (an IPTV channel list also starts ``#EXTM3U``, and its entries are other
  live streams), anything not UTF-8, a tag line over ``MAX_TAG_LINE_BYTES``
  and more than ``MAX_PLAYLIST_ENTRIES`` entries. Parsing runs on the event
  loop, so every step is linear and bounded (review H-1).
* ``#EXTINF`` durations choose how many segments to fetch, never the
  bitrate. The bitrate is always bytes over the video DTS span the segment
  bytes carry, so "measured" keeps one meaning for TS and HLS. EXTINF values
  are declared and often rounded, and give no video elementary-stream size.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

# The relay that serves ffprobe already caps a playlist at this size.
from security.stream_outbound import _MAX_HLS_MANIFEST_BYTES

MAX_PLAYLIST_BYTES = _MAX_HLS_MANIFEST_BYTES
# A segment sample never spans more than this many segments ...
MAX_SAMPLE_SEGMENTS = 16
# ... or more than this many segment bytes (about 54 Mbps over 10 s). The
# probe's wall-clock deadline normally stops it first; this bounds a fast link.
MAX_SAMPLE_BYTES = 64 * 1024 * 1024
# A tag line longer than this makes the playlist unmeasurable before any
# attribute parsing. Real tag lines are well under 1 KiB (review H-1).
MAX_TAG_LINE_BYTES = 8 * 1024
# More variants plus segments than this makes the playlist unmeasurable.
# Parsing is synchronous, and a 2 MiB playlist of one-byte URI lines (about a
# million entries) took 3.8 s to resolve. 20,000 covers an 11-hour VOD
# playlist of 2-second segments.
MAX_PLAYLIST_ENTRIES = 20_000

# Review H-1: the lookbehind stops a match starting inside a run of name
# characters. Unanchored, findall retried at every position of a long
# [A-Z0-9-] run with no '=', which is quadratic (20k chars ~1 s, 2 MiB ~hours)
# and runs on the event loop. Anchored, each run is scanned once.
_ATTRIBUTE_RE = re.compile(r'(?<![A-Z0-9-])([A-Z0-9-]+)=("[^"]*"|[^",]*)')


class HlsUnmeasurable(ValueError):
    """The playlist cannot be sampled. ``reason`` is fixed text, never a URI."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Variant:
    uri: str
    bandwidth: int | None


@dataclass(frozen=True)
class MasterPlaylist:
    variants: tuple[Variant, ...]


@dataclass(frozen=True)
class Segment:
    uri: str
    duration: float


@dataclass(frozen=True)
class MediaPlaylist:
    segments: tuple[Segment, ...]
    endlist: bool


def is_playlist(head: bytes) -> bool:
    """True when ``head`` starts like an HLS playlist (BOM and blank lines allowed)."""
    return head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"#EXTM3U")


def _attributes(value: str) -> dict[str, str]:
    return {key: raw.strip('"') for key, raw in _ATTRIBUTE_RE.findall(value)}


def _resolve(base_url: str, uri: str) -> str:
    resolved = urljoin(base_url, uri)
    parts = urlsplit(resolved)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise HlsUnmeasurable("HLS playlist names a URI that is not http(s)")
    return resolved


def _duration(value: str) -> float:
    try:
        seconds = float(value.split(",", 1)[0])
    except ValueError:
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def parse_playlist(body: bytes, base_url: str) -> MasterPlaylist | MediaPlaylist:
    """Parse a master or media playlist served from ``base_url``."""
    if not is_playlist(body):
        raise HlsUnmeasurable("Not an HLS playlist")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HlsUnmeasurable("HLS playlist is not UTF-8") from exc

    variants: list[Variant] = []
    segments: list[Segment] = []
    endlist = False
    target_duration = False
    pending_variant: dict[str, str] | None = None
    pending_duration: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if len(line) > MAX_TAG_LINE_BYTES or len(line.encode()) > MAX_TAG_LINE_BYTES:
                raise HlsUnmeasurable("HLS playlist has an over-long tag line")
            tag, _, value = line.partition(":")
            if tag in ("#EXT-X-KEY", "#EXT-X-SESSION-KEY"):
                if _attributes(value).get("METHOD", "NONE").upper() != "NONE":
                    raise HlsUnmeasurable("HLS playlist is encrypted")
            elif tag == "#EXT-X-MAP":
                raise HlsUnmeasurable("HLS playlist uses fMP4/CMAF segments")
            elif tag == "#EXT-X-BYTERANGE":
                raise HlsUnmeasurable("HLS playlist uses byte-range segments")
            elif tag == "#EXT-X-STREAM-INF":
                pending_variant = _attributes(value)
            elif tag == "#EXTINF":
                pending_duration = _duration(value)
            elif tag == "#EXT-X-ENDLIST":
                endlist = True
            elif tag == "#EXT-X-TARGETDURATION":
                target_duration = True
            continue
        if len(variants) + len(segments) >= MAX_PLAYLIST_ENTRIES:
            raise HlsUnmeasurable("HLS playlist has too many entries")
        if pending_variant is not None:
            bandwidth = pending_variant.get("BANDWIDTH", "")
            variants.append(Variant(_resolve(base_url, line),
                                    int(bandwidth) if bandwidth.isdigit() else None))
            pending_variant = None
        else:
            segments.append(Segment(_resolve(base_url, line), pending_duration or 0.0))
            pending_duration = None

    if variants and segments:
        raise HlsUnmeasurable("HLS playlist mixes variants and segments")
    if variants:
        return MasterPlaylist(tuple(variants))
    if not segments:
        raise HlsUnmeasurable("HLS playlist lists no segments")
    if not target_duration:
        # Required in every media playlist (RFC 8216 4.3.3.1). An IPTV channel
        # list also starts #EXTM3U, and its entries are other live streams.
        raise HlsUnmeasurable("HLS media playlist has no EXT-X-TARGETDURATION")
    return MediaPlaylist(tuple(segments), endlist)


def choose_variant(master: MasterPlaylist) -> str:
    """The first listed variant (see the module docstring for why)."""
    return master.variants[0].uri


def choose_segments(media: MediaPlaylist, *, target_seconds: float, max_segments: int) -> list[Segment]:
    """Contiguous segments covering ``target_seconds`` plus one, at most ``max_segments``.

    A live playlist (no ``#EXT-X-ENDLIST``) is sampled at its newest end,
    because its oldest segments are the next to expire from the window; a VOD
    playlist from its start. Returned in playlist (media) order.
    """
    ordered = list(media.segments) if media.endlist else list(reversed(media.segments))
    chosen: list[Segment] = []
    covered = 0.0
    for segment in ordered:
        if len(chosen) >= max_segments:
            break
        chosen.append(segment)
        if covered >= target_seconds:
            break  # this was the one segment of margin
        covered += segment.duration
    return chosen if media.endlist else list(reversed(chosen))
