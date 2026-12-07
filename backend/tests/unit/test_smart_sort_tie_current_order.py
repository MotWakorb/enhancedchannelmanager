"""Smart Sort ties keep the channel's current order (GH #1065, bead qjb3e).

Streams that tie on every chosen criterion (or on equal points) keep their
current relative order instead of being re-ordered by stream ID, so an admin's
manual reorder survives the next probe when no criterion distinguishes them.
Covered at every Smart Sort call site: the shared evaluator, the post-probe
auto-reorder (prober), the compute-sort endpoint, and Channel Pipeline rules.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from channel_pipeline_engine import _reorder_streams_for_rule, _smart_sort_streams
from models import StreamStats
from smart_sort_evaluator import (
    PointRule,
    StreamFacts,
    sort_streams,
    sort_streams_by_points,
    sort_streams_by_priority,
)
from stream_prober import StreamProber, smart_sort_streams


def _facts(stream_id: int, height: int = 1080, **overrides) -> StreamFacts:
    values = {
        "probe_succeeded": True,
        "resolution_height": height,
        "video_bitrate": 5_000_000,
        "bitrate": 6_000_000,
        "framerate": 30.0,
        "failed": False,
        "black_screen": False,
        "low_fps": False,
    }
    values.update(overrides)
    return StreamFacts(stream_id=stream_id, **values)


# --- Shared evaluator -----------------------------------------------------


def test_priority_ties_keep_input_order():
    streams = [_facts(30), _facts(10), _facts(20)]

    assert sort_streams_by_priority(streams, ["resolution"]) == [30, 10, 20]
    assert sort_streams_by_priority(streams, []) == [30, 10, 20]


def test_priority_criteria_still_outrank_current_order():
    streams = [_facts(30, 720), _facts(20, 1080), _facts(10, 1080)]

    assert sort_streams_by_priority(streams, ["resolution"]) == [20, 10, 30]


def test_priority_health_bucket_ties_keep_current_order():
    streams = [
        _facts(5, probe_succeeded=False, failed=True),
        _facts(1),
        _facts(4, probe_succeeded=False, failed=True),
        _facts(9, black_screen=True),
        _facts(2, black_screen=True),
    ]

    # Default category order puts the failed bucket above black screen.
    assert sort_streams_by_priority(streams, ["resolution"]) == [1, 5, 4, 9, 2]


def test_unstable_category_composes_with_current_order_ties():
    # Current order interleaves two unstable streams with two healthy ones;
    # every stream ties on resolution.
    streams = [_facts(8, unstable=True), _facts(3), _facts(6, unstable=True), _facts(1)]

    # Deprioritized: healthy first, unstable below; each group keeps current order.
    assert sort_streams_by_priority(
        streams, ["resolution"], deprioritize_unstable=True
    ) == [3, 1, 8, 6]
    # Not deprioritized: unstable is no category, so all four tie on current order.
    assert sort_streams_by_priority(
        streams, ["resolution"], deprioritize_unstable=False
    ) == [8, 3, 6, 1]
    # A criterion still outranks the category tie-break within the unstable group.
    streams[2] = _facts(6, 2160, unstable=True)
    assert sort_streams_by_priority(
        streams, ["resolution"], deprioritize_unstable=True
    ) == [3, 1, 6, 8]


def test_points_ties_keep_input_order():
    streams = [_facts(30, 1080), _facts(20, 720), _facts(10, 1080)]
    rules = [PointRule("resolution", ">=", 1080, 5)]

    assert sort_streams_by_points(streams, rules) == [30, 10, 20]
    assert sort_streams_by_points(streams, []) == [30, 20, 10]


def test_explicit_current_order_ranks_ties_independent_of_input_order():
    current = [20, 30, 10]
    for streams in (
        [_facts(10), _facts(20), _facts(30)],
        [_facts(30), _facts(10), _facts(20)],
    ):
        for strategy in ("priority", "points"):
            assert sort_streams(
                streams,
                strategy=strategy,
                priority_criteria=["resolution"],
                current_order=current,
            ) == [20, 30, 10]


def test_streams_without_a_current_position_follow_tied_streams_by_id():
    streams = [_facts(50), _facts(40), _facts(30), _facts(7, 720), _facts(20)]
    current = [30, 20]

    for strategy in ("priority", "points"):
        assert sort_streams(
            streams,
            strategy=strategy,
            priority_criteria=["resolution"],
            point_rules=[PointRule("resolution", ">=", 1080, 1)],
            current_order=current,
        ) == [30, 20, 40, 50, 7]


def test_manual_swap_of_tied_streams_survives_a_resort():
    facts = {sid: _facts(sid, h) for sid, h in ((1, 1080), (2, 720), (3, 1080), (4, 720))}
    first = sort_streams_by_priority([facts[s] for s in (1, 2, 3, 4)], ["resolution"])
    assert first == [1, 3, 2, 4]

    manual = [3, 1, 4, 2]  # admin swapped each tied pair
    assert sort_streams_by_priority([facts[s] for s in manual], ["resolution"]) == manual


def test_sort_is_idempotent_so_a_resort_makes_no_change():
    streams = [_facts(4, 720), _facts(9), _facts(2, 2160), _facts(1)]
    once = sort_streams_by_priority(streams, ["resolution"])
    by_id = {f.stream_id: f for f in streams}

    assert sort_streams_by_priority([by_id[s] for s in once], ["resolution"]) == once


# --- Prober (post-probe auto-reorder) -------------------------------------


def _stat(stream_id: int, resolution: str = "1920x1080") -> SimpleNamespace:
    return SimpleNamespace(
        stream_id=stream_id,
        stream_name=f"Stream {stream_id}",
        probe_status="success",
        resolution=resolution,
        bitrate=5_000_000,
        video_bitrate=None,
        bitrate_media_seconds=None,
        fps=30.0,
        video_codec="h264",
        audio_channels=2,
        is_black_screen=False,
        is_low_fps=False,
        is_low_bitrate=False,
    )


def test_prober_smart_sort_keeps_tied_streams_in_channel_order():
    stats = {30: _stat(30), 10: _stat(10), 20: _stat(20, "1280x720")}

    assert smart_sort_streams([30, 20, 10], stats) == [30, 10, 20]


@pytest.mark.parametrize("strategy", ["priority", "points"])
@pytest.mark.asyncio
async def test_post_probe_reorder_does_not_rewrite_a_manual_tie_order(strategy):
    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [{"id": 1, "name": "Manual", "streams": [20, 10]}],
        "next": None,
    }
    client.get_channel.return_value = {"streams": [20, 10]}
    prober = StreamProber(
        client=client,
        stream_sort_strategy=strategy,
        stream_sort_point_rules=(
            (PointRule("resolution", "gte", 1080, 10),) if strategy == "points" else ()
        ),
    )
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value.all.return_value = [
        _stat(20), _stat(10),
    ]

    with patch("stream_prober.get_session", return_value=session), patch(
        "stream_prober.journal.log_entry"
    ):
        reordered = await prober._auto_reorder_channels()

    assert reordered == []
    client.update_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_probe_reorder_keeps_tie_order_while_applying_criteria():
    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [{"id": 1, "name": "Mixed", "streams": [30, 20, 10]}],
        "next": None,
    }
    prober = StreamProber(client=client)
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value.all.return_value = [
        _stat(30, "1280x720"), _stat(20), _stat(10),
    ]

    with patch("stream_prober.get_session", return_value=session), patch(
        "stream_prober.journal.log_entry"
    ):
        await prober._auto_reorder_channels_for_streams([10])

    client.update_channel.assert_awaited_once_with(1, {"streams": [20, 10, 30]})


# --- compute-sort endpoint ------------------------------------------------


@pytest.fixture
def endpoint_settings():
    mock = MagicMock()
    mock.stream_sort_priority = ["resolution", "bitrate", "framerate"]
    mock.stream_sort_enabled = {"resolution": True, "bitrate": True, "framerate": True}
    mock.stream_sort_strategy = "priority"
    mock.stream_sort_point_rules = []
    mock.stream_sort_tie_order = "current_order"
    mock.m3u_account_priorities = {}
    mock.deprioritize_failed_streams = True
    mock.deprioritize_low_bitrate = False
    return mock


@pytest.mark.asyncio
async def test_compute_sort_keeps_manual_tie_order_unchanged(
    async_client, test_session, endpoint_settings
):
    for sid in (1, 2, 3):
        test_session.add(StreamStats(
            stream_id=sid,
            stream_name=f"Stream {sid}",
            resolution="1920x1080" if sid != 2 else "1280x720",
            bitrate=5_000_000,
            fps="30",
            probe_status="success",
        ))
    test_session.commit()

    with patch("routers.stream_stats.get_settings", return_value=endpoint_settings):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [
                {"channel_id": 1, "stream_ids": [3, 1, 2]},
                {"channel_id": 2, "stream_ids": [2, 3, 1]},
            ],
            "mode": "smart",
        })

    assert response.status_code == 200
    first, second = response.json()["results"]
    assert first == {"channel_id": 1, "sorted_stream_ids": [3, 1, 2], "changed": False}
    assert second == {"channel_id": 2, "sorted_stream_ids": [3, 1, 2], "changed": True}


# --- Channel Pipeline Smart Sort ------------------------------------------


def _pipeline_settings(strategy="priority"):
    settings = MagicMock()
    settings.stream_sort_priority = ["resolution", "bitrate", "framerate"]
    settings.stream_sort_enabled = {"resolution": True, "bitrate": True, "framerate": True}
    settings.m3u_account_priorities = {}
    settings.deprioritize_failed_streams = True
    settings.deprioritize_black_screen = True
    settings.deprioritize_low_fps = True
    settings.deprioritize_low_bitrate = False
    settings.failed_stream_sort_order = ["failed", "black_screen", "low_fps"]
    settings.stream_sort_strategy = strategy
    settings.stream_sort_point_rules = []
    settings.stream_sort_tie_order = "current_order"
    return settings


def _stats_dict(stream_id, resolution="1920x1080"):
    return {
        "stream_id": stream_id,
        "stream_name": f"Stream {stream_id}",
        "resolution": resolution,
        "fps": "30",
        "bitrate": 5_000_000,
        "probe_status": "success",
        "is_black_screen": False,
        "is_low_fps": False,
    }


@pytest.mark.parametrize("strategy", ["priority", "points"])
def test_pipeline_smart_sort_keeps_tied_streams_in_channel_order(strategy):
    stats = {30: _stats_dict(30), 10: _stats_dict(10), 20: _stats_dict(20, "1280x720")}
    settings = _pipeline_settings(strategy)
    rule = SimpleNamespace(stream_sort_field="smart_sort", stream_sort_order="asc")

    expected = [30, 10, 20] if strategy == "priority" else [30, 20, 10]
    assert _smart_sort_streams([30, 20, 10], stats, {}, settings=settings) == expected
    assert _reorder_streams_for_rule(
        [30, 20, 10], rule, stats, {}, "pipeline", settings
    ) == expected


def test_pipeline_smart_sort_without_settings_keeps_tie_order():
    stats = {3: _stats_dict(3), 1: _stats_dict(1), 2: _stats_dict(2, "1280x720")}

    assert _smart_sort_streams([3, 2, 1], stats, {}) == [3, 1, 2]
