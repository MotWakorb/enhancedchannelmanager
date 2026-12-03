"""GH-1056: Smart Sort's stalled health category and points criterion.

A stream whose bitrate sample stalled (``StreamStats.is_stalled``) is a
Priority health category, off by default like low bitrate and unstable (the
stall rule is throughput-based, so ECM-side slowness can flag a healthy
stream), and a boolean Points criterion like unstable.
"""

import pytest

from config import DispatcharrSettings
from models import StreamStats
from smart_sort_evaluator import (
    PointRule,
    StreamFacts,
    evaluate_points,
    health_deprioritization_category,
    health_deprioritization_label,
    health_deprioritization_reason,
    sort_streams,
)


def _facts(**kw):
    return StreamFacts(**{"probe_succeeded": True, "resolution_height": 1080, "bitrate": 5_000_000, **kw})


ALL_ON = dict(strategy="priority", deprioritize_failed=True, deprioritize_black_screen=True,
              deprioritize_low_fps=True, deprioritize_low_bitrate=True, deprioritize_unstable=True,
              deprioritize_stalled=True)


def test_category_and_reason():
    assert health_deprioritization_category(_facts(stream_id=1, stalled=True), **ALL_ON) == "stalled"
    assert health_deprioritization_category(_facts(stream_id=1, stalled=False), **ALL_ON) is None
    assert health_deprioritization_category(_facts(stream_id=1, stalled=None), **ALL_ON) is None
    # A failed probe outranks a stall verdict from an earlier sample.
    assert health_deprioritization_category(_facts(stream_id=1, stalled=True, failed=True), **ALL_ON) == "failed"
    # A stall is the stronger verdict on a stream that also reads low quality.
    assert health_deprioritization_category(_facts(stream_id=1, stalled=True, low_fps=True), **ALL_ON) == "stalled"
    facts = _facts(stream_id=1, stalled=True)
    assert health_deprioritization_reason(facts, "stalled", "success") == "stalled"
    assert health_deprioritization_label("stalled") == "stalled during bitrate sample"


def test_category_is_off_by_default():
    defaults = {key: value for key, value in ALL_ON.items() if key != "deprioritize_stalled"}
    assert health_deprioritization_category(_facts(stream_id=1, stalled=True), **defaults) is None
    facts = [_facts(stream_id=1, resolution_height=2160, stalled=True), _facts(stream_id=2)]
    assert sort_streams(facts, strategy="priority", priority_criteria=["resolution"]) == [1, 2]
    assert sort_streams(facts, strategy="priority", priority_criteria=["resolution"],
                        deprioritize_stalled=True) == [2, 1]


@pytest.mark.parametrize("global_gate,toggle,expected", [
    (True, True, [2, 1]),
    (True, False, [1, 2]),
    (False, True, [1, 2]),
])
def test_priority_gates(global_gate, toggle, expected):
    facts = [_facts(stream_id=1, resolution_height=2160, stalled=True), _facts(stream_id=2, stalled=False)]
    assert sort_streams(facts, strategy="priority", priority_criteria=["resolution"],
                        deprioritize_failed=global_gate, deprioritize_stalled=toggle) == expected


def test_default_order_places_stalled_last_and_custom_order_moves_it():
    # When enabled, stalled sits last in the default order, below failed.
    facts = [_facts(stream_id=1, stalled=True), _facts(stream_id=2, failed=True), _facts(stream_id=3)]
    assert sort_streams(facts, strategy="priority", deprioritize_stalled=True) == [3, 2, 1]
    assert sort_streams(facts, strategy="priority", deprioritize_stalled=True,
                        failed_stream_sort_order=["stalled", "failed"]) == [3, 1, 2]
    # A stored order that predates the category gets it appended.
    assert sort_streams(facts, strategy="priority", deprioritize_stalled=True,
                        failed_stream_sort_order=["failed", "black_screen", "low_fps", "low_bitrate", "unstable"]) == [3, 2, 1]


def test_stalled_streams_tie_on_current_order():
    streams = [_facts(stream_id=8, stalled=True), _facts(stream_id=3), _facts(stream_id=6, stalled=True), _facts(stream_id=1)]
    assert sort_streams(streams, strategy="priority", priority_criteria=["resolution"],
                        deprioritize_stalled=True) == [3, 1, 8, 6]
    assert sort_streams(streams, strategy="priority", priority_criteria=["resolution"]) == [8, 3, 6, 1]


@pytest.mark.parametrize("value", [True, False])
def test_points_is_explicit_boolean_only(value):
    assert evaluate_points(_facts(stream_id=1, stalled=value), [PointRule("stalled", "eq", value, -10)]) == -10
    assert evaluate_points(_facts(stream_id=1, stalled=value), [PointRule("stalled", "eq", not value, -10)]) == 0
    assert evaluate_points(_facts(stream_id=1, stalled=None), [PointRule("stalled", "eq", value, -10)]) == 0


def test_points_mode_never_applies_the_priority_category():
    facts = [_facts(stream_id=1, stalled=True), _facts(stream_id=2)]
    assert sort_streams(facts, strategy="points", point_rules=[]) == [1, 2]


def test_settings_default_and_stored_order_migration():
    settings = DispatcharrSettings()
    assert settings.deprioritize_stalled is False
    assert settings.failed_stream_sort_order[-1] == "stalled"
    legacy = DispatcharrSettings(failed_stream_sort_order=["unstable", "failed", "black_screen", "low_fps", "low_bitrate"])
    assert legacy.failed_stream_sort_order == ["unstable", "failed", "black_screen", "low_fps", "low_bitrate", "stalled"]
    rule = DispatcharrSettings(stream_sort_strategy="points", stream_sort_point_rules=[
        {"criterion": "stalled", "operator": "eq", "value": True, "points": -50}])
    assert rule.stream_sort_point_rules[0].criterion == "stalled"


@pytest.mark.parametrize("strategy", ["priority", "points"])
def test_smart_sort_adapters_agree(strategy):
    from channel_pipeline_engine import _smart_sort_streams
    from config import stream_sort_point_rules_for_evaluator
    from stream_prober import smart_sort_streams
    settings = DispatcharrSettings(
        deprioritize_stalled=True, stream_sort_strategy=strategy,
        stream_sort_point_rules=[{"criterion": "stalled", "operator": "eq", "value": True, "points": -50}],
    )
    stats = {
        1: StreamStats(stream_id=1, probe_status="success", resolution="3840x2160", bitrate=8_000_000, is_stalled=True),
        2: StreamStats(stream_id=2, probe_status="success", resolution="1920x1080", bitrate=5_000_000, is_stalled=False),
    }
    expected = [2, 1]
    assert smart_sort_streams(list(stats), stats, deprioritize_stalled=True, stream_sort_strategy=strategy,
                              stream_sort_point_rules=stream_sort_point_rules_for_evaluator(settings)) == expected
    assert _smart_sort_streams(list(stats), {sid: row.to_dict() for sid, row in stats.items()}, {}, settings=settings) == expected
