"""GH-1056: a stream that stalls after its connect burst, and a burst too short to measure.

0.18.2-0139 (GH-1029) made the probe's bitrate media time, so a burst no
longer inflates a measured stream. Two gaps remained, both covered here:

* Stall: a provider that sends a burst and then nothing still probed
  ``success``. The bitrate sample now flags a stall when a player started at
  the first byte would have run out of media during the sample.
* Short burst: when the sample carried MPEG-TS timestamps but less than
  ``MIN_BITRATE_MEDIA_SECONDS`` of media, ffprobe's metadata bitrate (which
  reads the same burst) used to be stored and ranked. It is no longer stored.

Fixtures only: synthesized MPEG-TS (``tests/fixtures/mpegts_synth.py``) on a
fake arrival schedule and a fake clock. Nothing contacts a network.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from config import DispatcharrSettings
from media_bitrate import BitrateSample
from models import StreamStats
from stream_prober import (
    BURST_MIN_MEDIA_SECONDS,
    BURST_REALTIME_FACTOR,
    MIN_BITRATE_MEDIA_SECONDS,
    STALL_DEFICIT_SECONDS,
    STALL_REALTIME_FRACTION,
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
    assert STALL_DEFICIT_SECONDS == 3.0
    assert STALL_REALTIME_FRACTION == 0.5
    assert BURST_REALTIME_FACTOR == 2.0
    assert BURST_MIN_MEDIA_SECONDS == 1.0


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
