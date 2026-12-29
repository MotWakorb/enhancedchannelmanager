"""Bead 0m06f.6.8: HLS streams are measured in media time from their segments.

Before this, an HLS playlist URL gave the probe's bitrate sample no media
timestamps (the body is a text playlist), so the stream kept ffprobe's
declared peak and ranked below every measured TS stream. The probe now reads
the playlist, follows at most one master->media hop (first listed variant),
fetches a bounded run of MPEG-TS segments one at a time, and feeds them to the
same media-time estimator the TS path uses.

A fake origin serves synthetic playlists and MPEG-TS segments
(``tests/fixtures/mpegts_synth.py``) against the prober's injected clock. No
test sleeps on that clock and nothing contacts a network.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

import hls_playlist
import stream_prober as prober_module
from config import DispatcharrSettings
from media_bitrate import BitrateSample
from security.ssrf import SSRFError
from stream_prober import PROBE_SCHEME_DOWNGRADE, StreamProber
from tests.conftest import unlimited_probe_stream
from tests.fixtures import mpegts_synth as synth

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

SAMPLE_SECONDS = 10
EDGE = "https://edge.invalid/live/chan/"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Origin:
    """Serves byte resources by URL; advances the probe clock as bytes arrive."""

    def __init__(self, clock: FakeClock, *, link_bps: float = 80_000_000, ttfb: float = 0.05):
        self.clock = clock
        self.link_bps = link_bps
        self.ttfb = ttfb
        self.resources: dict[str, dict] = {}
        self.requests: list[str] = []
        self.policies: list = []
        self.open = 0
        self.max_open = 0
        self.opened = 0
        self.closed = 0
        self.bytes_served = 0
        self.stalled = asyncio.Event()

    def add(self, url, data=b"", *, status=200, final_url=None, stall_after_chunks=None, error=None, ttfb=None):
        self.resources[url] = dict(data=data, status=status, final_url=final_url,
                                   stall_after_chunks=stall_after_chunks, error=error, ttfb=ttfb)

    def stream_request(self, url, **kwargs):
        origin = self
        self.requests.append(url)
        self.policies.append(kwargs.get("scheme_downgrade"))
        resource = self.resources.get(url) or dict(data=b"", status=404, final_url=None,
                                                   stall_after_chunks=None, error=None, ttfb=None)

        class Response:
            extensions = {"ssrf_logical_url": resource["final_url"] or url}

            def raise_for_status(self):
                if resource["status"] >= 400:
                    request = httpx.Request("GET", "https://edge.invalid/redacted")
                    raise httpx.HTTPStatusError(
                        "refused", request=request,
                        response=httpx.Response(resource["status"], request=request))

            async def aiter_bytes(self, chunk_size=65536):
                chunk_size = chunk_size or 65536  # unbuffered: one 64 KiB network read
                data = resource["data"]
                for index, offset in enumerate(range(0, len(data), chunk_size)):
                    if resource["stall_after_chunks"] is not None and index >= resource["stall_after_chunks"]:
                        origin.stalled.set()
                        await asyncio.Event().wait()
                    chunk = data[offset:offset + chunk_size]
                    origin.clock.now += len(chunk) * 8 / origin.link_bps
                    origin.bytes_served += len(chunk)
                    yield chunk
                    await asyncio.sleep(0)

        @asynccontextmanager
        async def context():
            if resource["error"] is not None:
                raise resource["error"]
            origin.opened += 1
            origin.open += 1
            origin.max_open = max(origin.max_open, origin.open)
            origin.clock.now += origin.ttfb if resource["ttfb"] is None else resource["ttfb"]
            try:
                yield Response()
            finally:
                origin.open -= 1
                origin.closed += 1

        return context()


def make_prober(test_engine, monkeypatch, tmp_path, sample_seconds=SAMPLE_SECONDS):
    monkeypatch.setattr("stream_prober.get_session", sessionmaker(bind=test_engine))
    monkeypatch.setattr("stream_prober.PROBE_HISTORY_FILE", tmp_path / "probe_history.json")
    probe = StreamProber(MagicMock(), bitrate_sample_duration=sample_seconds)
    probe._bitrate_clock = FakeClock()
    return probe


@pytest.fixture
def prober(test_engine, monkeypatch, tmp_path):
    return make_prober(test_engine, monkeypatch, tmp_path)


@pytest.fixture
def origin(prober, monkeypatch):
    fake = Origin(prober._bitrate_clock)
    monkeypatch.setattr("stream_prober.stream_request", fake.stream_request)
    return fake


def cbr_segments(video_bps=4_000_000, media_seconds=60.0, segment_seconds=6.0, **profile):
    frames = synth.frames_for(synth.Profile("hls", video_bps=video_bps, **profile), media_seconds)
    return synth.hls_segments(frames, segment_seconds)


def publish(origin, base, segments, *, name="seg{}.ts", endlist=False, header_tags=(), playlist="index.m3u8"):
    """Serve ``segments`` under ``base`` and return the playlist URL."""
    entries = []
    for index, (data, duration) in enumerate(segments):
        uri = name.format(index)
        origin.add(base + uri, data)
        entries.append((uri, duration))
    url = base + playlist
    origin.add(url, synth.media_playlist(entries, endlist=endlist, header_tags=header_tags))
    return url


def segment_requests(origin):
    return [u for u in origin.requests if not u.endswith(".m3u8")]


# --------------------------------------------------------------- measure

@pytest.mark.asyncio
async def test_media_playlist_is_measured_from_segments_in_media_time(prober, origin):
    url = publish(origin, EDGE, cbr_segments())

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert isinstance(sample, BitrateSample)
    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    assert sample.video_bps < sample.total_bps < sample.video_bps * 1.12
    assert sample.media_seconds >= SAMPLE_SECONDS
    # Delivery rate stays separate: the fake link is 80 Mbps.
    assert sample.download_throughput_bps > 2 * sample.total_bps
    # Newest segments of the live window, oldest of them first, one at a time.
    assert segment_requests(origin) == [EDGE + "seg7.ts", EDGE + "seg8.ts"]
    assert origin.max_open == 1
    assert origin.opened == origin.closed
    # Every fetch, playlist and segment alike, carries the probe's outbound policy.
    assert origin.policies and all(p is PROBE_SCHEME_DOWNGRADE for p in origin.policies)


@pytest.mark.asyncio
async def test_segments_are_read_until_whole_gops_cover_the_duration(prober, origin):
    """Bead 0m06f.6.4: a 3 s GOP in 6 s segments has keyframes at 0, 3, 6, 9
    and 12 s of the sample. Stopping at 10 s of raw media measured the 9 s of
    whole GOPs up to the keyframe at 9 s; the sample now reads into the next
    segment for the keyframe at 12 s, so the whole GOPs cover the duration."""
    url = publish(origin, EDGE, cbr_segments(gop_seconds=3.0))

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample.media_seconds >= SAMPLE_SECONDS
    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    assert segment_requests(origin) == [EDGE + "seg7.ts", EDGE + "seg8.ts", EDGE + "seg9.ts"]
    assert origin.max_open == 1


@pytest.mark.asyncio
async def test_vbr_rows_land_inside_their_own_window_range(prober, origin):
    """Same truth as the TS burst test: inside the stream's own 10 s VBR range."""
    rows = synth.load_measurements()
    for stream_id in sorted(rows):
        profile = synth.profile_from_measurement(rows[stream_id])
        frames = synth.frames_for(profile, 60.0)
        base = f"https://edge.invalid/{stream_id}/"
        url = publish(origin, base, synth.hls_segments(frames, 6.0))

        sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

        long_run = synth.frames_for(profile, 120)
        lo, hi = synth.rolling_window_range(long_run, 10, kind="video")
        assert lo * 0.98 <= sample.video_bps <= hi * 1.02, stream_id


@pytest.mark.asyncio
async def test_relative_uris_resolve_against_the_final_playlist_url(prober, origin):
    """After a redirect, segment URIs are relative to where the playlist was served."""
    segments = cbr_segments(media_seconds=24.0)
    final = "https://cdn2.invalid/a/b/index.m3u8?sig=1"
    uris = ["s0.ts?sig=1", "../c/s1.ts", "/root/s2.ts", "https://cdn3.invalid/s3.ts"]
    resolved = ["https://cdn2.invalid/a/b/s0.ts?sig=1", "https://cdn2.invalid/a/c/s1.ts",
                "https://cdn2.invalid/root/s2.ts", "https://cdn3.invalid/s3.ts"]
    for target, (data, _) in zip(resolved, segments):
        origin.add(target, data)
    playlist = synth.media_playlist(list(zip(uris, [d for _, d in segments])))
    origin.add("https://portal.invalid/play/42", playlist, final_url=final)

    sample = await prober._measure_stream_bitrate("https://portal.invalid/play/42", user_agent="VLC")

    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    # Newest three cover 10 s plus one segment of margin; two reach the target.
    assert origin.requests == ["https://portal.invalid/play/42", *resolved[1:3]]


@pytest.mark.asyncio
async def test_master_playlist_follows_the_first_variant_once(prober, origin):
    low = publish(origin, EDGE + "low/", cbr_segments(video_bps=2_500_000))
    high = publish(origin, EDGE + "high/", cbr_segments(video_bps=6_000_000))
    master = EDGE + "master.m3u8"
    origin.add(master, synth.master_playlist([("low/index.m3u8", 2_800_000), ("high/index.m3u8", 6_500_000)]))

    sample = await prober._measure_stream_bitrate(master, user_agent="VLC")

    assert sample.video_bps == pytest.approx(2_500_000, rel=0.01)
    assert origin.requests[:2] == [master, low]
    assert high not in origin.requests
    assert not any("/high/" in u for u in origin.requests)


@pytest.mark.asyncio
async def test_a_master_inside_a_master_is_not_followed(prober, origin):
    master = EDGE + "master.m3u8"
    origin.add(master, synth.master_playlist([("inner.m3u8", 1)]))
    origin.add(EDGE + "inner.m3u8", synth.master_playlist([("deeper.m3u8", 1)]))

    sample = await prober._measure_stream_bitrate(master, user_agent="VLC")

    assert sample is not None and sample.video_bps is None and sample.media_seconds is None
    assert origin.requests == [master, EDGE + "inner.m3u8"]


# --------------------------------------------------------------- fall back to declared peak

@pytest.mark.asyncio
@pytest.mark.parametrize("tag", [
    '#EXT-X-KEY:METHOD=AES-128,URI="https://keys.invalid/k.bin"',
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k.bin"',
])
async def test_encrypted_playlist_fetches_no_key_and_no_segment(prober, origin, tag):
    url = publish(origin, EDGE, cbr_segments(), header_tags=(tag,))

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample is not None and sample.video_bps is None and sample.total_bps is None
    assert origin.requests == [url]


@pytest.mark.asyncio
async def test_fmp4_playlist_is_not_sampled(prober, origin):
    url = publish(origin, EDGE, cbr_segments(), name="seg{}.m4s", header_tags=('#EXT-X-MAP:URI="init.mp4"',))

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample.video_bps is None
    assert origin.requests == [url]


@pytest.mark.asyncio
async def test_segments_without_ts_timestamps_fall_back(prober, origin):
    fake_fmp4 = [(b"\x00\x00\x00\x18ftypisom" + bytes(400_000), 6.0) for _ in range(5)]
    url = publish(origin, EDGE, fake_fmp4, name="seg{}.mp4")

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample is not None
    assert sample.video_bps is None and sample.total_bps is None and sample.media_seconds is None
    assert origin.max_open == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", ["file:///etc/passwd", "ftp://edge.invalid/s.ts", "data:video/mp2t;base64,R0A="])
async def test_non_http_segment_uri_is_never_requested(prober, origin, uri):
    segments = cbr_segments(media_seconds=24.0)
    for index, (data, _) in enumerate(segments):
        origin.add(EDGE + f"seg{index}.ts", data)
    entries = [(f"seg{i}.ts", d) for i, (_, d) in enumerate(segments)] + [(uri, 6.0)]
    url = EDGE + "index.m3u8"
    origin.add(url, synth.media_playlist(entries))

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample.video_bps is None
    assert origin.requests == [url]


@pytest.mark.asyncio
async def test_oversized_playlist_is_not_parsed(prober, origin, monkeypatch):
    monkeypatch.setattr(hls_playlist, "MAX_PLAYLIST_BYTES", 256)
    url = publish(origin, EDGE, cbr_segments())

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample is not None and sample.video_bps is None
    assert origin.requests == [url]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [509, 403, 404])
async def test_refused_segment_request_is_a_request_failure(prober, origin, status):
    """Like a refused TS request (review P-2): None, so a prior measurement is kept."""
    url = publish(origin, EDGE, cbr_segments())
    origin.resources[EDGE + "seg7.ts"]["status"] = status

    assert await prober._measure_stream_bitrate(url, user_agent="VLC") is None
    assert segment_requests(origin) == [EDGE + "seg7.ts"]


@pytest.mark.asyncio
async def test_guard_refusal_of_a_segment_is_a_request_failure(prober, origin):
    url = publish(origin, EDGE, cbr_segments())
    origin.resources[EDGE + "seg7.ts"]["error"] = SSRFError("Destination is not allowed")

    assert await prober._measure_stream_bitrate(url, user_agent="VLC") is None


@pytest.mark.asyncio
async def test_a_later_segment_failure_keeps_what_was_measured(prober, origin):
    url = publish(origin, EDGE, cbr_segments())
    origin.resources[EDGE + "seg8.ts"]["status"] = 404

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    assert 5.0 <= sample.media_seconds < SAMPLE_SECONDS
    assert segment_requests(origin) == [EDGE + "seg7.ts", EDGE + "seg8.ts"]


# --------------------------------------------------------------- bounds

@pytest.mark.asyncio
async def test_segment_count_is_capped(test_engine, monkeypatch, tmp_path):
    prober = make_prober(test_engine, monkeypatch, tmp_path, sample_seconds=30)
    origin = Origin(prober._bitrate_clock)
    monkeypatch.setattr("stream_prober.stream_request", origin.stream_request)
    url = publish(origin, EDGE, cbr_segments(media_seconds=120.0, segment_seconds=1.0, gop_seconds=1.0))

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert len(segment_requests(origin)) == hls_playlist.MAX_SAMPLE_SEGMENTS
    assert sample.video_bps == pytest.approx(4_000_000, rel=0.01)
    assert sample.media_seconds < 30


@pytest.mark.asyncio
async def test_sample_bytes_are_capped(prober, origin, monkeypatch):
    segments = cbr_segments()
    monkeypatch.setattr(hls_playlist, "MAX_SAMPLE_BYTES", len(segments[0][0]) // 2)
    url = publish(origin, EDGE, segments)

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    playlist_bytes = len(origin.resources[url]["data"])
    assert origin.bytes_served - playlist_bytes <= hls_playlist.MAX_SAMPLE_BYTES + 65536
    assert segment_requests(origin) == [EDGE + "seg7.ts"]
    assert sample.video_bps is None  # about 3 s of media: under the 5 s floor


@pytest.mark.asyncio
async def test_wall_clock_deadline_covers_playlist_and_segments(prober, origin):
    """A slow origin is cut off at the same deadline as a TS sample."""
    origin.link_bps = 3_000_000  # slower than the stream's own rate
    url = publish(origin, EDGE, cbr_segments())

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    one_chunk = 65536 * 8 / origin.link_bps
    assert prober._bitrate_clock.now <= SAMPLE_SECONDS + one_chunk + origin.ttfb
    assert sample is not None


@pytest.mark.asyncio
async def test_no_segment_is_fetched_after_the_deadline(prober, origin):
    origin.ttfb = SAMPLE_SECONDS  # the playlist alone uses the whole budget
    url = publish(origin, EDGE, cbr_segments())

    sample = await prober._measure_stream_bitrate(url, user_agent="VLC")

    assert origin.requests == [url]
    assert sample is not None and sample.video_bps is None


@pytest.mark.asyncio
async def test_stalled_segment_is_bounded_in_real_time(prober, origin, monkeypatch):
    monkeypatch.setattr(prober_module, "HLS_DEADLINE_GRACE_SECONDS", 0.05)
    url = publish(origin, EDGE, cbr_segments())
    origin.resources[url]["ttfb"] = SAMPLE_SECONDS - 0.1
    origin.ttfb = 0.0
    origin.resources[EDGE + "seg7.ts"]["stall_after_chunks"] = 1

    sample = await asyncio.wait_for(prober._measure_stream_bitrate(url, user_agent="VLC"), timeout=5)

    assert sample is not None and sample.video_bps is None
    # Stall detection is MPEG-TS only: an HLS segment's silence is not timed
    # against playback (GH-1056, unchanged by bead q8gcm).
    assert sample.stalled is False
    assert origin.opened == origin.closed


@pytest.mark.asyncio
async def test_cancellation_stops_segment_fetching(prober, origin):
    url = publish(origin, EDGE, cbr_segments())
    origin.resources[EDGE + "seg7.ts"]["stall_after_chunks"] = 2

    task = asyncio.create_task(prober._measure_stream_bitrate(url, user_agent="VLC"))
    await asyncio.wait_for(origin.stalled.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert segment_requests(origin) == [EDGE + "seg7.ts"]
    assert origin.opened == origin.closed


# --------------------------------------------------------------- persist and rank

FFPROBE_HLS_1080P = {
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                 "avg_frame_rate": "30000/1001", "tags": {"variant_bitrate": "9000000"}}],
    "format": {"format_name": "hls", "bit_rate": "9000000"},
}


async def probe(prober, stream_id, url):
    prober._bitrate_clock.now = 0.0
    return await prober.probe_stream(
        stream_id, url, f"stream {stream_id}",
        stream=unlimited_probe_stream(prober, stream_id, url),
    )


@pytest.mark.asyncio
async def test_probe_persists_an_hls_measurement_and_ranks_it(prober, origin, async_client):
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_HLS_1080P)
    prober._push_stats_to_dispatcharr = AsyncMock()
    hls = publish(origin, EDGE, cbr_segments(video_bps=6_000_000))
    ts_data = synth.mux(synth.frames_for(synth.Profile("ts", video_bps=5_000_000), 24.0)).data
    origin.add("https://ts.invalid/2.ts", ts_data)

    saved = await probe(prober, 1, hls)
    await probe(prober, 2, "https://ts.invalid/2.ts")

    # The declared 9 Mbps peak is replaced by the measured rate.
    assert saved["video_bitrate"] == pytest.approx(6_000_000, rel=0.01)
    assert saved["bitrate_media_seconds"] >= SAMPLE_SECONDS
    assert saved["stream_type"] == "HLS"
    with patch("routers.stream_stats.get_settings", return_value=DispatcharrSettings()):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [2, 1]}], "mode": "bitrate",
        })
    assert response.json()["results"][0]["sorted_stream_ids"] == [1, 2]


@pytest.mark.asyncio
async def test_refused_segments_keep_the_previous_hls_measurement(prober, origin):
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_HLS_1080P)
    prober._push_stats_to_dispatcharr = AsyncMock()
    url = publish(origin, EDGE, cbr_segments())
    first = await probe(prober, 3, url)
    assert first["bitrate_media_seconds"] is not None

    for index in range(10):
        origin.resources[EDGE + f"seg{index}.ts"]["status"] = 509
    second = await probe(prober, 3, url)

    for field in ("video_bitrate", "bitrate", "bitrate_media_seconds"):
        assert second[field] == first[field], field


@pytest.mark.asyncio
async def test_unmeasurable_hls_keeps_todays_declared_peak(prober, origin):
    prober._run_ffprobe = AsyncMock(return_value=FFPROBE_HLS_1080P)
    prober._push_stats_to_dispatcharr = AsyncMock()
    url = publish(origin, EDGE, cbr_segments(), header_tags=('#EXT-X-KEY:METHOD=AES-128,URI="k"',))

    saved = await probe(prober, 4, url)

    assert saved["probe_status"] == "success"
    assert saved["bitrate"] == 9_000_000
    assert saved["bitrate_media_seconds"] is None
