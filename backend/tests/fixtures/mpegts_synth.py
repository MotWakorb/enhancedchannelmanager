"""Deterministic MPEG-TS synthesizer for the GH-1029 bitrate fixtures.

Why synthesized: the reporter's captures were not attached, ffmpeg is not
available to the test suite, and tests must never contact a provider. This
module writes real MPEG-TS framing (188-byte packets, PES headers with 33-bit
PTS/DTS, adaptation-field stuffing and random-access flags, PAT/PMT and null
packets) around zero-filled elementary-stream payloads whose sizes follow a
per-profile VBR model. The bytes are what a demuxer sees; only the codec
payload is fake, and the bitrate estimator never decodes it.

Ground truth is computed from the frame table with the issue's methodology
(``compare_bitrate.py`` ``analyze``/``run_truth``): elementary-stream bytes
over the unwrapped, discontinuity-segmented video DTS span, and the min/max of
rolling 10-second windows across a long capture.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, replace
from pathlib import Path

TS_PACKET = 188
CLOCK_HZ = 90_000
PTS_WRAP = 1 << 33
PAT_PID = 0x0000
PMT_PID = 0x1000
VIDEO_PID = 0x0100
AUDIO_PID = 0x0101
NULL_PID = 0x1FFF
VIDEO_STREAM_ID = 0xE0
AUDIO_STREAM_ID = 0xC0
AUDIO_FRAME_TICKS = 1920  # 1024 samples at 48 kHz


@dataclass(frozen=True)
class Frame:
    kind: str  # "video" or "audio"
    dts: int  # unwrapped 90 kHz ticks
    size: int  # elementary-stream bytes (what ffprobe -show_packets calls size)
    key: bool = False
    timestamp: bool = True  # False writes a PES header with no PTS/DTS


@dataclass(frozen=True)
class Profile:
    """A synthetic stream modelled on one row of the GH-1029 measurement table."""

    name: str
    video_bps: float  # long-run mean video ES bitrate
    fps: float = 30000 / 1001
    gop_seconds: float = 2.0
    audio_bps: int = 128_000
    vbr_swing: float = 0.0  # relative amplitude of slow VBR modulation
    vbr_period_s: float = 23.0
    scene_jitter: float = 0.0  # relative amplitude of per-GOP random variation
    start_dts: int = 900_000
    seed: int = 1029


MEASUREMENTS_PATH = Path(__file__).with_name("gh1029_bitrate_measurements.json")
# Mean of a sine over a 10 s window with a 23 s period, relative to its peak.
_WINDOW_ATTENUATION = math.sin(math.pi * 10 / 23) / (math.pi * 10 / 23)


def load_measurements() -> dict[str, dict]:
    rows = json.loads(MEASUREMENTS_PATH.read_text())["streams"]
    return {row["id"]: row for row in rows}


def profile_from_measurement(row: dict) -> Profile:
    """A synthetic stream whose long-run rate and 10 s VBR range follow one reporter row."""
    truth = row["truth_mbps"] * 1e6
    swing = (row["window_hi_mbps"] - row["window_lo_mbps"]) * 1e6 / 2 / truth / _WINDOW_ATTENUATION
    return Profile(
        name=row["id"], video_bps=truth - 128_000, vbr_swing=min(swing, 0.6),
        scene_jitter=0.15, seed=sum(map(ord, row["id"])),
    )


def frames_for(profile: Profile, duration_s: float) -> list[Frame]:
    """Video and audio frames in DTS order for ``duration_s`` of media."""
    rng = random.Random(profile.seed)
    frame_ticks = CLOCK_HZ / profile.fps
    gop_frames = max(1, round(profile.gop_seconds * profile.fps))
    count = int(duration_s * profile.fps)
    # Relative frame weights: I = 6, P = 1. Normalised per GOP so the long-run
    # mean equals video_bps before modulation.
    gop_weight = 6 + (gop_frames - 1)
    bytes_per_gop = profile.video_bps / 8 * gop_frames / profile.fps
    video: list[Frame] = []
    gop_factor = 1.0
    for index in range(count):
        position = index % gop_frames
        if position == 0:
            gop_factor = 1.0 + profile.scene_jitter * (2 * rng.random() - 1)
        t = index / profile.fps
        slow = 1.0 + profile.vbr_swing * math.sin(2 * math.pi * t / profile.vbr_period_s)
        weight = 6 if position == 0 else 1
        size = max(64, int(bytes_per_gop * weight / gop_weight * slow * gop_factor))
        video.append(Frame("video", profile.start_dts + round(index * frame_ticks), size, key=position == 0))
    audio: list[Frame] = []
    if profile.audio_bps:
        audio_size = max(16, round(profile.audio_bps / 8 * AUDIO_FRAME_TICKS / CLOCK_HZ))
        ticks = 0
        while ticks < duration_s * CLOCK_HZ:
            audio.append(Frame("audio", profile.start_dts + ticks, audio_size))
            ticks += AUDIO_FRAME_TICKS
    return sorted(video + audio, key=lambda f: (f.dts, f.kind != "video"))


def shift_after(frames: list[Frame], dts_at_or_after: int, delta: int) -> list[Frame]:
    """A timestamp discontinuity: every frame from ``dts_at_or_after`` jumps by ``delta``."""
    return [replace(f, dts=f.dts + delta) if f.dts >= dts_at_or_after else f for f in frames]


def strip_timestamps(frames: list[Frame], every: int = 1) -> list[Frame]:
    """Drop PTS/DTS from every ``every``-th video PES (1 = all of them)."""
    out, seen = [], 0
    for frame in frames:
        if frame.kind == "video":
            if seen % every == 0:
                frame = replace(frame, timestamp=False)
            seen += 1
        out.append(frame)
    return out


# --------------------------------------------------------------- muxing

def _timestamp_bytes(prefix: int, ts: int) -> bytes:
    ts %= PTS_WRAP
    return bytes((
        (prefix << 4) | (((ts >> 30) & 0x07) << 1) | 1,
        (ts >> 22) & 0xFF,
        (((ts >> 15) & 0x7F) << 1) | 1,
        (ts >> 7) & 0xFF,
        ((ts & 0x7F) << 1) | 1,
    ))


def _pes(frame: Frame) -> bytes:
    stream_id = VIDEO_STREAM_ID if frame.kind == "video" else AUDIO_STREAM_ID
    if not frame.timestamp:
        flags, header = 0x00, b""
    elif frame.kind == "video":
        # PTS one frame after DTS, as with B-frame reordering.
        flags = 0xC0
        header = _timestamp_bytes(0x3, frame.dts + 3003) + _timestamp_bytes(0x1, frame.dts)
    else:
        flags, header = 0x80, _timestamp_bytes(0x2, frame.dts)
    optional = bytes((0x80, flags, len(header))) + header
    body = optional + bytes(frame.size)
    length = 0 if frame.kind == "video" else len(body)
    if length > 0xFFFF:
        length = 0
    return b"\x00\x00\x01" + bytes((stream_id,)) + length.to_bytes(2, "big") + body


class _Muxer:
    def __init__(self) -> None:
        self.out = bytearray()
        self.cc: dict[int, int] = {}

    def _header(self, pid: int, pusi: bool, afc: int) -> bytes:
        cc = self.cc.get(pid, 0)
        self.cc[pid] = (cc + 1) & 0x0F
        return bytes((0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, (afc << 4) | cc))

    def psi(self, pid: int) -> None:
        self.out += self._header(pid, True, 1) + b"\x00" + b"\xff" * 183

    def null(self) -> None:
        self.out += bytes((0x47, NULL_PID >> 8, NULL_PID & 0xFF, 0x10)) + b"\xff" * 184

    def pes(self, pid: int, data: bytes, random_access: bool) -> None:
        first = True
        offset = 0
        while offset < len(data):
            remaining = len(data) - offset
            adaptation = b""
            if first and random_access:
                adaptation = b"\x01\x40"  # length 1, random_access_indicator
            room = 184 - len(adaptation)
            if remaining < room:
                stuffing = room - remaining
                if adaptation:
                    adaptation = bytes((1 + stuffing, 0x40)) + b"\xff" * stuffing
                elif stuffing == 1:
                    adaptation = b"\x00"
                else:
                    adaptation = bytes((stuffing - 1, 0x00)) + b"\xff" * (stuffing - 2)
                room = remaining
            afc = 3 if adaptation else 1
            chunk = data[offset:offset + room]
            self.out += self._header(pid, first, afc) + adaptation + chunk
            offset += len(chunk)
            first = False


@dataclass(frozen=True)
class Muxed:
    data: bytes
    positions: list[int]  # byte offset of each frame's first TS packet, in frame order


def mux(frames: list[Frame], *, psi_every: int = 40, null_every: int = 0) -> Muxed:
    """Write ``frames`` as MPEG-TS; PAT/PMT every ``psi_every`` packets."""
    muxer = _Muxer()
    muxer.psi(PAT_PID)
    muxer.psi(PMT_PID)
    positions = []
    next_psi = psi_every * TS_PACKET
    next_null = null_every * TS_PACKET if null_every else None
    for frame in frames:
        if len(muxer.out) >= next_psi:
            muxer.psi(PAT_PID)
            muxer.psi(PMT_PID)
            next_psi = len(muxer.out) + psi_every * TS_PACKET
        if next_null is not None and len(muxer.out) >= next_null:
            muxer.null()
            next_null = len(muxer.out) + null_every * TS_PACKET
        positions.append(len(muxer.out))
        pid = VIDEO_PID if frame.kind == "video" else AUDIO_PID
        muxer.pes(pid, _pes(frame), random_access=frame.key)
    return Muxed(bytes(muxer.out), positions)


# --------------------------------------------------------------- HLS (bead 0m06f.6.8)

def split_segments(frames: list[Frame], segment_seconds: float) -> list[list[Frame]]:
    """Cut ``frames`` into HLS segments at video keyframes, as a packager does.

    A segment closes at the first keyframe at or after each
    ``segment_seconds`` boundary; audio follows the video cut by DTS.
    """
    video = [f for f in frames if f.kind == "video"]
    if not video:
        return [list(frames)]
    start = video[0].dts
    step = round(segment_seconds * CLOCK_HZ)
    cuts = []
    boundary = start + step
    for frame in video:
        if frame.key and frame.dts >= boundary:
            cuts.append(frame.dts)
            while boundary <= frame.dts:
                boundary += step
    segments: list[list[Frame]] = [[] for _ in range(len(cuts) + 1)]
    for frame in frames:
        index = sum(1 for cut in cuts if frame.dts >= cut)
        segments[index].append(frame)
    return [segment for segment in segments if segment]


def hls_segments(frames: list[Frame], segment_seconds: float) -> list[tuple[bytes, float]]:
    """Each segment muxed on its own (PAT/PMT first) with its EXTINF duration."""
    groups = split_segments(frames, segment_seconds)
    starts = [min(f.dts for f in group if f.kind == "video") for group in groups]
    video = [f for f in frames if f.kind == "video"]
    frame_ticks = (video[-1].dts - video[0].dts) / max(1, len(video) - 1)
    ends = starts[1:] + [video[-1].dts + frame_ticks]
    return [
        (mux(group).data, (end - begin) / CLOCK_HZ)
        for group, begin, end in zip(groups, starts, ends)
    ]


def media_playlist(
    entries: list[tuple[str, float]], *, endlist: bool = False,
    header_tags: tuple[str, ...] = (), media_sequence: int = 0,
) -> bytes:
    """A media playlist: ``entries`` are (URI line, EXTINF seconds)."""
    target = max((math.ceil(duration) for _, duration in entries), default=1)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}",
             f"#EXT-X-MEDIA-SEQUENCE:{media_sequence}", *header_tags]
    for uri, duration in entries:
        lines += [f"#EXTINF:{duration:.3f},", uri]
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode()


def master_playlist(variants: list[tuple[str, int]], *, header_tags: tuple[str, ...] = ()) -> bytes:
    """A master playlist: ``variants`` are (URI line, BANDWIDTH)."""
    lines = ["#EXTM3U", *header_tags]
    for uri, bandwidth in variants:
        lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CODECS="avc1.640028,mp4a.40.2"', uri]
    return ("\n".join(lines) + "\n").encode()


# --------------------------------------------------------------- ground truth

def _segments(video: list[Frame]) -> list[tuple[int, int]]:
    """Index ranges [s, e) with no backward or >1 s DTS jump (issue's segment_video)."""
    segments, start = [], 0
    for i in range(1, len(video)):
        delta = video[i].dts - video[i - 1].dts
        if delta < 0 or delta > CLOCK_HZ:
            segments.append((start, i))
            start = i
    segments.append((start, len(video)))
    return segments


def media_time_bitrate(frames: list[Frame], kind: str | None = None) -> float:
    """ES bytes over the segmented video DTS span (issue's truth_total / truth_video)."""
    video = [f for f in frames if f.kind == "video"]
    span = sum((video[e - 1].dts - video[s].dts) / CLOCK_HZ for s, e in _segments(video))
    size = sum(f.size for f in frames if kind is None or f.kind == kind)
    return size * 8 / span


def rolling_window_range(frames: list[Frame], window_s: int = 10, kind: str | None = None) -> tuple[float, float]:
    """Min and max bitrate over rolling ``window_s`` windows, 1 s step (issue's roll_*_10s)."""
    start = min(f.dts for f in frames)
    seconds = int((max(f.dts for f in frames) - start) / CLOCK_HZ)
    buckets = [0] * (seconds + 1)
    for f in frames:
        if kind is None or f.kind == kind:
            buckets[int((f.dts - start) / CLOCK_HZ)] += f.size
    values = [sum(buckets[i:i + window_s]) * 8 / window_s for i in range(seconds - window_s + 1)]
    return min(values), max(values)


def media_seconds(frames: list[Frame]) -> float:
    video = [f for f in frames if f.kind == "video"]
    return sum((video[e - 1].dts - video[s].dts) / CLOCK_HZ for s, e in _segments(video))
