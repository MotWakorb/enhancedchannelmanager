"""Playback Probe sample length vs. the unstable minimum exposure (review round 1, M2).

The window keeps three complete samples and a stream stays unclassified
below 600 s played. With 1-3 minute samples the window could never reach
600 s, so streams stayed "unknown" forever without any message.
Bead enhancedchannelmanager-0m06f.6.5.
"""
import logging

import pytest

from routers.tasks import TASK_PARAMETER_SCHEMAS
from stream_prober import StreamProber
from tasks import playback_probe
from tasks.playback_probe import MIN_SAMPLE_MINUTES, WINDOW_SIZE, PlaybackProbeTask


def _schema(name):
    [entry] = [p for p in TASK_PARAMETER_SCHEMAS["playback_probe"]["parameters"] if p["name"] == name]
    return entry


def test_three_minimum_length_samples_always_reach_the_minimum_exposure():
    # Worst complete sample: the run accepts a clean exit up to the grace
    # period short of the sample length.
    shortest_complete = MIN_SAMPLE_MINUTES * 60 - playback_probe.SAMPLE_DEADLINE_GRACE_SECONDS
    assert WINDOW_SIZE * shortest_complete >= StreamProber.PLAYBACK_MIN_EXPOSURE_SECONDS


def test_schema_minimum_is_the_task_minimum():
    assert MIN_SAMPLE_MINUTES == 4
    assert _schema("sample_minutes")["min"] == MIN_SAMPLE_MINUTES
    assert _schema("sample_minutes")["default"] >= MIN_SAMPLE_MINUTES


async def _create_schedule(async_client, test_session, parameters):
    from models import ScheduledTask

    if not test_session.query(ScheduledTask).filter_by(task_id="playback_probe").first():
        test_session.add(ScheduledTask(
            task_id="playback_probe", task_name="Playback Probe",
            description="Playback Probe", enabled=True, schedule_type="manual",
        ))
        test_session.commit()
    return await async_client.post(
        "/api/tasks/playback_probe/schedules",
        json={"schedule_type": "daily", "schedule_time": "04:00", "parameters": parameters},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [1, 3])
async def test_schedule_with_too_short_sample_is_rejected(async_client, test_session, minutes):
    response = await _create_schedule(async_client, test_session, {"sample_minutes": minutes})

    assert response.status_code == 422
    assert "Sample Length must be at least 4 minutes" in response.text


@pytest.mark.asyncio
async def test_schedule_with_too_long_budget_is_rejected(async_client, test_session):
    response = await _create_schedule(async_client, test_session, {"run_budget_minutes": 721})

    assert response.status_code == 422
    assert "Run Budget must be between 1 and 720 minutes" in response.text


@pytest.mark.asyncio
async def test_schedule_with_minimum_sample_is_accepted(async_client, test_session):
    response = await _create_schedule(
        async_client, test_session, {"sample_minutes": 4, "run_budget_minutes": 60},
    )

    assert response.status_code == 200, response.text


@pytest.mark.parametrize("stored, effective", [(1, 4), (3, 4), (4, 4), (None, 5), (30, 30)])
def test_stored_short_sample_is_clamped_up_at_runtime(stored, effective, caplog):
    task = PlaybackProbeTask()
    task.update_config({"sample_minutes": stored})
    with caplog.at_level(logging.WARNING):
        assert task._effective_sample_minutes() == effective
    assert ("raised to the 4-minute minimum" in caplog.text) is (stored is not None and stored < 4)
