"""Review P-3 (0m06f.6.4): a media-time bitrate outranks a metadata-only one.

A stream ECM could not measure in media time (HLS, a refused bitrate request,
under 5 s of media, or a row stored before GH-1029) only has ffprobe metadata,
which is often the declared peak. Comparing that number with a measured
average let an HLS stream declaring 5.0 Mbps jump above a TS stream measured
at 4.8 Mbps. The Bitrate criterion and the Channel Pipeline ``smart_sort``
tie-breaker now rank measured streams first; measured streams compare on the
measured video rate, metadata-only streams compare among themselves.

"Measured" is ``StreamStats.bitrate_media_seconds IS NOT NULL``: the probe
writes it only together with a media-time bitrate.
"""

from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from channel_pipeline_engine import _smart_sort_streams, _sort_key
from channel_pipeline_evaluator import StreamContext
from config import DispatcharrSettings
from models import StreamStats
from smart_sort_evaluator import StreamFacts, sort_streams
from stream_prober import smart_sort_streams

# The reviewer's modelled case plus two metadata-only streams.
ROWS = [
    # TS, measured: video 4.8 Mbps over 10 s of media.
    dict(stream_id=1, video_bitrate=4_800_000, bitrate=5_100_000,
         download_throughput_bps=11_000_000, bitrate_media_seconds=10.0),
    # HLS, metadata only: declared 5.0 Mbps.
    dict(stream_id=2, video_bitrate=None, bitrate=5_000_000),
    # Metadata only, higher declared video rate.
    dict(stream_id=3, video_bitrate=6_000_000, bitrate=None),
    # Pre-GH-1029 row: wall-clock value in video_bitrate, no media span.
    dict(stream_id=4, video_bitrate=14_980_000, bitrate=None),
    # TS, measured lower.
    dict(stream_id=5, video_bitrate=3_000_000, bitrate=3_300_000,
         download_throughput_bps=3_400_000, bitrate_media_seconds=9.5),
]
EXPECTED = [1, 5, 4, 3, 2]


def _stats():
    return {
        row["stream_id"]: StreamStats(probe_status="success", resolution="1920x1080",
                                      is_black_screen=False, is_low_fps=False,
                                      is_low_bitrate=False, **row)
        for row in ROWS
    }


def test_evaluator_ranks_measured_first():
    facts = [
        StreamFacts(1, probe_succeeded=True, video_bitrate=4_800_000, bitrate=5_100_000, bitrate_measured=True),
        StreamFacts(2, probe_succeeded=True, bitrate=5_000_000),
    ]
    assert sort_streams(facts, strategy="priority", priority_criteria=["bitrate"]) == [1, 2]


def test_prober_smart_sort_ranks_measured_first():
    stats = _stats()
    assert smart_sort_streams(
        [2, 3, 4, 5, 1], stats,
        stream_sort_priority=["bitrate"], stream_sort_enabled={"bitrate": True},
    ) == EXPECTED


def test_pipeline_smart_sort_ranks_measured_first():
    stats = {sid: row.to_dict() for sid, row in _stats().items()}
    settings = DispatcharrSettings(stream_sort_priority=["bitrate"], stream_sort_enabled={"bitrate": True})
    assert _smart_sort_streams([2, 3, 4, 5, 1], stats, {}, settings=settings) == EXPECTED


@pytest.mark.asyncio
async def test_compute_sort_endpoint_ranks_measured_first(test_engine, async_client):
    session = sessionmaker(bind=test_engine)()
    try:
        session.add_all(_stats().values())
        session.commit()
    finally:
        session.close()
    with patch("routers.stream_stats.get_settings", return_value=DispatcharrSettings()):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [2, 3, 4, 5, 1]}], "mode": "bitrate",
        })
    assert response.status_code == 200
    assert response.json()["results"][0]["sorted_stream_ids"] == EXPECTED


def test_pipeline_smart_sort_tie_breaker_ranks_measured_first():
    """channel_pipeline_engine._sort_key("smart_sort"): resolution, then bitrate."""
    stats = {sid: row.to_dict() for sid, row in _stats().items()}
    contexts = [
        StreamContext.from_dispatcharr_stream({"id": sid, "name": f"s{sid}"}, stream_stats=stats[sid])
        for sid in [2, 3, 4, 5, 1]
    ]
    ordered = sorted(contexts, key=lambda c: _sort_key(c, "smart_sort"))
    assert [c.m3u_position for c in ordered] == EXPECTED


def test_points_rules_still_read_metadata_for_unmeasured_streams():
    """Points thresholds are absolute; an unmeasured stream still has a value to compare."""
    from smart_sort_evaluator import PointRule, evaluate_points

    facts = StreamFacts(2, probe_succeeded=True, bitrate=5_000_000)
    assert evaluate_points(facts, [PointRule("bitrate", "gt", 4_000_000, 10)]) == 10
