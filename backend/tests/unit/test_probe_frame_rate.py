"""GH-1028: the probe stores the measured average frame rate, not the nominal one.

ffprobe's ``r_frame_rate`` is the lowest rate that represents every timestamp
exactly, which for live IPTV is often a multiple of the real rate (100, 240) or
the interlaced field rate (50 for 1080i25). ``avg_frame_rate`` is the mean of
the frames ffprobe read. The probe must prefer a valid average, fall back to
``r_frame_rate`` only when the average is missing, zero or malformed, and keep
rational precision (24000/1001 is 23.976, not 23.98).

The fixture set is ``tests/fixtures/gh1028_ffprobe_frame_rates.json``; its
``_provenance`` field says which cases are reporter captures and which are
representative shapes.
"""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from config import DispatcharrSettings
from models import StreamStats
from stream_prober import StreamProber, smart_sort_streams

FIXTURE = Path(__file__).parents[1] / "fixtures" / "gh1028_ffprobe_frame_rates.json"
CASES = {case["id"]: case for case in json.loads(FIXTURE.read_text())["cases"]}


def _video(case_id: str) -> dict:
    return next(s for s in CASES[case_id]["ffprobe"]["streams"] if s["codec_type"] == "video")


@pytest.fixture
def prober(test_engine, monkeypatch, tmp_path):
    monkeypatch.setattr("stream_prober.get_session", sessionmaker(bind=test_engine))
    monkeypatch.setattr("stream_prober.PROBE_HISTORY_FILE", tmp_path / "probe_history.json")
    return StreamProber(MagicMock(), low_fps_threshold=20)


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_parse_prefers_valid_measured_average(prober, case_id):
    """Every fixture case parses to its recorded expectation."""
    case = CASES[case_id]
    assert prober._parse_fps(_video(case_id)) == case["expected_fps"]


@pytest.mark.parametrize(
    "case_id", sorted(c for c in CASES if CASES[c]["expected_source"] == "r_frame_rate")
)
def test_fallback_to_nominal_rate_is_explicit_and_logged(prober, case_id, caplog):
    """A missing, zero or malformed average falls back to r_frame_rate, and says so."""
    with caplog.at_level(logging.DEBUG, logger="stream_prober"):
        assert prober._parse_fps(_video(case_id)) == CASES[case_id]["expected_fps"]
    assert any("falling back to r_frame_rate" in r.getMessage() for r in caplog.records)


def test_divergent_rates_are_logged_for_diagnosis(prober, caplog):
    with caplog.at_level(logging.DEBUG, logger="stream_prober"):
        prober._parse_fps(_video("reporter_stream_c_720p"))
    messages = [r.getMessage() for r in caplog.records]
    assert any("r_frame_rate=240/1" in m and "avg_frame_rate=30000/1001" in m for m in messages)


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_persisted_fps_and_low_fps_classification(prober, test_engine, case_id):
    """compute -> persist: the stored row carries the measured rate and its low-FPS flag."""
    case = CASES[case_id]
    result = prober._save_probe_result(7, case_id, case["ffprobe"], "success", None)

    expected = case["expected_fps"]
    expected_text = None if expected is None else str(expected)
    assert result["fps"] == expected_text
    session = sessionmaker(bind=test_engine)()
    try:
        row = session.query(StreamStats).filter_by(stream_id=7).one()
        assert row.fps == expected_text
        assert row.is_low_fps is (expected is not None and expected < 20)
    finally:
        session.close()


def test_low_fps_stream_no_longer_hidden_by_nominal_rate(prober):
    """GH-1028 impact 2: an inflated r_frame_rate never fell below the threshold."""
    result = prober._save_probe_result(
        7, "low", CASES["low_fps_hidden_by_nominal_rate"]["ffprobe"], "success", None
    )
    assert result["fps"] == "15.0"
    assert result["is_low_fps"] is True


@pytest.mark.asyncio
async def test_stats_api_serves_measured_rate(prober, async_client):
    """persist -> serialize: GET /api/stream-stats/{id} returns the measured rate."""
    prober._save_probe_result(7, "C", CASES["reporter_stream_c_720p"]["ffprobe"], "success", None)
    response = await async_client.get("/api/stream-stats/7")
    assert response.status_code == 200
    assert response.json()["fps"] == "29.97"
    assert response.json()["is_low_fps"] is False


@pytest.mark.asyncio
async def test_stored_values_change_only_on_reprobe(prober, async_client, test_engine):
    """A value stored by an older ECM stays until the stream is probed again."""
    session = sessionmaker(bind=test_engine)()
    try:
        session.add(StreamStats(stream_id=7, stream_name="C", probe_status="success", fps="240.0"))
        session.commit()
    finally:
        session.close()
    assert (await async_client.get("/api/stream-stats/7")).json()["fps"] == "240.0"

    prober._save_probe_result(7, "C", CASES["reporter_stream_c_720p"]["ffprobe"], "success", None)
    assert (await async_client.get("/api/stream-stats/7")).json()["fps"] == "29.97"


def _persist_sort_fixture(prober):
    # 1: GH-1028 stream C (nominal 240, real 29.97)
    # 2: a genuine 59.94 stream (both fields agree)
    # 3: GH-1028 stream A (nominal 100, real 60)
    prober._save_probe_result(1, "C", CASES["reporter_stream_c_720p"]["ffprobe"], "success", None)
    genuine = json.loads(json.dumps(CASES["reporter_stream_e_720p_second_probe"]["ffprobe"]))
    genuine["streams"][0]["avg_frame_rate"] = "60000/1001"
    prober._save_probe_result(2, "genuine 59.94", genuine, "success", None)
    prober._save_probe_result(3, "A", CASES["reporter_stream_a_1080p"]["ffprobe"], "success", None)


def test_smart_sort_framerate_orders_by_measured_rate(prober, test_engine):
    """persist -> sort: the framerate criterion ranks the real rates."""
    _persist_sort_fixture(prober)
    session = sessionmaker(bind=test_engine)()
    try:
        stats_map = {row.stream_id: row for row in session.query(StreamStats).all()}
    finally:
        session.close()
    assert smart_sort_streams(
        [1, 2, 3], stats_map,
        stream_sort_priority=["framerate"], stream_sort_enabled={"framerate": True},
    ) == [3, 2, 1]


def test_pipeline_smart_sort_framerate_orders_by_measured_rate(prober, test_engine):
    """The Channel Pipeline adapter reads the same serialized rows."""
    from channel_pipeline_engine import _smart_sort_streams

    _persist_sort_fixture(prober)
    session = sessionmaker(bind=test_engine)()
    try:
        stats = {row.stream_id: row.to_dict() for row in session.query(StreamStats).all()}
    finally:
        session.close()
    settings = DispatcharrSettings(
        stream_sort_priority=["framerate"], stream_sort_enabled={"framerate": True},
    )
    assert _smart_sort_streams([1, 2, 3], stats, {}, settings=settings) == [3, 2, 1]


@pytest.mark.asyncio
async def test_compute_sort_endpoint_orders_by_measured_rate(prober, async_client):
    """persist -> API sort: POST /api/stream-stats/compute-sort mode=framerate."""
    _persist_sort_fixture(prober)
    with patch("routers.stream_stats.get_settings", return_value=DispatcharrSettings()):
        response = await async_client.post("/api/stream-stats/compute-sort", json={
            "channels": [{"channel_id": 1, "stream_ids": [1, 2, 3]}],
            "mode": "framerate",
        })
    assert response.status_code == 200
    assert response.json()["results"][0]["sorted_stream_ids"] == [3, 2, 1]
