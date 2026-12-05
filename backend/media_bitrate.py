"""Media-time bitrate of an MPEG-TS byte stream (GH-1029).

A stream probe used to report bytes received divided by wall-clock time since
the connection opened. IPTV origins flush several seconds of buffered media at
link speed when a client connects, so that figure measured the provider's
delivery burst as much as the stream (the reporter measured +6% to +90% at a
10 s sample). This module measures the stream instead: bytes divided by the
media time they carry, read from the PES timestamps in the bytes themselves.
How fast the bytes arrived cannot move the result.

Definitions (bits per second, over the same media span):

``video_bps``
    Video elementary-stream bytes (PES payloads of the first video PID, the
    same bytes ffprobe ``-show_packets`` reports as packet ``size``) divided by
    the video DTS span.
``total_bps``
    Every MPEG-TS byte (all PIDs, TS and PES headers, PSI and null packets),
    the bytes a client must download to play that media, divided by the same
    span.

The span is measured on the first video PID's DTS (PTS when a PES carries no
DTS), unwrapped across the 33-bit rollover. A backward step or a forward step
of more than one second is a discontinuity: the bytes and time across it are
excluded and measurement continues in a new segment. Within each segment the
span is cut to whole GOPs (first to last random-access point) when those cover
at least half of it, so one large keyframe at either edge does not skew a
short sample; if the aligned spans then fall below the caller's media floor
(a long GOP), the unaligned spans are used instead.

Limitations: MPEG-TS only (an HLS playlist, MP4 or FLV body yields no
estimate); one sample is one window of a VBR stream, not a long-run average;
the video PID is the first PES with a video stream id (0xE0-0xEF); PES
payload bytes are counted per TS packet, so a damaged packet costs at most its
own payload. Pure computation, no I/O; the caller bounds how many bytes it
feeds.
"""

from __future__ import annotations

from dataclasses import dataclass

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
PTS_CLOCK_HZ = 90_000
PTS_WRAP = 1 << 33
# A forward DTS step above this, or any backward step, splits a segment.
DISCONTINUITY_TICKS = PTS_CLOCK_HZ
# Playback time (bead q8gcm, GH-1056 review L1): a forward step up to this
# long is one frame held on screen until the next is due, so video under
# 1 fps still covers time. A longer forward step, or any backward one, is a
# discontinuity and covers none. Bitrate segments still split at
# DISCONTINUITY_TICKS; this only feeds the stall check.
PLAYBACK_HOLD_TICKS = 10 * PTS_CLOCK_HZ
# Give up (no estimate) once timestamps fragment into more segments than this:
# such a sample has no trustworthy media clock, and the bound keeps memory flat.
MAX_TIMESTAMP_SEGMENTS = 256
# Bytes needed to confirm sync: three packet starts in a row.
_SYNC_PROBE_BYTES = 2 * TS_PACKET_SIZE + 1


@dataclass(frozen=True)
class MediaBitrate:
    """A media-time measurement; see the module docstring for the definitions."""

    video_bps: int
    total_bps: int
    media_seconds: float
    segments: int
    keyframe_aligned: bool


@dataclass(frozen=True)
class BitrateSample:
    """What one probe's bitrate sample measured. Any field may be None.

    ``video_bps`` and ``total_bps`` are media-time bitrates (``MediaBitrate``)
    and are None when the sample carried no usable MPEG-TS timestamps.
    ``download_throughput_bps`` is bytes received divided by the wall-clock
    seconds from first byte to end of sample: delivery rate, including any
    connect burst, and not a property of the stream. ``media_seconds`` is the
    media span the bitrates were measured over.

    GH-1056: ``short_media`` is True when the bytes carried MPEG-TS video
    timestamps but less media than the measurement floor, so the stream was
    timed and found too short to measure; ffprobe's metadata bitrate reads the
    same short burst and must not stand in for a measurement. ``stalled`` is
    True when, during the sample, no bytes arrived for a while and a player
    would have had nothing left to show (rule in ``stream_prober``).
    ``burst`` is True when media arrived far faster than real time at some
    point (``BURST_REALTIME_FACTOR``): ffprobe's metadata read a burst.
    ``slow`` is True when, by the end of the sample, the video received
    covered under half the wall seconds since the first video data (bead
    q8gcm): not a stall, but a short sample from such a provider stores no
    bitrate either.
    """

    video_bps: int | None = None
    total_bps: int | None = None
    download_throughput_bps: int | None = None
    media_seconds: float | None = None
    short_media: bool = False
    stalled: bool = False
    burst: bool = False
    slow: bool = False


@dataclass
class _Point:
    """A video PES start: its unwrapped timestamp and the byte counts before it."""

    ticks: int
    video_bytes: int
    total_bytes: int


@dataclass
class _Segment:
    first: _Point
    last: _Point
    first_key: _Point | None = None
    last_key: _Point | None = None

    def add(self, point: _Point, key: bool) -> None:
        self.last = point
        if key:
            if self.first_key is None:
                self.first_key = point
            self.last_key = point

    @property
    def seconds(self) -> float:
        return (self.last.ticks - self.first.ticks) / PTS_CLOCK_HZ

    def window(self, *, align: bool = True) -> tuple[_Point, _Point, bool]:
        """The measured range: whole GOPs when they cover at least half the segment."""
        if align and self.first_key is not None and self.last_key is not None:
            key_ticks = self.last_key.ticks - self.first_key.ticks
            if key_ticks > 0 and 2 * key_ticks >= self.last.ticks - self.first.ticks:
                return self.first_key, self.last_key, True
        return self.first, self.last, False


def _decode_timestamp(field: bytes) -> int:
    return (
        ((field[0] >> 1) & 0x07) << 30
        | field[1] << 22
        | (field[2] >> 1) << 15
        | field[3] << 7
        | field[4] >> 1
    )


class TsMediaBitrateEstimator:
    """Incrementally measure media-time bitrate from MPEG-TS bytes.

    Feed chunks of any size with :meth:`feed`; read :attr:`media_seconds` to
    decide when enough media has arrived; call :meth:`result`.
    """

    def __init__(self) -> None:
        self._pending = bytearray()
        self._synced = False
        self._total_bytes = 0
        self._video_bytes = 0
        self._video_pid: int | None = None
        # Review (bead q8gcm): video PES on PIDs other than the measured one,
        # e.g. after a PMT change or a restreamer's remux. Counted as video
        # activity only; never timed or measured.
        self._other_video_pids: set[int] = set()
        self._other_video_bytes = 0
        self._last_raw: int | None = None
        self._wrap_offset = 0
        self._segments: list[_Segment] = []
        self._overflowed = False
        self._seconds_before_current = 0.0
        self._last_ticks: int | None = None
        self._playback_ticks = 0
        self._last_step_ticks = 0

    @property
    def media_seconds(self) -> float:
        """Video media time seen so far, summed over segments."""
        if not self._segments:
            return 0.0
        return self._seconds_before_current + self._segments[-1].seconds

    @property
    def window_seconds(self) -> float:
        """The aligned span so far: whole GOPs per segment where they cover
        at least half of it (see ``_Segment.window``), else the segment's
        whole span. ``result`` measures this span unless it falls below the
        caller's media floor, when it measures the unaligned span instead. Below
        ``media_seconds`` when the stream was joined mid-GOP: the partial
        GOPs at either edge are not measured. A sample that wants N seconds
        of whole GOPs reads until this reaches N (bead 0m06f.6.4).
        """
        ticks = 0
        for segment in self._segments:
            start, stop, _ = segment.window()
            ticks += max(0, stop.ticks - start.ticks)
        return ticks / PTS_CLOCK_HZ

    @property
    def playback_seconds(self) -> float:
        """Seconds of video a player could show from what has arrived.

        The forward steps between successive video timestamps, each up to
        ``PLAYBACK_HOLD_TICKS``, plus the last step again for the frame on
        screen. Unlike ``media_seconds`` it does not stop at 1 s frame gaps,
        so it stays meaningful for video under 1 fps. 0.0 until two video
        timestamps have arrived (one frame says nothing about how long it is
        shown).
        """
        if not self._last_step_ticks:
            return 0.0
        return (self._playback_ticks + self._last_step_ticks) / PTS_CLOCK_HZ

    @property
    def video_bytes(self) -> int:
        """Video elementary-stream payload bytes seen so far (first video PID only).

        Null packets, PSI and audio do not move it, so the stall check can
        tell video still arriving from a connection kept alive without it.
        """
        return self._video_bytes

    @property
    def video_activity_bytes(self) -> int:
        """Video PES payload bytes seen on any PID (stream ids 0xE0-0xEF).

        ``video_bytes`` plus video on PIDs other than the measured one, so
        video that moved to a new PID mid-stream still counts as arriving.
        """
        return self._video_bytes + self._other_video_bytes

    @property
    def video_pid_changed(self) -> bool:
        """True once video PES appeared on a PID other than the measured one.

        The measured PID's timestamps then stop advancing, so
        ``playback_seconds`` no longer says how much video arrived.
        """
        return bool(self._other_video_pids)

    @property
    def segment_count(self) -> int:
        return len(self._segments)

    @property
    def timed(self) -> bool:
        """True once video timestamps were seen and the media clock is still trusted.

        False before the first video timestamp, and after timestamps
        fragmented past ``MAX_TIMESTAMP_SEGMENTS`` (``media_seconds`` stops
        advancing then, so it no longer says how much media arrived).
        """
        return bool(self._segments) and not self._overflowed

    def feed(self, data: bytes) -> None:
        if self._overflowed or not data:
            return
        self._pending += data
        buffer = self._pending
        offset = 0
        end = len(buffer)
        while True:
            if not self._synced:
                found = self._find_sync(buffer, offset)
                if found is None:
                    # Keep only the tail that could still begin a sync run.
                    offset = max(offset, end - _SYNC_PROBE_BYTES + 1)
                    break
                offset = found
                self._synced = True
            if end - offset < TS_PACKET_SIZE:
                break
            if buffer[offset] != TS_SYNC_BYTE:
                self._synced = False
                offset += 1
                continue
            self._packet(buffer, offset)
            offset += TS_PACKET_SIZE
        del buffer[:offset]

    @staticmethod
    def _find_sync(buffer: bytearray, start: int) -> int | None:
        limit = len(buffer) - _SYNC_PROBE_BYTES
        position = buffer.find(TS_SYNC_BYTE, start)
        while 0 <= position <= limit:
            if (buffer[position + TS_PACKET_SIZE] == TS_SYNC_BYTE
                    and buffer[position + 2 * TS_PACKET_SIZE] == TS_SYNC_BYTE):
                return position
            position = buffer.find(TS_SYNC_BYTE, position + 1)
        return None

    def _packet(self, buffer: bytearray, offset: int) -> None:
        total_before = self._total_bytes
        self._total_bytes += TS_PACKET_SIZE
        flags = buffer[offset + 1]
        pid = ((flags & 0x1F) << 8) | buffer[offset + 2]
        if self._video_pid is not None and pid != self._video_pid:
            self._other_packet(buffer, offset, pid, flags)
            return
        unit_start = bool(flags & 0x40)
        if self._video_pid is None and not unit_start:
            return
        control = (buffer[offset + 3] >> 4) & 0x03
        if not control & 0x01:
            return  # adaptation field only, no payload
        payload_start = offset + 4
        random_access = False
        if control & 0x02:
            adaptation_length = buffer[offset + 4]
            if adaptation_length > 0:
                random_access = bool(buffer[offset + 5] & 0x40)
            payload_start += 1 + adaptation_length
        payload_end = offset + TS_PACKET_SIZE
        if payload_start >= payload_end:
            return
        if not unit_start:
            self._video_bytes += payload_end - payload_start
            return
        payload = bytes(buffer[payload_start:payload_end])
        if len(payload) < 9 or payload[:3] != b"\x00\x00\x01":
            if pid == self._video_pid:
                self._video_bytes += len(payload)
            return
        stream_id = payload[3]
        if self._video_pid is None:
            if not 0xE0 <= stream_id <= 0xEF:
                return
            self._video_pid = pid
        header_length = 9 + payload[8]
        timestamp = None
        if len(payload) >= header_length:
            pts_dts = payload[7] >> 6
            if pts_dts == 0x3 and header_length >= 19:
                timestamp = _decode_timestamp(payload[14:19])
            elif pts_dts == 0x2 and header_length >= 14:
                timestamp = _decode_timestamp(payload[9:14])
        if timestamp is not None:
            self._record(timestamp, total_before, random_access)
        self._video_bytes += max(0, len(payload) - header_length)

    def _other_packet(self, buffer: bytearray, offset: int, pid: int, flags: int) -> None:
        """Count video PES payload on a PID that is not the measured video PID."""
        unit_start = bool(flags & 0x40)
        if not unit_start and pid not in self._other_video_pids:
            return
        control = (buffer[offset + 3] >> 4) & 0x03
        if not control & 0x01:
            return
        payload_start = offset + 4
        if control & 0x02:
            payload_start += 1 + buffer[offset + 4]
        payload_end = offset + TS_PACKET_SIZE
        if payload_start >= payload_end:
            return
        if unit_start:
            if (
                payload_end - payload_start >= 4
                and buffer[payload_start:payload_start + 3] == b"\x00\x00\x01"
                and 0xE0 <= buffer[payload_start + 3] <= 0xEF
            ):
                self._other_video_pids.add(pid)
            else:
                self._other_video_pids.discard(pid)
                return
        self._other_video_bytes += payload_end - payload_start

    def _record(self, raw: int, total_before: int, key: bool) -> None:
        if self._overflowed:
            return
        if self._last_raw is not None and raw - self._last_raw < -PTS_WRAP // 2:
            self._wrap_offset += PTS_WRAP
        elif self._last_raw is not None and raw - self._last_raw > PTS_WRAP // 2:
            self._wrap_offset -= PTS_WRAP  # a late packet from before a wrap
        self._last_raw = raw
        point = _Point(raw + self._wrap_offset, self._video_bytes, total_before)
        if self._last_ticks is not None:
            held = point.ticks - self._last_ticks
            if 0 < held <= PLAYBACK_HOLD_TICKS:
                self._playback_ticks += held
                self._last_step_ticks = held
        self._last_ticks = point.ticks
        current = self._segments[-1] if self._segments else None
        if current is not None:
            step = point.ticks - current.last.ticks
            if 0 <= step <= DISCONTINUITY_TICKS:
                current.add(point, key)
                return
            self._seconds_before_current += current.seconds
        if len(self._segments) >= MAX_TIMESTAMP_SEGMENTS:
            self._overflowed = True
            self._segments.append(_Segment(point, point))  # counted, never measured
            return
        segment = _Segment(point, point)
        segment.add(point, key)
        self._segments.append(segment)

    def result(self, *, min_media_seconds: float) -> MediaBitrate | None:
        """The measurement, or None when it covers less than ``min_media_seconds``.

        GOP alignment is preferred, but only when the aligned spans still
        clear ``min_media_seconds``: a long GOP can cut 8.5 s of media to a
        4.5 s aligned span, and then the unaligned spans are used instead
        (review P-1).
        """
        if self._overflowed or not self._segments:
            return None
        for align in (True, False):
            measured = self._measure(align=align)
            if measured is not None and measured.media_seconds >= min_media_seconds:
                return measured
        return None

    def _measure(self, *, align: bool) -> MediaBitrate | None:
        ticks = video = total = 0
        aligned_all = True
        used = 0
        for segment in self._segments:
            start, stop, aligned = segment.window(align=align)
            span = stop.ticks - start.ticks
            if span <= 0:
                continue
            ticks += span
            video += stop.video_bytes - start.video_bytes
            total += stop.total_bytes - start.total_bytes
            aligned_all = aligned_all and aligned
            used += 1
        seconds = ticks / PTS_CLOCK_HZ
        if used == 0 or video <= 0:
            return None
        return MediaBitrate(
            video_bps=int(video * 8 / seconds),
            total_bps=int(total * 8 / seconds),
            media_seconds=seconds,
            segments=used,
            keyframe_aligned=aligned_all,
        )
