"""GH-1029: probe bitrate is media-time, not wall-clock download throughput.

A fake provider replays synthesized MPEG-TS (``tests/fixtures/mpegts_synth.py``)
on a deterministic arrival schedule: a time to first byte, then a connect burst
of ``burst_media_s`` media seconds inside one wall second, then real time. The
schedules use the reporter's measured TTFBs and burst sizes
(``tests/fixtures/gh1029_bitrate_measurements.json``). The prober reads a fake
clock, so no test sleeps and nothing contacts a network.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from config import DispatcharrSettings
from media_bitrate import BitrateSample
from models import StreamStats
from stream_prober import BITRATE_ALIGN_EXTRA_SECONDS, StreamProber
from tests.conftest import unlimited_probe_stream
from tests.fixtures import mpegts_synth as synth

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

ROWS = synth.load_measurements()
SAMPLE_SECONDS = 10
GENERATED_MEDIA_SECONDS = 12.2


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Schedule:
    """Wall-clock arrival time of each byte offset (the issue's delivery model)."""

    def __init__(self, total_bytes, media_seconds, *, ttfb, burst_media_s=0.0, rate_factor=1.0):
        self.bytes_per_media_second = total_bytes / media_seconds
        self.ttfb = ttfb
        self.rate = self.bytes_per_media_second * rate_factor
        self.burst_bytes = min(total_bytes, burst_media_s * self.bytes_per_media_second)

    def arrival(self, offset: int) -> float:
        if self.burst_bytes and offset <= self.burst_bytes:
            return self.ttfb + offset / self.burst_bytes
        burst_wall = 1.0 if self.burst_bytes else 0.0
        return self.ttfb + burst_wall + (offset - self.burst_bytes) / self.rate

    def bytes_by(self, wall: float) -> float:
        """Inverse of ``arrival`` for an unbounded live stream."""
        if wall <= self.ttfb:
            return 0.0
        if self.burst_bytes and wall <= self.ttfb + 1.0:
            return (wall - self.ttfb) * self.burst_bytes
        burst_wall = 1.0 if self.burst_bytes else 0.0
        return self.burst_bytes + (wall - self.ttfb - burst_wall) * self.rate


def legacy_wall_clock_bps(schedule: Schedule, sample_seconds: float) -> float:
    """What the pre-fix method reports: bytes received over wall time since connect."""
    return schedule.bytes_by(sample_seconds) * 8 / sample_seconds


class FakeProvider:
    """Replays ``data`` on ``schedule``.

    ``read_size`` is how many bytes one network read returns when the caller
    asks for unbuffered reads (``chunk_size=None``); httpcore reads at most
    64 KiB at a time. ``load`` (optional) delays each read the way a busy ECM
    host would (``read_at(arrival) -> delivery``). The clock never runs
    backwards.
    """

    def __init__(self, data: bytes, schedule: Schedule, clock: FakeClock, *, stall_after_chunks=None,
                 read_size=65536, load=None):
        self.data = data
        self.schedule = schedule
        self.clock = clock
        self.opened = 0
        self.closed = 0
        self.closed_at = None
        self.stall_after_chunks = stall_after_chunks
        self.read_size = read_size
        self.load = load
        self.chunk_sizes = []
        self.streaming = asyncio.Event()

    def stream_request(self, url, **_kwargs):
        provider = self

        class Response:
            def raise_for_status(self):
                return None

            async def aiter_bytes(self, chunk_size=65536):
                provider.chunk_sizes.append(chunk_size)
                size = chunk_size if chunk_size is not None else provider.read_size
                for index, offset in enumerate(range(0, len(provider.data), size)):
                    if provider.stall_after_chunks is not None and index >= provider.stall_after_chunks:
                        provider.streaming.set()
                        await asyncio.Event().wait()  # a provider that stops sending
                    end = min(offset + size, len(provider.data))
                    delivered = provider.schedule.arrival(end)
                    if provider.load is not None:
                        delivered = provider.load.read_at(delivered)
                    provider.clock.now = max(provider.clock.now, delivered)
                    yield provider.data[offset:end]
                    await asyncio.sleep(0)

        @asynccontextmanager
        async def context():
            provider.opened += 1
            try:
                yield Response()
            finally:
                provider.closed += 1
                provider.closed_at = provider.clock.now

        return context()


def stream_fixture(profile, *, ttfb, burst_media_s=0.0, rate_factor=1.0, media_seconds=GENERATED_MEDIA_SECONDS):
    frames = synth.frames_for(profile, media_seconds)
    data = synth.mux(frames).data
    schedule = Schedule(len(data), synth.media_seconds(frames), ttfb=ttfb,
                        burst_media_s=burst_media_s, rate_factor=rate_factor)
    return frames, data, schedule


@pytest.fixture
def prober(test_engine, monkeypatch, tmp_path):
    monkeypatch.setattr("stream_prober.get_session", sessionmaker(bind=test_engine))
    monkeypatch.setattr("stream_prober.PROBE_HISTORY_FILE", tmp_path / "probe_history.json")
    probe = StreamProber(MagicMock(), bitrate_sample_duration=SAMPLE_SECONDS)
    probe._bitrate_clock = FakeClock()
    return probe


def attach(prober, monkeypatch, providers: dict[str, FakeProvider]):
    def dispatch(url, **kwargs):
        return providers[url].stream_request(url, **kwargs)

    monkeypatch.setattr("stream_prober.stream_request", dispatch)
    for provider in providers.values():
        provider.clock = prober._bitrate_clock


# --------------------------------------------------------------- compute

@pytest.mark.asyncio
@pytest.mark.parametrize("stream_id", sorted(ROWS))
async def test_burst_does_not_inflate_measured_bitrate(prober, monkeypatch, stream_id):
    row = ROWS[stream_id]
    profile = synth.profile_from_measurement(row)
    # More media than ten wall seconds can drain (burst + real time), so the
    # fake live stream cannot end before the probe chooses to stop.
    _, data, schedule = stream_fixture(
        profile, ttfb=row["ttfb_s"], burst_media_s=row["burst_media_s"], media_seconds=24.0,
    )
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"https://provider.invalid/live.ts": provider})

    sample = await prober._measure_stream_bitrate("https://provider.invalid/live.ts", user_agent="VLC")

    long_run = synth.frames_for(profile, 120)
    video_lo, video_hi = synth.rolling_window_range(long_run, 10, kind="video")
    total_lo, total_hi = synth.rolling_window_range(long_run, 10)
    legacy = legacy_wall_clock_bps(schedule, SAMPLE_SECONDS)

    # The pre-fix method reads high on every stream (issue: all 10 at 10 s),
    # and above the stream's own highest 10 s window on the bursting provider ...
    assert legacy > synth.media_time_bitrate(long_run)
    if row["provider"] == "B":
        assert legacy > total_hi
    # ... the media-time estimate sits inside it.
    assert isinstance(sample, BitrateSample)
    assert video_lo * 0.98 <= sample.video_bps <= video_hi * 1.02
    assert total_lo * 0.98 <= sample.total_bps <= total_hi * 1.08  # TS framing overhead
    assert sample.media_seconds >= SAMPLE_SECONDS
    # Throughput is still reported, separately, and it carries the burst.
    assert sample.download_throughput_bps > sample.total_bps
    # One connection, released once enough media arrived.
    assert provider.opened == provider.closed == 1
    assert provider.closed_at <= SAMPLE_SECONDS
    if row["provider"] == "B":
        assert provider.closed_at < 2.0


# --------------------------------------------------------------- live join mid-GOP (validation, 0m06f.6.4)
#
# A live provider starts a new client at an arbitrary packet, usually in the
# middle of a GOP, not on a keyframe. The fixtures above all start on one.
# Validation against real x264/AAC MPEG-TS (ffprobe -show_packets truth over
# the same bytes) showed the estimate exact for the window it measured, but
# the window was short: stopping at 10 s of raw media, then cutting to whole
# GOPs, measured 8 s at the default sample (6 s when the deadline cut first).
# The issue's recommended method is at least 10 s of complete GOPs.

JOIN_VIDEO_FRAME = 25  # 0.83 s into the first 2 s GOP


def joined_mid_gop(profile, *, ttfb, burst_media_s=0.0, media_seconds=30.0, join_video_frame=JOIN_VIDEO_FRAME):
    """``stream_fixture``, but the client joins the live stream mid-GOP."""
    frames = synth.frames_for(profile, media_seconds)
    muxed = synth.mux(frames)
    video = [index for index, frame in enumerate(frames) if frame.kind == "video"]
    join = video[join_video_frame]
    assert not frames[join].key
    data = muxed.data[muxed.positions[join]:]
    schedule = Schedule(len(data), synth.media_seconds(frames[join:]), ttfb=ttfb, burst_media_s=burst_media_s)
    return frames[join:], data, schedule


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_id", sorted(ROWS))
async def test_live_join_mid_gop_measures_the_target_in_whole_gops(prober, monkeypatch, stream_id):
    row = ROWS[stream_id]
    profile = synth.profile_from_measurement(row)
    _, data, schedule = joined_mid_gop(profile, ttfb=row["ttfb_s"], burst_media_s=row["burst_media_s"])
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    long_run = synth.frames_for(profile, 120)
    video_lo, video_hi = synth.rolling_window_range(long_run, 10, kind="video")
    # Whole GOPs covering the full sample duration, not 8 s of them.
    assert sample.media_seconds >= SAMPLE_SECONDS
    assert video_lo * 0.98 <= sample.video_bps <= video_hi * 1.02
    assert provider.opened == provider.closed == 1
    # The deadline still bounds the connection (one read may land after it).
    assert provider.closed_at <= SAMPLE_SECONDS + 65536 / schedule.rate
    if row["provider"] == "B":
        # The extra media comes from the burst: still released early.
        assert provider.closed_at < 2.0


@pytest.mark.asyncio
async def test_alignment_reads_a_bounded_amount_of_extra_media(prober, monkeypatch):
    """A long GOP cannot keep a sample reading for whole GOPs indefinitely.

    9 s GOPs joined 0.5 s before a keyframe: keyframes arrive 0.5 s, 9.5 s and
    18.5 s into the sample, so from 9.5 s to 18.5 s of media the whole GOPs
    cover 9 s, short of the 10 s target but more than half of what arrived.
    The sample stops at 15 s of media (target plus
    ``BITRATE_ALIGN_EXTRA_SECONDS``) rather than reading on to 18 s.
    """
    profile = synth.Profile("long gop", video_bps=3_000_000, gop_seconds=9.0)
    _, data, schedule = joined_mid_gop(
        profile, ttfb=0.3, burst_media_s=40.0, media_seconds=60.0, join_video_frame=255,
    )
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    read_seconds = (provider.closed_at - 0.3) * 40.0  # media seconds delivered by then
    assert SAMPLE_SECONDS + BITRATE_ALIGN_EXTRA_SECONDS <= read_seconds
    assert read_seconds <= SAMPLE_SECONDS + BITRATE_ALIGN_EXTRA_SECONDS + 0.5
    assert sample.media_seconds == pytest.approx(9.0, abs=0.05)  # one whole GOP, above the floor
    assert sample.video_bps == pytest.approx(3_000_000, rel=0.02)


@pytest.mark.asyncio
async def test_stream_without_keyframe_flags_stops_at_the_target(prober, monkeypatch):
    """No random-access flags: alignment is impossible, so stop at the target as before."""
    profile = synth.Profile("no rai", video_bps=3_000_000)
    frames = [replace(frame, key=False) for frame in synth.frames_for(profile, 30.0)]
    data = synth.mux(frames).data
    schedule = Schedule(len(data), synth.media_seconds(frames), ttfb=0.3, burst_media_s=30.0)
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    read_seconds = (provider.closed_at - 0.3) * synth.media_seconds(frames)
    assert SAMPLE_SECONDS <= read_seconds <= SAMPLE_SECONDS + 0.5
    assert sample.media_seconds == pytest.approx(SAMPLE_SECONDS, abs=0.1)


@pytest.mark.asyncio
async def test_startup_delay_does_not_deflate_measured_bitrate(prober, monkeypatch):
    profile = synth.Profile("slow start", video_bps=4_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=4.0)
    attach(prober, monkeypatch, {"u": FakeProvider(data, schedule, prober._bitrate_clock)})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert legacy_wall_clock_bps(schedule, SAMPLE_SECONDS) < 4_000_000 * 0.7
    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    assert 5.0 <= sample.media_seconds < SAMPLE_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("rate_factor,expect_estimate", [(0.75, True), (0.4, False)])
async def test_wall_clock_cap_bounds_the_connection(prober, monkeypatch, rate_factor, expect_estimate):
    """A provider slower than real time never holds the probe past the sample duration."""
    profile = synth.Profile("slow provider", video_bps=3_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=1.35, rate_factor=rate_factor)
    provider = FakeProvider(data, schedule, prober._bitrate_clock)
    attach(prober, monkeypatch, {"u": provider})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    one_chunk = 65536 / schedule.rate
    assert SAMPLE_SECONDS <= provider.closed_at <= SAMPLE_SECONDS + one_chunk
    assert sample.download_throughput_bps is not None
    if expect_estimate:
        assert sample.video_bps == pytest.approx(3_000_000, rel=0.01)
        assert sample.media_seconds < SAMPLE_SECONDS
    else:
        assert sample.video_bps is None and sample.total_bps is None


@pytest.mark.asyncio
async def test_non_ts_stream_reports_throughput_only(prober, monkeypatch):
    playlist = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:6.0,\nseg1.ts\n" * 2000
    schedule = Schedule(len(playlist), 10, ttfb=0.2)
    attach(prober, monkeypatch, {"u": FakeProvider(playlist, schedule, prober._bitrate_clock)})

    sample = await prober._measure_stream_bitrate("u", user_agent="VLC")

    assert sample.video_bps is None and sample.total_bps is None and sample.media_seconds is None
    assert sample.download_throughput_bps is not None


@pytest.mark.asyncio
async def test_cancellation_propagates_and_closes_the_connection(prober, monkeypatch):
    profile = synth.Profile("stalled", video_bps=3_000_000)
    _, data, schedule = stream_fixture(profile, ttfb=0.3)
    provider = FakeProvider(data, schedule, prober._bitrate_clock, stall_after_chunks=3)
    attach(prober, monkeypatch, {"u": provider})

    task = asyncio.create_task(prober._measure_stream_bitrate("u", user_agent="VLC"))
    await asyncio.wait_for(provider.streaming.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.opened == provider.closed == 1


# --------------------------------------------------------------- persist, serialize, sort, health

FFPROBE_1080P = {
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                 "avg_frame_rate": "30000/1001", "r_frame_rate": "30000/1001"}],
    "format": {"format_name": "mpegts"},
}


async def probe(prober, stream_id, url):
    prober._bitrate_clock.now = 0.0
    return await prober.probe_stream(
        stream_id, url, f"stream {stream_id}",
        stream=unlimited_probe_stream(prober, stream_id, url),
    )


@pytest.fixture
def two_providers(prober, monkeypatch):
    """Provider A carries a better stream; provider B bursts on connect."""
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_1080P)
    prober._push_stats_to_dispatcharr = AsyncMock()
    _, honest, honest_schedule = stream_fixture(
        synth.Profile("A, 6 Mbps", video_bps=6_000_000), ttfb=1.35)
    _, bursty, bursty_schedule = stream_fixture(
        synth.Profile("B, 5 Mbps", video_bps=5_000_000), ttfb=0.3, burst_media_s=12.5)
    _, starved, starved_schedule = stream_fixture(
        synth.Profile("B, 1.6 Mbps", video_bps=1_600_000), ttfb=0.3, burst_media_s=12.5)
    providers = {
        "https://a.invalid/1.ts": FakeProvider(honest, honest_schedule, prober._bitrate_clock),
        "https://b.invalid/2.ts": FakeProvider(bursty, bursty_schedule, prober._bitrate_clock),
        "https://b.invalid/3.ts": FakeProvider(starved, starved_schedule, prober._bitrate_clock),
    }
    attach(prober, monkeypatch, providers)
    return providers


@pytest.mark.asyncio
async def test_persisted_fields_and_stats_api(prober, two_providers, async_client, test_engine):
    saved = await probe(prober, 2, "https://b.invalid/2.ts")
    assert saved["probe_status"] == "success"

    session = sessionmaker(bind=test_engine)()
    try:
        row = session.query(StreamStats).filter_by(stream_id=2).one()
        assert row.video_bitrate == pytest.approx(5_000_000, rel=0.01)
        assert row.video_bitrate < row.bitrate < row.video_bitrate * 1.12
        assert row.download_throughput_bps > 2 * row.bitrate
    finally:
        session.close()

    body = (await async_client.get("/api/stream-stats/2")).json()
    assert body["video_bitrate"] == row.video_bitrate
    assert body["bitrate"] == row.bitrate
    assert body["download_throughput_bps"] == row.download_throughput_bps


@pytest.mark.asyncio
async def test_smart_sort_ranks_media_bitrate_not_burst(prober, two_providers, async_client):
    await probe(prober, 1, "https://a.invalid/1.ts")
    await probe(prober, 2, "https://b.invalid/2.ts")
    with patch("routers.stream_stats.get_settings", return_value=DispatcharrSettings()):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [2, 1]}], "mode": "bitrate",
        })
    assert response.status_code == 200
    assert response.json()["results"][0]["sorted_stream_ids"] == [1, 2]


@pytest.mark.asyncio
async def test_low_bitrate_health_is_not_hidden_by_burst(prober, two_providers):
    saved = await probe(prober, 3, "https://b.invalid/3.ts")
    assert saved["video_bitrate"] < 1920 * 1080
    assert saved["download_throughput_bps"] > 1920 * 1080
    assert saved["is_low_bitrate"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", sorted({stream_id.split("_")[0] for stream_id in ROWS}))
async def test_paired_streams_rank_by_media_bitrate_through_the_probe(
    prober, monkeypatch, async_client, test_engine, channel,
):
    """The issue's paired rows, end to end: each stream joined mid-GOP on its
    own provider's delivery profile, probed, stored, and ranked by the real
    compute-sort route. Provider B's burst (about 12 media seconds) once read
    as +62% to +90%; the order must follow media-time truth instead."""
    prober._push_stats_to_dispatcharr = AsyncMock()
    rows = {provider: ROWS[f"{channel}_{provider}"] for provider in ("a", "b")}
    providers, legacy, video_hi = {}, {}, {}
    for provider, row in rows.items():
        profile = synth.profile_from_measurement(row)
        video_hi[provider] = synth.rolling_window_range(synth.frames_for(profile, 120), 10, kind="video")[1]
        _, data, schedule = joined_mid_gop(profile, ttfb=row["ttfb_s"], burst_media_s=row["burst_media_s"])
        providers[f"https://{provider}.invalid/{channel}.ts"] = FakeProvider(data, schedule, prober._bitrate_clock)
        legacy[provider] = legacy_wall_clock_bps(schedule, SAMPLE_SECONDS)
    attach(prober, monkeypatch, providers)

    saved = {}
    for stream_id, provider in ((1, "a"), (2, "b")):
        # ffprobe's metadata carries the burst-inflated figure: neither the
        # stored value nor the low-bitrate check may use it.
        prober._run_ffprobe = AsyncMock(return_value={
            **FFPROBE_1080P, "format": {"format_name": "mpegts", "bit_rate": str(int(legacy[provider]))},
        })
        # A floor above every 10 s window of the stream: a media-time
        # measurement is below it. Provider B's burst-inflated figure is
        # above it, so a check that used that figure would not flag.
        floor = video_hi[provider] * 1.05
        prober.low_bitrate_threshold = floor / (1920 * 1080)
        saved[provider] = await probe(prober, stream_id, f"https://{provider}.invalid/{channel}.ts")
        row = _row(test_engine, stream_id)
        assert row.bitrate_media_seconds >= SAMPLE_SECONDS
        assert row.is_low_bitrate is True
        if provider == "b":
            assert legacy[provider] > floor

    with patch("routers.stream_stats.get_settings", return_value=DispatcharrSettings()):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [1, 2]}], "mode": "bitrate",
        })
    order = response.json()["results"][0]["sorted_stream_ids"]

    truth_order = sorted((1, 2), key=lambda sid: -rows["ab"[sid - 1]]["truth_mbps"])
    assert order == truth_order
    # Neither stored value is above the stream's own highest 10 s window
    # (the old method read above it on every provider B stream).
    for provider in rows:
        assert saved[provider]["video_bitrate"] <= video_hi[provider] * 1.02


@pytest.mark.asyncio
async def test_reprobe_replaces_an_old_throughput_value(prober, monkeypatch, test_engine, async_client):
    """A stored wall-clock value is replaced by the next probe, even when that
    probe cannot measure media time (here: an HLS playlist URL)."""
    session = sessionmaker(bind=test_engine)()
    try:
        session.add(StreamStats(stream_id=4, probe_status="success", video_bitrate=14_980_000, bitrate=None))
        session.commit()
    finally:
        session.close()
    assert (await async_client.get("/api/stream-stats/4")).json()["video_bitrate"] == 14_980_000

    prober._run_ffprobe = AsyncMock(return_value={**FFPROBE_1080P, "format": {"format_name": "hls", "bit_rate": "5000000"}})
    prober._push_stats_to_dispatcharr = AsyncMock()
    playlist = b"#EXTM3U\n#EXTINF:6.0,\nseg.ts\n" * 100
    url = "https://c.invalid/4/index.m3u8"
    attach(prober, monkeypatch, {url: FakeProvider(playlist, Schedule(len(playlist), 1, ttfb=0.2), prober._bitrate_clock)})
    saved = await probe(prober, 4, url)

    assert saved["video_bitrate"] is None
    assert saved["bitrate"] == 5_000_000
    # One 2.9 kB chunk: too short a window to report a delivery rate.
    assert saved["download_throughput_bps"] is None
    assert (await async_client.get("/api/stream-stats/4")).json()["video_bitrate"] is None


def test_failed_probe_keeps_previous_measurements(prober):
    prober._save_probe_result(5, "s", FFPROBE_1080P, "success", None,
                              BitrateSample(video_bps=3_000_000, total_bps=3_300_000,
                                            download_throughput_bps=9_000_000, media_seconds=10.0))
    failed = prober._save_probe_result(5, "s", None, "failed", "Probe failed")
    assert failed["video_bitrate"] == 3_000_000
    assert failed["bitrate"] == 3_300_000
    assert failed["download_throughput_bps"] == 9_000_000


def test_bare_integer_measurement_is_rejected(prober):
    """The measurement is a structured sample; a bare number has no defined meaning."""
    with pytest.raises(TypeError):
        prober._save_probe_result(6, "s", FFPROBE_1080P, "success", None, 1234)


def test_serialization_default_is_none():
    assert StreamStats(stream_id=1).to_dict()["download_throughput_bps"] is None
    assert StreamStats(stream_id=1).to_dict()["bitrate_media_seconds"] is None


# --------------------------------------------------------------- review P-2: request failure

def refusing_provider(status: int):
    """A provider that refuses the separate bitrate GET (e.g. 509 on a one-connection account)."""

    @asynccontextmanager
    async def context(url, **_kwargs):
        class Response:
            def raise_for_status(self):
                request = httpx.Request("GET", "https://provider.invalid/refused")
                raise httpx.HTTPStatusError(
                    "refused", request=request, response=httpx.Response(status, request=request)
                )

        yield Response()

    return context


def _row(test_engine, stream_id):
    session = sessionmaker(bind=test_engine)()
    try:
        return session.query(StreamStats).filter_by(stream_id=stream_id).one()
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [509, 403])
async def test_request_failure_keeps_a_media_time_measurement(
    prober, two_providers, monkeypatch, test_engine, status
):
    first = await probe(prober, 2, "https://b.invalid/2.ts")
    assert first["bitrate_media_seconds"] >= SAMPLE_SECONDS

    monkeypatch.setattr("stream_prober.stream_request", refusing_provider(status))
    assert await prober._measure_stream_bitrate("https://b.invalid/2.ts", user_agent="VLC") is None
    second = await probe(prober, 2, "https://b.invalid/2.ts")

    assert second["probe_status"] == "success"
    for field in ("video_bitrate", "bitrate", "download_throughput_bps", "bitrate_media_seconds"):
        assert second[field] == first[field], field
    assert _row(test_engine, 2).video_bitrate == first["video_bitrate"]


@pytest.mark.asyncio
async def test_request_failure_clears_a_pre_fix_wall_clock_value(prober, monkeypatch, test_engine):
    """An old row (wall-clock video_bitrate, no throughput, no media span) is not kept."""
    session = sessionmaker(bind=test_engine)()
    try:
        session.add(StreamStats(stream_id=8, probe_status="success", video_bitrate=14_980_000))
        session.commit()
    finally:
        session.close()
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_1080P)
    prober._push_stats_to_dispatcharr = AsyncMock()
    monkeypatch.setattr("stream_prober.stream_request", refusing_provider(509))

    saved = await probe(prober, 8, "https://b.invalid/8.ts")

    assert saved["video_bitrate"] is None
    assert saved["bitrate_media_seconds"] is None


@pytest.mark.asyncio
async def test_unusable_sample_clears_a_media_time_measurement(prober, two_providers, monkeypatch):
    """Bytes arrived but carried no usable timestamps: the old value is cleared, as before."""
    first = await probe(prober, 2, "https://b.invalid/2.ts")
    assert first["video_bitrate"] is not None
    playlist = b"#EXTM3U\n#EXTINF:6.0,\nseg.ts\n" * 6000  # several 64 kB chunks
    attach(prober, monkeypatch, {"https://b.invalid/2.ts": FakeProvider(
        playlist, Schedule(len(playlist), 10, ttfb=0.2), prober._bitrate_clock)})

    second = await probe(prober, 2, "https://b.invalid/2.ts")

    assert second["video_bitrate"] is None
    assert second["bitrate"] is None
    assert second["bitrate_media_seconds"] is None
    assert second["download_throughput_bps"] is not None
