"""GH-1056: a stream that stalls after its connect burst, and a burst too short to measure.

0.18.2-0139 (GH-1029) made the probe's bitrate media time, so a burst no
longer inflates a measured stream. Two gaps remained, both covered here:

* Stall: a provider that sends a burst and then nothing still probed
  ``success``. The bitrate sample now flags a stall when, for at least
  ``STALL_SILENCE_SECONDS``, no bytes arrived and a player started at the
  first video data would have had nothing left to show (bead q8gcm: silence,
  not throughput, so slow delivery and a busy ECM host are not stalls).
* Short burst: when the sample carried MPEG-TS timestamps but less than
  ``MIN_BITRATE_MEDIA_SECONDS`` of media, ffprobe's metadata bitrate (which
  reads the same burst) used to be stored and ranked. It is no longer stored.

Fixtures only: synthesized MPEG-TS (``tests/fixtures/mpegts_synth.py``) on a
fake arrival schedule and a fake clock. Nothing contacts a network.
"""

import asyncio
import bisect
import random
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from config import DispatcharrSettings
from media_bitrate import BitrateSample
from models import StreamStats
from stream_prober import (
    BURST_MIN_MEDIA_SECONDS,
    BURST_REALTIME_FACTOR,
    MIN_BITRATE_MEDIA_SECONDS,
    SLOW_DEFICIT_SECONDS,
    SLOW_REALTIME_FRACTION,
    STALL_SILENCE_SECONDS,
    LoopLagWatch,
)
from tests.fixtures import mpegts_synth as synth
from tests.unit.test_probe_bitrate import (  # noqa: F401 - prober is a fixture
    FFPROBE_1080P,
    SAMPLE_SECONDS,
    FakeProvider,
    Schedule,
    attach,
    probe,
    prober,
    stream_fixture,
)

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

CHUNK = 65536
# ffprobe reads the connect burst and reports it; ECM recorded about 72 Mbps
# for the reporter's stream B (GH-1056).
FFPROBE_BURST_READING = {**FFPROBE_1080P, "format": {"format_name": "mpegts", "bit_rate": "72000000"}}


class Piecewise:
    """Arrival schedule from (wall seconds, media seconds delivered) breakpoints.

    Linear between breakpoints; a flat run is a silence and a steep one a
    burst. ``bytes_per_media_second`` converts media seconds to byte offsets.
    """

    def __init__(self, total_bytes, media_seconds, points):
        self.bytes_per_media_second = total_bytes / media_seconds
        self.points = [(wall, media * self.bytes_per_media_second) for wall, media in points]

    def arrival(self, offset: int) -> float:
        previous_wall, previous_bytes = self.points[0]
        for wall, delivered in self.points[1:]:
            if offset <= delivered:
                if delivered == previous_bytes:
                    return wall
                return previous_wall + (wall - previous_wall) * (offset - previous_bytes) / (delivered - previous_bytes)
            previous_wall, previous_bytes = wall, delivered
        raise AssertionError("schedule ends before the data does")


def piecewise_fixture(profile, points, *, media_seconds):
    frames = synth.frames_for(profile, media_seconds)
    data = synth.mux(frames).data
    return data, Piecewise(len(data), synth.media_seconds(frames), points)


@pytest.fixture
def deadline_clock(prober):
    """The sample's wall-clock deadline without real waiting.

    A stalled fake provider blocks forever; the real prober waits out the
    rest of its sample on ``asyncio.wait_for``. Here a short real wait stands
    in, and on expiry the fake clock moves forward by the time the prober
    asked to wait, as a real clock would have.
    """
    clock = prober._bitrate_clock

    async def wait_for(awaitable, timeout):
        try:
            return await asyncio.wait_for(awaitable, timeout=0.2)
        except TimeoutError:
            clock.now += timeout
            raise

    prober._bitrate_wait_for = wait_for
    return clock


def stalled_after_burst(profile, *, ttfb, burst_media_s, media_seconds=12.2):
    """The reporter's stream B: a connect burst inside one wall second, then nothing."""
    _, data, schedule = stream_fixture(
        profile, ttfb=ttfb, burst_media_s=burst_media_s, media_seconds=media_seconds,
    )
    burst_chunks = -(-int(schedule.burst_bytes) // CHUNK)
    return data, schedule, burst_chunks


STREAM_B = synth.Profile("B, stalls after a 14.5 MB burst", video_bps=38_000_000)


# --------------------------------------------------------------- the sample

@pytest.mark.asyncio
async def test_reporter_stream_b_is_flagged_stalled_and_unmeasured(prober, deadline_clock, monkeypatch):
    # About 14.5 MB carrying 3 s of media, connected in 1.6 s, then silence.
    data, schedule, burst_chunks = stalled_after_burst(STREAM_B, ttfb=1.6, burst_media_s=3.0)
    assert 13_000_000 < schedule.burst_bytes < 16_000_000
    provider = FakeProvider(data, schedule, prober._bitrate_clock, stall_after_chunks=burst_chunks)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert isinstance(sample, BitrateSample)
    assert sample.stalled is True
    # Too little media to measure, and the sample knows it saw a timed stream.
    assert sample.video_bps is None and sample.total_bps is None
    assert sample.short_media is True
    assert sample.burst is True
    # One connection, released at the sample's wall-clock deadline rather
    # than after the HTTP read timeout (sample + 5 s).
    assert provider.opened == provider.closed == 1
    assert deadline_clock.now == pytest.approx(SAMPLE_SECONDS, abs=0.01)


@pytest.mark.asyncio
async def test_a_stall_after_more_than_the_floor_is_measured_and_flagged(prober, deadline_clock, monkeypatch):
    """A burst carrying 7 s of media, then silence, on a 20 s sample."""
    prober.bitrate_sample_duration = 20
    profile = synth.Profile("B, 8 Mbps, stalls", video_bps=8_000_000)
    data, schedule, burst_chunks = stalled_after_burst(profile, ttfb=0.3, burst_media_s=7.0, media_seconds=24.0)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, stall_after_chunks=burst_chunks)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.stalled is True
    assert sample.short_media is False
    assert sample.video_bps == pytest.approx(8_000_000, rel=0.02)
    assert sample.media_seconds >= MIN_BITRATE_MEDIA_SECONDS
    assert provider.opened == provider.closed == 1


@pytest.mark.asyncio
async def test_reporter_stream_a_reads_its_real_rate_and_is_not_stalled(prober, deadline_clock, monkeypatch):
    """17 MB in 2 s, then a 3-4 MB chunk every 6-7 s (the reporter's stream A).

    A 30 s sample lets the post-burst cadence show: the silences between
    chunks are long, but the burst keeps a player far ahead of them, so
    nothing stalls. The 10 s case is covered by
    ``test_probe_bitrate.test_burst_does_not_inflate_measured_bitrate``.
    """
    prober.bitrate_sample_duration = 30
    profile = synth.Profile("A, 6 Mbps, chunky", video_bps=6_000_000)
    # Media seconds delivered by each wall second: a 22 s burst, then a
    # 4.7 s chunk every 6.5 s.
    points = [(0.0, 0.0), (1.0, 0.0), (3.0, 22.0)]
    wall, media = 3.0, 22.0
    while media < 44.0:
        wall += 6.5
        points += [(wall, media), (wall + 0.1, media + 4.7)]
        media += 4.7
    data, schedule = piecewise_fixture(profile, points, media_seconds=46.0)
    assert 15_000_000 < 22 * schedule.bytes_per_media_second < 19_000_000
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.stalled is False
    assert sample.short_media is False
    assert sample.video_bps == pytest.approx(6_000_000, rel=0.02)
    assert provider.opened == provider.closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("points", [
    # Below real time for the first 3 s, then steady at real time.
    [(0.0, 0.0), (1.0, 0.0), (4.0, 0.9), (60.0, 56.9)],
    # Steady at 60% of real time for the whole sample.
    [(0.0, 0.0), (1.0, 0.0), (60.0, 35.4)],
], ids=["slow-start-then-steady", "steady-at-60-percent"])
async def test_slow_but_steady_stream_is_not_stalled(prober, deadline_clock, monkeypatch, points):
    profile = synth.Profile("slow but steady", video_bps=3_000_000)
    data, schedule = piecewise_fixture(profile, points, media_seconds=12.2)
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.stalled is False
    assert sample.video_bps == pytest.approx(3_000_000, rel=0.02)
    assert provider.opened == provider.closed == 1


@pytest.mark.asyncio
async def test_late_first_byte_is_short_but_not_stalled(prober, deadline_clock, monkeypatch):
    """First byte 6 s in, then real time: 4 s of media, all of it on time."""
    profile = synth.Profile("late start", video_bps=4_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=6.0)
    attach(prober, monkeypatch, {"u": FakeProvider(data, schedule, prober._bitrate_clock)})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.short_media is True
    assert sample.stalled is False
    # Real-time delivery from the first byte: no connect burst.
    assert sample.burst is False
    assert sample.video_bps is None


@pytest.mark.asyncio
async def test_late_short_burst_is_short_with_burst_evidence(prober, deadline_clock, monkeypatch):
    """First byte 7.5 s in, a 3 s burst, then real time: short, bursty, not stalled."""
    profile = synth.Profile("late burst", video_bps=4_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=7.5, burst_media_s=3.0)
    attach(prober, monkeypatch, {"u": FakeProvider(data, schedule, prober._bitrate_clock)})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.short_media is True
    assert sample.stalled is False
    assert sample.burst is True


@pytest.mark.asyncio
async def test_non_ts_body_is_never_stalled_or_short(prober, deadline_clock, monkeypatch):
    """No MPEG-TS timestamps: nothing to time playback against, so no verdict."""
    body = bytes(range(256)) * 4096
    schedule = Schedule(len(body), 10, ttfb=0.2, burst_media_s=1.0)
    provider = FakeProvider(body, schedule, prober._bitrate_clock, stall_after_chunks=2)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.stalled is False
    assert sample.short_media is False


def test_thresholds_are_the_documented_ones():
    assert STALL_SILENCE_SECONDS == 3.0
    assert SLOW_DEFICIT_SECONDS == 3.0
    assert SLOW_REALTIME_FRACTION == 0.5
    assert BURST_REALTIME_FACTOR == 2.0
    assert BURST_MIN_MEDIA_SECONDS == 1.0


# --------------------------------------------------------------- bead q8gcm: silence, not throughput

class NoLag:
    """A loop-lag watch on an idle host: the event loop was never blocked."""

    def lagged(self) -> float:
        return 0.0

    def close(self) -> None:
        return None


class SimulatedLoad:
    """A busy ECM host, on the fake clock.

    Every read is late by up to ``jitter`` seconds (scheduling delay the
    loop-lag watch is NOT told about), and the event loop is blocked
    outright during each ``(start, seconds)`` block: bytes keep arriving in
    the socket buffer and are all read when the block ends.
    """

    def __init__(self, clock, *, blocks=(), jitter=0.0, seed=8):
        self.clock = clock
        self.blocks = list(blocks)
        self.jitter = jitter
        self.rng = random.Random(seed)

    def read_at(self, arrival: float) -> float:
        delivered = arrival + self.rng.uniform(0.0, self.jitter)
        for start, seconds in self.blocks:
            if start <= delivered < start + seconds:
                delivered = start + seconds
        return delivered

    def watch(self):
        load = self

        class Watch:
            def lagged(self) -> float:
                now = load.clock.now
                return sum(min(seconds, max(0.0, now - start)) for start, seconds in load.blocks)

            def close(self) -> None:
                return None

        return Watch()


class FrameSchedule:
    """Each video frame's bytes arrive when that frame is due: real time,
    in steps of one frame interval (what a sub-1-fps stream looks like)."""

    def __init__(self, frames, muxed, *, ttfb):
        self.positions = muxed.positions
        first = frames[0].dts
        self.due = [ttfb + (frame.dts - first) / synth.CLOCK_HZ for frame in frames]

    def arrival(self, offset: int) -> float:
        index = bisect.bisect_right(self.positions, offset - 1) - 1
        return self.due[max(0, index)]


TS_READ = 7 * 188  # one small network read (seven TS packets)


async def _sample(prober, monkeypatch, provider):
    attach(prober, monkeypatch, {"u": provider})
    return await prober._measure_stream_bitrate("u", user_agent="VLC")


@pytest.mark.asyncio
@pytest.mark.parametrize("video_bps,read_size", [(3_000_000, 65536), (300_000, TS_READ)],
                         ids=["3-mbps", "300-kbps-small-reads"])
async def test_slow_continuous_delivery_at_40_percent_is_not_stalled(
        prober, deadline_clock, monkeypatch, video_bps, read_size):
    """A provider (or ECM's own line) delivering steadily at 40% of real time.

    The c1r3h throughput rule flagged this: by 9 s, 3.6 s of media is more
    than 3 s behind and under half of real time. Bytes never stop, so a
    silence rule does not.
    """
    profile = synth.Profile("slow, continuous", video_bps=video_bps)
    data, schedule = piecewise_fixture(profile, [(0.0, 0.0), (1.0, 0.0), (60.0, 23.6)], media_seconds=12.2)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, read_size=read_size)

    sample = await _sample(prober, monkeypatch, provider)

    assert sample.stalled is False
    assert sample.short_media is True  # too little media to measure, but not a stall
    assert provider.opened == provider.closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("read_size", [TS_READ, 65536], ids=["small-reads", "64k-reads-4s-apart"])
async def test_real_time_very_low_bitrate_stream_is_not_stalled(prober, deadline_clock, monkeypatch, read_size):
    """Review I1 (GH-1056): at about 130 kbps a 64 KiB chunk takes 4 s to fill.

    Not flagged either way: each 64 KiB lump carries as much video as the
    wait for it. The sample still asks for unbuffered reads
    (``chunk_size=None``) so it times video when it arrives, not when a
    64 KiB buffer happens to fill.
    """
    profile = synth.Profile("radio with a picture", video_bps=96_000, audio_bps=32_000)
    _, data, schedule = stream_fixture(profile, ttfb=0.5)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, read_size=read_size)

    sample = await _sample(prober, monkeypatch, provider)

    assert provider.chunk_sizes == [None]
    assert sample.stalled is False
    assert sample.video_bps is not None


def _loaded_real_time_stream(prober, load):
    profile = synth.Profile("healthy, real time", video_bps=3_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=0.5, media_seconds=24.0)
    return FakeProvider(data, schedule, prober._bitrate_clock, load=load)


# Two 5 s event-loop blocks (the settings-lock ceiling, config.py), the second
# running past the sample's deadline, plus up to 0.8 s of late reads.
LOADED_HOST = dict(blocks=[(3.0, 5.0), (8.5, 5.0)], jitter=0.8)


@pytest.mark.asyncio
async def test_loaded_host_is_not_a_stall(prober, deadline_clock, monkeypatch):
    """Delayed reads and event-loop blocks, with bytes arriving all along."""
    load = SimulatedLoad(deadline_clock, **LOADED_HOST)
    prober._bitrate_loop_watch = load.watch

    sample = await _sample(prober, monkeypatch, _loaded_real_time_stream(prober, load))

    assert sample.stalled is False


@pytest.mark.asyncio
async def test_loaded_host_without_the_loop_lag_watch_would_look_stalled(prober, deadline_clock, monkeypatch):
    """The instrument check for the test above: the event-loop blocks are
    what the watch discounts; uncounted, they read as silences."""
    load = SimulatedLoad(deadline_clock, **LOADED_HOST)
    prober._bitrate_loop_watch = NoLag

    sample = await _sample(prober, monkeypatch, _loaded_real_time_stream(prober, load))

    assert sample.stalled is True


@pytest.mark.asyncio
async def test_late_reads_alone_are_not_a_stall(prober, deadline_clock, monkeypatch):
    """Reads up to 1.5 s late that no watch reports (a busy host, not a blocked loop)."""
    load = SimulatedLoad(deadline_clock, jitter=1.5)
    prober._bitrate_loop_watch = NoLag

    sample = await _sample(prober, monkeypatch, _loaded_real_time_stream(prober, load))

    assert sample.stalled is False


@pytest.mark.asyncio
async def test_burst_then_silence_on_a_loaded_host_is_still_stalled(prober, deadline_clock, monkeypatch):
    """A real silence is not excused by load: late reads do not hide it."""
    load = SimulatedLoad(deadline_clock, jitter=0.8)
    prober._bitrate_loop_watch = load.watch
    data, schedule, burst_chunks = stalled_after_burst(STREAM_B, ttfb=1.6, burst_media_s=3.0)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, stall_after_chunks=burst_chunks, load=load)

    sample = await _sample(prober, monkeypatch, provider)

    assert sample.stalled is True


def _slideshow(fps, *, audio_bps=0, media_seconds=12.0, ttfb=0.5):
    profile = synth.Profile("slideshow", video_bps=200_000, fps=fps, gop_seconds=1 / fps, audio_bps=audio_bps)
    frames = synth.frames_for(profile, media_seconds)
    muxed = synth.mux(frames)
    video = [frame for frame in frames if frame.kind == "video"]
    by_frame = FrameSchedule(frames, muxed, ttfb=ttfb)
    return frames, video, muxed, by_frame


@pytest.mark.asyncio
@pytest.mark.parametrize("fps,audio_bps", [(0.25, 0), (0.5, 0), (0.5, 64_000)],
                         ids=["0.25-fps-video-only", "0.5-fps-video-only", "0.5-fps-with-audio"])
async def test_video_under_one_fps_is_not_stalled(prober, deadline_clock, monkeypatch, fps, audio_bps):
    """Review L1 (GH-1056): each frame more than 1 s after the last used to
    leave the media clock at 0, so such video was always flagged. Frames
    arriving when due, even 4 s apart, keep a player going."""
    _, _, muxed, by_frame = _slideshow(fps, audio_bps=audio_bps)
    provider = FakeProvider(muxed.data, by_frame, prober._bitrate_clock, read_size=TS_READ)

    sample = await _sample(prober, monkeypatch, provider)

    assert sample.stalled is False


@pytest.mark.asyncio
async def test_video_under_one_fps_that_goes_silent_is_stalled(prober, deadline_clock, monkeypatch):
    """Frames every 2 s until 4.5 s, then nothing: a player runs out at 6.5 s."""
    _, video, muxed, by_frame = _slideshow(0.5)
    cut = muxed.positions[3]  # the fourth frame never arrives
    provider = FakeProvider(muxed.data, by_frame, prober._bitrate_clock, read_size=TS_READ,
                            stall_after_chunks=cut // TS_READ)
    assert len(video) > 3

    sample = await _sample(prober, monkeypatch, provider)

    assert sample.stalled is True


@pytest.mark.asyncio
async def test_a_short_silence_while_behind_is_not_a_stall(prober, deadline_clock, monkeypatch):
    """Real time with a 2.5 s gap and no lead: a player freezes briefly, under the threshold."""
    profile = synth.Profile("hiccup", video_bps=3_000_000)
    points = [(0.0, 0.0), (0.5, 0.0), (4.0, 3.5), (6.5, 3.5), (6.6, 3.6), (20.0, 17.0)]
    data, schedule = piecewise_fixture(profile, points, media_seconds=18.0)

    sample = await _sample(prober, monkeypatch, FakeProvider(data, schedule, prober._bitrate_clock))

    assert sample.stalled is False


@pytest.mark.asyncio
async def test_a_silence_past_the_threshold_while_behind_is_a_stall(prober, deadline_clock, monkeypatch):
    """The same stream with a 3.5 s gap: the player is out of media for 3.5 s."""
    profile = synth.Profile("hiccup", video_bps=3_000_000)
    points = [(0.0, 0.0), (0.5, 0.0), (4.0, 3.5), (7.5, 3.5), (7.6, 3.6), (20.0, 16.0)]
    data, schedule = piecewise_fixture(profile, points, media_seconds=18.0)

    sample = await _sample(prober, monkeypatch, FakeProvider(data, schedule, prober._bitrate_clock))

    assert sample.stalled is True


@pytest.mark.asyncio
async def test_loop_lag_watch_measures_a_blocked_event_loop():
    """The real watch, against a real blocking call on the event loop."""
    watch = LoopLagWatch(interval=0.02)
    try:
        await asyncio.sleep(0.1)
        # Relative to whatever a loaded CI host already lagged: only the
        # block below is asserted on.
        idle = watch.lagged()
        time.sleep(0.3)  # blocks the event loop
        # Counted at once, before the watch's own timer has caught up.
        assert watch.lagged() - idle >= 0.25
        await asyncio.sleep(0.05)
        assert 0.25 <= watch.lagged() - idle < 3.0
    finally:
        watch.close()


# --------------------------------------------------------------- review round 1

class CapturedWatch:
    """The real LoopLagWatch, kept so a test can inspect its timer handle."""

    def __init__(self):
        self.watches = []

    def __call__(self):
        watch = LoopLagWatch()
        self.watches.append(watch)
        return watch


@pytest.mark.asyncio
async def test_loop_lag_watch_is_cancelled_when_the_request_raises(prober, monkeypatch):
    """Review L4b: the watch's timer must not outlive a failed sample."""
    captured = CapturedWatch()
    prober._bitrate_loop_watch = captured

    @asynccontextmanager
    async def refused(url, **_kwargs):
        raise httpx.ConnectError("refused")
        yield  # pragma: no cover

    monkeypatch.setattr("stream_prober.stream_request", refused)

    assert await prober._measure_stream_bitrate("u", user_agent="VLC") is None
    assert len(captured.watches) == 1
    assert captured.watches[0]._handle.cancelled()


@pytest.mark.asyncio
async def test_loop_lag_watch_is_cancelled_when_the_sample_is_cancelled(prober, deadline_clock, monkeypatch):
    captured = CapturedWatch()
    prober._bitrate_loop_watch = captured
    data, schedule, burst_chunks = stalled_after_burst(STREAM_B, ttfb=1.6, burst_media_s=3.0)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, stall_after_chunks=burst_chunks)
    attach(prober, monkeypatch, {"u": provider})
    # Wait in real time, without the fixture's fake deadline.
    prober._bitrate_wait_for = asyncio.wait_for
    deadline_clock.now = 0.0

    task = asyncio.create_task(prober._measure_stream_bitrate("u", user_agent="VLC"))
    await asyncio.wait_for(provider.streaming.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert captured.watches[0]._handle.cancelled()


class BurstThenRealTime:
    """Frames delivered when due, with the first ``burst_media_s`` of media all
    at ``ttfb``. ``filler`` bytes past the muxed frames arrive at
    ``filler_bps`` from the end of the burst."""

    def __init__(self, frames, muxed, *, ttfb, burst_media_s, filler_bps=None):
        self.positions = muxed.positions
        self.frames_end = len(muxed.data)
        first = frames[0].dts
        self.due = [ttfb + max(0.0, (f.dts - first) / synth.CLOCK_HZ - burst_media_s) for f in frames]
        self.ttfb = ttfb
        self.filler_bps = filler_bps

    def arrival(self, offset: int) -> float:
        if offset > self.frames_end:
            return self.ttfb + (offset - self.frames_end) * 8 / self.filler_bps
        index = bisect.bisect_right(self.positions, offset - 1) - 1
        return self.due[max(0, index)]


NULL_PACKET = bytes((0x47, 0x1F, 0xFF, 0x10)) + b"\xff" * 184


@pytest.mark.asyncio
async def test_burst_then_only_null_packets_is_stalled(prober, deadline_clock, monkeypatch):
    """Review M3: a restreamer whose upstream died keeps the connection busy
    with null packets. No video arrives, so it is a silence."""
    profile = synth.Profile("burst, then padding", video_bps=8_000_000)
    frames = synth.frames_for(profile, 3.0)
    muxed = synth.mux(frames)
    data = muxed.data + NULL_PACKET * 60_000  # about 11 MB of padding
    schedule = BurstThenRealTime(frames, muxed, ttfb=0.5, burst_media_s=3.0, filler_bps=8_000_000)
    provider = FakeProvider(data, schedule, prober._bitrate_clock)

    sample = await _sample(prober, monkeypatch, provider)

    assert provider.chunk_sizes == [None]
    assert deadline_clock.now >= SAMPLE_SECONDS - 0.5  # bytes kept coming to the end
    assert sample.stalled is True


@pytest.mark.asyncio
async def test_burst_then_audio_only_is_stalled(prober, deadline_clock, monkeypatch):
    """Review M3: an encoder whose picture froze while its audio runs on."""
    profile = synth.Profile("frozen picture", video_bps=4_000_000)
    frames = synth.frames_for(profile, 12.2)
    start = frames[0].dts
    frames = [f for f in frames if f.kind == "audio" or f.dts - start < 3 * synth.CLOCK_HZ]
    muxed = synth.mux(frames)
    schedule = BurstThenRealTime(frames, muxed, ttfb=0.5, burst_media_s=3.0)
    provider = FakeProvider(muxed.data, schedule, prober._bitrate_clock, read_size=TS_READ)

    sample = await _sample(prober, monkeypatch, provider)

    assert sample.stalled is True


def _move_video_pid(data: bytes, from_offset: int, new_pid: int = 0x0200) -> bytes:
    """Rewrite every video packet at or after ``from_offset`` onto ``new_pid``
    (a provider PMT change or a restreamer's remux)."""
    out = bytearray(data)
    for offset in range(from_offset - from_offset % 188, len(out), 188):
        pid = ((out[offset + 1] & 0x1F) << 8) | out[offset + 2]
        if pid == synth.VIDEO_PID:
            out[offset + 1] = (out[offset + 1] & 0xE0) | (new_pid >> 8)
            out[offset + 2] = new_pid & 0xFF
    return bytes(out)


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_at", [3.0, 5.0])
async def test_video_pid_change_mid_sample_is_not_a_stall(prober, deadline_clock, monkeypatch, switch_at):
    """Confirmation review: video moving to a new PID still arrives, so it
    ends a silence; the sample is not stalled, and not slow either (its
    delivery speed is unknown once the measured PID stops)."""
    profile = synth.Profile("remuxed", video_bps=3_000_000)
    frames = synth.frames_for(profile, 12.2)
    muxed = synth.mux(frames)
    start = frames[0].dts
    switch = next(i for i, f in enumerate(frames)
                  if f.kind == "video" and f.dts - start >= switch_at * synth.CLOCK_HZ)
    data = _move_video_pid(muxed.data, muxed.positions[switch])
    schedule = Schedule(len(data), 12.2, ttfb=0.5)

    sample = await _sample(prober, monkeypatch, FakeProvider(data, schedule, prober._bitrate_clock))

    assert sample.stalled is False
    assert sample.slow is False


@pytest.mark.asyncio
async def test_forward_timestamp_jump_is_not_a_stall(prober, deadline_clock, monkeypatch):
    """Review I1 (GH-1056): an hour-long forward timestamp jump mid-sample,
    delivered in real time. Playback time skips the jump; video keeps
    arriving, so there is no silence."""
    profile = synth.Profile("jump", video_bps=3_000_000)
    frames = synth.frames_for(profile, 12.2)
    frames = synth.shift_after(frames, frames[0].dts + 4 * synth.CLOCK_HZ, 3600 * synth.CLOCK_HZ)
    data = synth.mux(frames).data
    schedule = Schedule(len(data), 12.2, ttfb=0.5)

    sample = await _sample(prober, monkeypatch, FakeProvider(data, schedule, prober._bitrate_clock))

    assert sample.stalled is False


@pytest.mark.asyncio
async def test_real_httpx_body_that_bursts_then_waits_is_cut_off_and_stalled(prober, monkeypatch):
    """Review I1 / M2: the real ``_bitrate_request`` -> ``stream_request`` ->
    httpx ``aiter_bytes(chunk_size=None)`` path, over ``httpx.MockTransport``,
    with a real clock. The body yields a burst and then never another byte;
    the sample ends at its deadline, not at the HTTP read timeout, and is
    stalled. Scaled down (1 s sample, 0.3 s threshold) to run in real time."""
    monkeypatch.setattr("stream_prober.STALL_SILENCE_SECONDS", 0.3)
    prober.bitrate_sample_duration = 1
    prober._bitrate_clock = time.monotonic
    prober._bitrate_wait_for = asyncio.wait_for
    burst = synth.mux(synth.frames_for(synth.Profile("burst", video_bps=2_000_000), 0.3)).data
    waiting = asyncio.Event()

    async def body():
        yield burst
        waiting.set()
        await asyncio.Event().wait()  # the provider never sends again

    requests = []

    async def handler(request):
        requests.append(str(request.url))
        return httpx.Response(200, content=body())

    monkeypatch.setattr(
        "security.stream_outbound.SSRFPinnedTransport",
        lambda **_kwargs: httpx.MockTransport(handler),
    )

    started = time.monotonic()
    sample = await prober._measure_stream_bitrate("http://provider.invalid/live.ts", user_agent="VLC")
    took = time.monotonic() - started

    assert requests == ["http://provider.invalid/live.ts"]
    assert waiting.is_set()
    assert 0.9 <= took < 3.0  # the 1 s deadline, far short of the 6 s read timeout
    assert sample is not None
    assert sample.stalled is True
    assert sample.short_media is True


# --------------------------------------------------------------- review M1: slow providers stay unmeasured

@pytest.mark.asyncio
async def test_slow_provider_short_sample_is_stored_unmeasured(prober, deadline_clock, monkeypatch):
    """A provider steady at 40% of real time is not stalled, but its short
    sample is not a measurement: neither ffprobe's figure nor an earlier
    measurement is stored, so it ranks unmeasured (as in 0.18.2-0157)."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_METADATA_5M)
    profile = synth.Profile("D, 4 Mbps", video_bps=4_000_000)
    _, prompt, prompt_schedule = stream_fixture(profile, ttfb=0.5)
    _attach_one(prober, monkeypatch, SLOW_URL, prompt, prompt_schedule)
    first = await probe(prober, 9, SLOW_URL)
    assert first["bitrate_media_seconds"] is not None

    data, schedule = piecewise_fixture(profile, [(0.0, 0.0), (1.0, 0.0), (60.0, 23.6)], media_seconds=12.2)
    _attach_one(prober, monkeypatch, SLOW_URL, data, schedule)
    second = await probe(prober, 9, SLOW_URL)

    assert second["probe_status"] == "success"
    assert second["is_stalled"] is False
    assert second["video_bitrate"] is None
    assert second["bitrate"] is None
    assert second["bitrate_media_seconds"] is None
    assert second["download_throughput_bps"] is not None


# --------------------------------------------------------------- persist and rank

def _row(test_engine, stream_id):
    session = sessionmaker(bind=test_engine)()
    try:
        return session.query(StreamStats).filter_by(stream_id=stream_id).one()
    finally:
        session.close()


@pytest.fixture
def channel_with_stalled_stream(prober, deadline_clock, monkeypatch):
    """Stream 1 is honest (6 Mbps, real time); stream 2 is the reporter's stream B."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    _, honest, honest_schedule = stream_fixture(synth.Profile("A, 6 Mbps", video_bps=6_000_000), ttfb=1.35)
    stalled, stalled_schedule, burst_chunks = stalled_after_burst(STREAM_B, ttfb=1.6, burst_media_s=3.0)
    attach(prober, monkeypatch, {
        "https://a.invalid/1.ts": FakeProvider(honest, honest_schedule, prober._bitrate_clock),
        "https://b.invalid/2.ts": FakeProvider(
            stalled, stalled_schedule, prober._bitrate_clock, stall_after_chunks=burst_chunks),
    })

    async def probe_both():
        prober._run_ffprobe = AsyncMock(return_value=FFPROBE_1080P)
        honest_row = await probe(prober, 1, "https://a.invalid/1.ts")
        prober._run_ffprobe = AsyncMock(return_value=FFPROBE_BURST_READING)
        stalled_row = await probe(prober, 2, "https://b.invalid/2.ts")
        return honest_row, stalled_row

    return probe_both


@pytest.mark.asyncio
async def test_stall_and_short_burst_are_persisted(channel_with_stalled_stream, test_engine, async_client):
    honest, stalled = await channel_with_stalled_stream()

    assert honest["probe_status"] == stalled["probe_status"] == "success"
    assert honest["is_stalled"] is False
    assert honest["video_bitrate"] == pytest.approx(6_000_000, rel=0.02)
    assert stalled["is_stalled"] is True
    # ffprobe's 72 Mbps burst reading is not stored as the stream's bitrate.
    assert stalled["video_bitrate"] is None
    assert stalled["bitrate"] is None
    assert stalled["bitrate_media_seconds"] is None
    # Delivery rate is still recorded for display.
    assert stalled["download_throughput_bps"] is not None
    row = _row(test_engine, 2)
    assert row.is_stalled is True and row.bitrate is None
    body = (await async_client.get("/api/stream-stats/2")).json()
    assert body["is_stalled"] is True


@pytest.mark.asyncio
async def test_bitrate_request_failure_keeps_the_previous_stall_verdict(channel_with_stalled_stream, prober):
    await channel_with_stalled_stream()
    kept = prober._save_probe_result(2, "s", FFPROBE_BURST_READING, "success", None, None)
    assert kept["is_stalled"] is True
    cleared = prober._save_probe_result(
        2, "s", FFPROBE_1080P, "success", None,
        BitrateSample(video_bps=5_000_000, total_bps=5_400_000, media_seconds=10.0),
    )
    assert cleared["is_stalled"] is False


# --------------------------------------------------------------- review L2: short sample, no burst

SLOW_URL = "https://c.invalid/9.ts"
FFPROBE_METADATA_5M = {**FFPROBE_1080P, "format": {"format_name": "mpegts", "bit_rate": "5000000"}}


def _attach_one(prober, monkeypatch, url, data, schedule, **provider_kwargs):
    attach(prober, monkeypatch, {url: FakeProvider(data, schedule, prober._bitrate_clock, **provider_kwargs)})


@pytest.fixture
def slow_connect(prober, deadline_clock, monkeypatch):
    """A healthy 4 Mbps stream whose first byte arrives 6 s in: under 5 s of media, on time."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_METADATA_5M)
    profile = synth.Profile("C, 4 Mbps", video_bps=4_000_000)
    _, prompt, prompt_schedule = stream_fixture(profile, ttfb=0.5)
    _, late, late_schedule = stream_fixture(profile, ttfb=6.0)

    async def run(*, first_prompt: bool):
        first = None
        if first_prompt:
            _attach_one(prober, monkeypatch, SLOW_URL, prompt, prompt_schedule)
            first = await probe(prober, 9, SLOW_URL)
            assert first["bitrate_media_seconds"] >= MIN_BITRATE_MEDIA_SECONDS
        _attach_one(prober, monkeypatch, SLOW_URL, late, late_schedule)
        return first, await probe(prober, 9, SLOW_URL)

    return run


@pytest.mark.asyncio
async def test_slow_connect_keeps_its_previous_media_time_measurement(slow_connect):
    first, second = await slow_connect(first_prompt=True)

    assert second["probe_status"] == "success"
    assert second["is_stalled"] is False
    for field in ("video_bitrate", "bitrate", "bitrate_media_seconds"):
        assert second[field] == first[field], field
    assert second["video_bitrate"] == pytest.approx(4_000_000, rel=0.02)
    # The new sample's delivery rate is still recorded.
    assert second["download_throughput_bps"] is not None


@pytest.mark.asyncio
async def test_slow_connect_without_a_measurement_keeps_ffprobes_figure(slow_connect):
    _, second = await slow_connect(first_prompt=False)

    # No burst and no stall: ffprobe's figure is not suspect, so the existing
    # behaviour holds (stored, ranked as unmeasured).
    assert second["bitrate"] == 5_000_000
    assert second["bitrate_media_seconds"] is None
    assert second["is_stalled"] is False


@pytest.mark.asyncio
async def test_stream_b_shape_drops_a_previous_measurement(prober, deadline_clock, monkeypatch):
    """A burst-then-silence sample wipes even an earlier media-time measurement."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_BURST_READING)
    _, honest, honest_schedule = stream_fixture(synth.Profile("B, honest earlier", video_bps=6_000_000), ttfb=0.5)
    _attach_one(prober, monkeypatch, SLOW_URL, honest, honest_schedule)
    first = await probe(prober, 9, SLOW_URL)
    assert first["bitrate_media_seconds"] is not None

    data, schedule, burst_chunks = stalled_after_burst(STREAM_B, ttfb=1.6, burst_media_s=3.0)
    _attach_one(prober, monkeypatch, SLOW_URL, data, schedule, stall_after_chunks=burst_chunks)
    second = await probe(prober, 9, SLOW_URL)

    assert second["is_stalled"] is True
    assert second["video_bitrate"] is None
    assert second["bitrate"] is None
    assert second["bitrate_media_seconds"] is None


@pytest.mark.asyncio
async def test_short_burst_without_stall_stores_no_bitrate(prober, deadline_clock, monkeypatch):
    """Burst evidence alone is enough: ffprobe read that burst."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_BURST_READING)
    _, data, schedule = stream_fixture(synth.Profile("late burst", video_bps=4_000_000), ttfb=7.5, burst_media_s=3.0)
    _attach_one(prober, monkeypatch, SLOW_URL, data, schedule)

    saved = await probe(prober, 9, SLOW_URL)

    assert saved["is_stalled"] is False
    assert saved["video_bitrate"] is None and saved["bitrate"] is None


async def _compute_sort(async_client, settings, stream_ids, mode="smart"):
    with patch("routers.stream_stats.get_settings", return_value=settings):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": stream_ids}], "mode": mode,
        })
    assert response.status_code == 200, response.text
    return response.json()["results"][0]["sorted_stream_ids"]


@pytest.mark.asyncio
async def test_stalled_stream_does_not_rank_first_in_priority_mode(channel_with_stalled_stream, async_client):
    await channel_with_stalled_stream()
    # Default settings (stall deprioritization off): the bitrate criterion
    # still prefers the measured stream over the unmeasured stalled one ...
    defaults = DispatcharrSettings()
    assert await _compute_sort(async_client, defaults, [2, 1]) == [1, 2]
    assert await _compute_sort(async_client, defaults, [2, 1], mode="bitrate") == [1, 2]
    # ... and on a criterion the two share, ties keep the current order.
    assert await _compute_sort(async_client, defaults, [2, 1], mode="resolution") == [2, 1]
    # Enabled, the stalled stream sinks whatever the criteria.
    on = DispatcharrSettings(deprioritize_stalled=True)
    assert await _compute_sort(async_client, on, [2, 1]) == [1, 2]
    assert await _compute_sort(async_client, on, [2, 1], mode="resolution") == [1, 2]


@pytest.mark.asyncio
async def test_stalled_stream_does_not_rank_first_in_points_mode(channel_with_stalled_stream, async_client):
    await channel_with_stalled_stream()
    bitrate_rule = {"criterion": "bitrate", "operator": "gte", "value": 5_000, "points": 10}  # kbps
    settings = DispatcharrSettings(stream_sort_strategy="points", stream_sort_point_rules=[bitrate_rule])
    # The burst reading earns no bitrate points: the stalled stream has none stored.
    assert await _compute_sort(async_client, settings, [2, 1]) == [1, 2]
    # A stalled rule moves it below a stream with no bitrate rule match.
    stall_rule = {"criterion": "stalled", "operator": "eq", "value": True, "points": -50}
    settings = DispatcharrSettings(stream_sort_strategy="points", stream_sort_point_rules=[stall_rule])
    assert await _compute_sort(async_client, settings, [2, 1]) == [1, 2]
    # No matching rule on either stream: the current order stands.
    settings = DispatcharrSettings(stream_sort_strategy="points", stream_sort_point_rules=[
        {"criterion": "resolution", "operator": "gte", "value": 720, "points": 5}])
    assert await _compute_sort(async_client, settings, [2, 1]) == [2, 1]
