"""GH-1029: media-time bitrate estimator over MPEG-TS bytes.

The estimator divides bytes by the video DTS span they cover, so how fast the
provider delivered them (a connect burst, a slow start) cannot move the
result. Fixtures come from ``tests/fixtures/mpegts_synth.py`` parameterised by
the reporter's measurements in ``tests/fixtures/gh1029_bitrate_measurements.json``;
ground truth uses the issue's methodology (ES bytes over the media DTS span,
rolling 10 s windows for the VBR range).
"""

import random

import pytest

from media_bitrate import (
    MAX_TIMESTAMP_SEGMENTS,
    PLAYBACK_HOLD_TICKS,
    TsMediaBitrateEstimator,
)
from tests.fixtures import mpegts_synth as synth

ROWS = synth.load_measurements()


def estimate(data: bytes, *, chunk: int = 65536, min_media_seconds: float = 5.0):
    estimator = TsMediaBitrateEstimator()
    for offset in range(0, len(data), chunk):
        estimator.feed(data[offset:offset + chunk])
    return estimator.result(min_media_seconds=min_media_seconds)


def test_constant_rate_is_exact_for_video_and_total():
    profile = synth.Profile("cbr", video_bps=4_000_000, audio_bps=128_000)
    frames = synth.frames_for(profile, 12.1)
    muxed = synth.mux(frames)
    result = estimate(muxed.data)

    assert result is not None
    assert result.keyframe_aligned is True
    assert result.segments == 1
    # Whole GOPs: video ES bytes over the keyframe-to-keyframe DTS span.
    assert result.video_bps == pytest.approx(4_000_000, rel=0.005)
    # Total is every TS byte between the same keyframes: video + audio + PES/TS
    # framing + PSI. It must exceed video + audio and stay within TS overhead.
    keys = [i for i, f in enumerate(frames) if f.kind == "video" and f.key]
    first, last = keys[0], keys[-1]
    span = (frames[last].dts - frames[first].dts) / synth.CLOCK_HZ
    expected_total = (muxed.positions[last] - muxed.positions[first]) * 8 / span
    assert result.total_bps == pytest.approx(expected_total, rel=0.005)
    assert 4_128_000 < result.total_bps < 4_128_000 * 1.08
    assert result.media_seconds == pytest.approx(span, abs=0.001)


@pytest.mark.parametrize("stream_id", sorted(ROWS))
def test_vbr_estimate_lands_in_the_streams_own_10s_range(stream_id):
    """Issue methodology: a 10 s media-time sample sits inside the 10 s window range."""
    frames = synth.frames_for(synth.profile_from_measurement(ROWS[stream_id]), 120)
    lo, hi = synth.rolling_window_range(frames, 10, kind="video")
    first_ten = [f for f in frames if f.dts < frames[0].dts + 10.2 * synth.CLOCK_HZ]
    result = estimate(synth.mux(first_ten).data)

    assert result is not None
    assert lo * 0.98 <= result.video_bps <= hi * 1.02
    assert result.total_bps > result.video_bps


@pytest.mark.parametrize("chunk", [1, 187, 188, 189, 4096, 65536])
def test_result_is_independent_of_chunk_boundaries(chunk):
    frames = synth.frames_for(synth.Profile("chunks", video_bps=300_000, audio_bps=32_000), 6.1)
    data = synth.mux(frames).data
    reference = estimate(data)
    assert estimate(data, chunk=chunk) == reference


def test_media_seconds_grows_as_bytes_arrive():
    frames = synth.frames_for(synth.Profile("growth", video_bps=1_000_000), 8.1)
    data = synth.mux(frames).data
    estimator = TsMediaBitrateEstimator()
    seen = []
    for offset in range(0, len(data), 65536):
        estimator.feed(data[offset:offset + 65536])
        seen.append(estimator.media_seconds)
    assert seen == sorted(seen)
    assert seen[-1] == pytest.approx(8.0, abs=0.05)


def test_all_timestamps_missing_gives_no_estimate():
    frames = synth.strip_timestamps(synth.frames_for(synth.Profile("bare", video_bps=2_000_000), 12))
    assert estimate(synth.mux(frames).data) is None


def test_some_timestamps_missing_keeps_bytes_attributed():
    """A PES without PTS/DTS still counts its bytes between the timestamped ones."""
    profile = synth.Profile("partial", video_bps=3_000_000, audio_bps=0)
    frames = synth.strip_timestamps(synth.frames_for(profile, 12.1), every=3)
    result = estimate(synth.mux(frames).data)
    assert result is not None
    assert result.video_bps == pytest.approx(3_000_000, rel=0.02)


@pytest.mark.parametrize("delta", [3600 * synth.CLOCK_HZ, -40 * synth.CLOCK_HZ, 2 * synth.CLOCK_HZ])
def test_discontinuity_gap_is_excluded_from_the_span(delta):
    """A forward jump over 1 s, or any backward jump, starts a new segment."""
    profile = synth.Profile("jump", video_bps=3_000_000, audio_bps=0)
    frames = synth.frames_for(profile, 14.1)
    frames = synth.shift_after(frames, frames[0].dts + 7 * synth.CLOCK_HZ, delta)
    result = estimate(synth.mux(frames).data)
    assert result is not None
    assert result.segments == 2
    assert result.video_bps == pytest.approx(3_000_000, rel=0.03)
    assert result.media_seconds < 14.1


def test_33_bit_timestamp_wrap_is_unwrapped():
    profile = synth.Profile(
        "wrap", video_bps=3_000_000, audio_bps=0,
        start_dts=synth.PTS_WRAP - 5 * synth.CLOCK_HZ,
    )
    result = estimate(synth.mux(synth.frames_for(profile, 12.1)).data)
    assert result is not None
    assert result.segments == 1
    assert result.video_bps == pytest.approx(3_000_000, rel=0.005)


def test_resynchronises_after_junk_bytes():
    profile = synth.Profile("junk", video_bps=3_000_000, audio_bps=0)
    data = synth.mux(synth.frames_for(profile, 12.1)).data
    cut = 188 * 3000 + 57
    damaged = data[:cut] + bytes(random.Random(5).randrange(256) for _ in range(1000)) + data[cut:]
    result = estimate(damaged)
    assert result is not None
    assert result.video_bps == pytest.approx(3_000_000, rel=0.03)


@pytest.mark.parametrize("payload", [
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg1.ts\n" * 3,
    bytes(random.Random(7).randrange(256) for _ in range(200_000)),
    b"\x47" + b"\0" * 65535,
    b"",
])
def test_non_ts_input_gives_no_estimate(payload):
    assert estimate(payload, min_media_seconds=0.01) is None


def test_below_the_media_floor_gives_no_estimate():
    frames = synth.frames_for(synth.Profile("short", video_bps=2_000_000), 4.1)
    data = synth.mux(frames).data
    assert estimate(data, min_media_seconds=5.0) is None
    assert estimate(data, min_media_seconds=3.0) is not None


def test_long_gop_falls_back_to_the_unaligned_span_when_alignment_misses_the_floor():
    """Review P-1: 8.5 s of media with a 4.5 s GOP aligns to only 4.5 s.

    The aligned span covers more than half the segment but is under the 5 s
    floor, so the estimate must use the whole 8.5 s rather than return None.
    """
    profile = synth.Profile("long gop", video_bps=3_000_000, audio_bps=0, gop_seconds=4.5)
    result = estimate(synth.mux(synth.frames_for(profile, 8.5)).data, min_media_seconds=5.0)
    assert result is not None
    assert result.keyframe_aligned is False
    assert result.media_seconds == pytest.approx(8.47, abs=0.05)
    # Two I-frames in an unaligned 8.5 s window: within a GOP's weight of the rate.
    assert result.video_bps == pytest.approx(3_000_000, rel=0.15)


def test_alignment_is_kept_when_it_clears_the_floor():
    profile = synth.Profile("short gop", video_bps=3_000_000, audio_bps=0, gop_seconds=2.0)
    result = estimate(synth.mux(synth.frames_for(profile, 8.5)).data, min_media_seconds=5.0)
    assert result.keyframe_aligned is True
    assert result.media_seconds == pytest.approx(8.008, abs=0.01)


def test_window_seconds_is_the_whole_gop_span_after_a_mid_gop_join():
    """Bead 0m06f.6.4: a live join lands mid-GOP; the partial GOPs at either
    edge are not measured, so the measured window is shorter than the media."""
    profile = synth.Profile("joined", video_bps=3_000_000, audio_bps=0, gop_seconds=2.0)
    frames = synth.frames_for(profile, 30.0)
    muxed = synth.mux(frames)
    join = 25  # video only: frame index == video frame index
    estimator = fed(muxed.data[muxed.positions[join]:muxed.positions[join + 301]])

    assert estimator.media_seconds == pytest.approx(10.0, abs=0.01)
    assert estimator.window_seconds == pytest.approx(8.008, abs=0.01)
    result = estimator.result(min_media_seconds=5.0)
    assert result.keyframe_aligned is True
    assert result.media_seconds == pytest.approx(estimator.window_seconds)


def test_window_seconds_without_keyframe_flags_is_the_whole_span():
    profile = synth.Profile("no rai", video_bps=3_000_000, audio_bps=0)
    frames = [synth.Frame(f.kind, f.dts, f.size, False) for f in synth.frames_for(profile, 10.1)]
    estimator = fed(synth.mux(frames).data)
    assert estimator.media_seconds == pytest.approx(10.04, abs=0.01)
    assert estimator.window_seconds == pytest.approx(estimator.media_seconds)


def test_null_packets_count_in_total_only():
    profile = synth.Profile("nulls", video_bps=2_000_000, audio_bps=0)
    frames = synth.frames_for(profile, 12.1)
    plain = estimate(synth.mux(frames).data)
    padded_data = synth.mux(frames, null_every=5).data
    padded = estimate(padded_data)
    null_packets = sum(
        1 for i in range(0, len(padded_data), 188) if padded_data[i + 1:i + 3] == b"\x1f\xff"
    )
    assert null_packets > 100
    assert padded.video_bps == plain.video_bps
    assert padded.total_bps > plain.total_bps


def test_timestamp_chaos_is_bounded():
    """Every frame its own segment: give up instead of growing without bound."""
    profile = synth.Profile("chaos", video_bps=1_000_000, audio_bps=0, fps=10)
    frames = synth.frames_for(profile, 60)
    chaotic = [
        synth.Frame(f.kind, f.dts + (i % 2) * 10 * synth.CLOCK_HZ, f.size, f.key)
        for i, f in enumerate(frames)
    ]
    assert len(chaotic) > MAX_TIMESTAMP_SEGMENTS
    estimator = TsMediaBitrateEstimator()
    estimator.feed(synth.mux(chaotic).data)
    assert estimator.result(min_media_seconds=0.01) is None
    assert estimator.segment_count <= MAX_TIMESTAMP_SEGMENTS + 1


# --------------------------------------------------------------- playback time (bead q8gcm)

def fed(data: bytes, *, chunk: int = 65536) -> TsMediaBitrateEstimator:
    estimator = TsMediaBitrateEstimator()
    for offset in range(0, len(data), chunk):
        estimator.feed(data[offset:offset + chunk])
    return estimator


@pytest.mark.parametrize("fps", [0.25, 0.5, 0.9])
def test_video_under_one_fps_has_playback_time(fps):
    """Review L1 (GH-1056): frames more than 1 s apart split every segment, so
    ``media_seconds`` stays 0, but a player still shows each frame until the
    next one is due. ``playback_seconds`` counts that time."""
    profile = synth.Profile("slideshow", video_bps=200_000, fps=fps, gop_seconds=1 / fps, audio_bps=0)
    frames = synth.frames_for(profile, 20.0)
    estimator = fed(synth.mux(frames).data)
    assert estimator.media_seconds == 0.0
    # The span of the frames received plus the hold on the last one.
    assert estimator.playback_seconds == pytest.approx(len(frames) / fps, rel=0.01)


def test_playback_time_matches_media_time_at_normal_frame_rates():
    profile = synth.Profile("normal", video_bps=3_000_000)
    estimator = fed(synth.mux(synth.frames_for(profile, 12.0)).data)
    one_frame = 1001 / 30000
    assert estimator.playback_seconds == pytest.approx(estimator.media_seconds + one_frame, abs=0.002)


def test_playback_time_before_two_video_timestamps_is_zero():
    """One frame says nothing about how long it is shown."""
    profile = synth.Profile("one frame", video_bps=3_000_000, audio_bps=0)
    frames = synth.frames_for(profile, 0.034)[:1]
    estimator = fed(synth.mux(frames).data)
    assert estimator.timed is True
    assert estimator.playback_seconds == 0.0


@pytest.mark.parametrize("delta", [3600 * synth.CLOCK_HZ, -40 * synth.CLOCK_HZ])
def test_playback_time_skips_a_jump_beyond_a_frame_hold(delta):
    """A backward step, or a forward step longer than any frame is held, is a
    discontinuity: it adds no playback time."""
    assert PLAYBACK_HOLD_TICKS == 10 * synth.CLOCK_HZ
    profile = synth.Profile("jump", video_bps=3_000_000, audio_bps=0)
    frames = synth.frames_for(profile, 14.1)
    frames = synth.shift_after(frames, frames[0].dts + 7 * synth.CLOCK_HZ, delta)
    estimator = fed(synth.mux(frames).data)
    assert estimator.playback_seconds == pytest.approx(14.1, abs=0.1)


def test_video_on_a_new_pid_counts_as_activity_but_is_not_measured():
    """Confirmation review (bead q8gcm): a mid-stream video PID change."""
    profile = synth.Profile("remux", video_bps=3_000_000, audio_bps=0)
    frames = synth.frames_for(profile, 6.0)
    muxed = synth.mux(frames)
    cut = muxed.positions[len(frames) // 2]
    data = bytearray(muxed.data)
    for offset in range(cut - cut % 188, len(data), 188):
        if ((data[offset + 1] & 0x1F) << 8 | data[offset + 2]) == synth.VIDEO_PID:
            data[offset + 1] = (data[offset + 1] & 0xE0) | 0x02
            data[offset + 2] = 0x00
    before = fed(bytes(data[:cut]))
    after = fed(bytes(data))
    assert after.video_bytes == before.video_bytes
    assert after.playback_seconds == pytest.approx(before.playback_seconds, abs=0.05)
    assert after.video_activity_bytes > before.video_activity_bytes + 1_000_000
    assert after.video_pid_changed is True and before.video_pid_changed is False
