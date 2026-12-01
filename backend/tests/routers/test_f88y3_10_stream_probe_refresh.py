"""bead enhancedchannelmanager-f88y3.10, PO decision (DEFAULTED, PO to review):
a ``stream_probe`` run or schedule a non-admin requests skips the M3U refresh.

WHY. With ``refresh_m3us_before_probe`` on, the ``stream_probe`` task makes
Dispatcharr re-fetch every provider playlist before probing
(``tasks/stream_probe.py`` passed ``skip_m3u_refresh=False`` unconditionally).
A non-admin could run it, schedule it, or turn on its legacy task-level
schedule, which bypasses the admin gate on ``POST /api/m3u/refresh``. Probing
stays open to non-admins, as with ``POST /api/stream-stats/probe/all``.

HOW. The task router records the requester's role in the task parameter
``requested_by_non_admin``, on every write a non-admin makes: a run (merged
with the schedule's own parameters when the run names one), a schedule create
or update, and the task-level config. The task skips the refresh when it is
set, and its result says so and why. A run or schedule an admin requests does
not carry the key, so it refreshes as before; the task resets the flag for any
run that does not carry it, so a stamp left in the task-level config only
reaches the legacy task-level schedule, which that config drives.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import database
import task_registry
from auth import ResolveIsAdminIfEnabled, ResolveIsMcpServicePrincipalIfEnabled
from models import ScheduledTask, TaskSchedule
from task_engine import TaskEngine
from tasks.stream_probe import StreamProbeTask

FLAG = "requested_by_non_admin"


def _override(app, *, is_admin: bool):
    async def _admin() -> bool:
        return is_admin

    async def _mcp() -> bool:
        return False

    app.dependency_overrides[ResolveIsAdminIfEnabled.dependency] = _admin
    app.dependency_overrides[ResolveIsMcpServicePrincipalIfEnabled.dependency] = _mcp

    def _cleanup():
        app.dependency_overrides.pop(ResolveIsAdminIfEnabled.dependency, None)
        app.dependency_overrides.pop(ResolveIsMcpServicePrincipalIfEnabled.dependency, None)

    return _cleanup


def _prober(refresh_before_probe=True) -> SimpleNamespace:
    return SimpleNamespace(
        refresh_m3us_before_probe=refresh_before_probe,
        _probing_in_progress=False,
        _probe_progress_total=0,
        _probe_progress_current=0,
        _probe_progress_status="completed",
        _probe_progress_current_stream="",
        _probe_progress_success_count=0,
        _probe_progress_failed_count=0,
        _probe_progress_skipped_count=0,
        _probe_progress_black_screen_count=0,
        _probe_progress_low_fps_count=0,
        _probe_progress_low_bitrate_count=0,
        _probe_success_streams=[],
        _probe_failed_streams=[],
        probe_timeout=30,
        max_concurrent_probes=3,
        auto_reorder_after_probe=True,
        client=SimpleNamespace(get_channel_groups=AsyncMock(return_value=[])),
        probe_all_streams=AsyncMock(return_value={"status": "completed"}),
        cancel_probe=MagicMock(),
        _failure_breakdown=MagicMock(return_value=[]),
    )


def _skips(prober) -> list[bool]:
    return [c.kwargs["skip_m3u_refresh"] for c in prober.probe_all_streams.await_args_list]


# ---------------------------------------------------------------------------
# The task: the flag decides, and the result says why
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_flagged_run_skips_the_refresh_and_says_why():
    prober = _prober()
    task = StreamProbeTask()
    task.set_prober(prober)
    task.update_config({FLAG: True})

    result = await task.execute()

    assert _skips(prober) == [True]
    assert result.details["m3u_refresh_skipped"] is True
    assert "administrator access" in result.details["m3u_refresh_skipped_reason"]
    assert "M3U refresh skipped" in result.message


@pytest.mark.asyncio
async def test_an_unflagged_run_refreshes_and_says_nothing():
    prober = _prober()
    task = StreamProbeTask()
    task.set_prober(prober)

    result = await task.execute()

    assert _skips(prober) == [False]
    assert "m3u_refresh_skipped" not in result.details
    assert "M3U refresh skipped" not in result.message


def test_the_flag_must_be_a_boolean():
    with pytest.raises(ValueError, match=FLAG):
        StreamProbeTask.validate_run_parameters({FLAG: "yes"})


# ---------------------------------------------------------------------------
# The router stamps every non-admin write, and only those
# ---------------------------------------------------------------------------
def _engine():
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    engine = MagicMock()
    engine.run_task = AsyncMock(return_value=result)
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_admin", "expected"), [
    (False, {FLAG: True}),
    (True, None),
], ids=["non-admin", "admin"])
async def test_run_records_the_requester(async_client, is_admin, expected):
    from main import app

    engine = _engine()
    cleanup = _override(app, is_admin=is_admin)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post("/api/tasks/stream_probe/run")
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert engine.run_task.await_args.kwargs["parameters"] == expected


@pytest.mark.asyncio
async def test_a_non_admin_run_of_a_schedule_keeps_its_parameters(async_client, test_session):
    """Ad-hoc parameters replace a schedule's in the engine, so the stamp is
    merged onto the schedule's own parameters rather than sent alone."""
    from main import app

    schedule = TaskSchedule(
        task_id="stream_probe", name="admin", enabled=True,
        schedule_type="interval", interval_seconds=3600,
        parameters=json.dumps({"channel_groups": ["Sports"]}),
    )
    test_session.add(schedule)
    test_session.commit()

    engine = _engine()
    cleanup = _override(app, is_admin=False)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                "/api/tasks/stream_probe/run", json={"schedule_id": schedule.id},
            )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert engine.run_task.await_args.kwargs["parameters"] == {
        "channel_groups": ["Sports"], FLAG: True,
    }


@pytest.mark.asyncio
async def test_ordinary_tasks_are_not_stamped(async_client):
    from main import app

    engine = _engine()
    cleanup = _override(app, is_admin=False)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post("/api/tasks/black_screen_scan/run")
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert engine.run_task.await_args.kwargs["parameters"] is None


def _seed_task_row(session):
    session.add(ScheduledTask(
        task_id="stream_probe", task_name="Stream Probe", description="Probe streams",
        enabled=True, schedule_type="manual",
        send_alerts=False,  # the engine runs below must not dispatch alerts
    ))
    session.commit()


def _stored_parameters(session, schedule_id):
    session.expire_all()
    return session.get(TaskSchedule, schedule_id).get_parameters()


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_admin", "expected"), [
    (False, {"channel_groups": ["Sports"], FLAG: True}),
    (True, {"channel_groups": ["Sports"]}),
], ids=["non-admin", "admin"])
async def test_schedule_create_records_the_requester(
    async_client, test_session, is_admin, expected,
):
    from main import app

    _seed_task_row(test_session)
    cleanup = _override(app, is_admin=is_admin)
    try:
        response = await async_client.post(
            "/api/tasks/stream_probe/schedules",
            json={"schedule_type": "interval", "interval_seconds": 3600,
                  "parameters": {"channel_groups": ["Sports"]}},
        )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert _stored_parameters(test_session, response.json()["id"]) == expected


@pytest.mark.asyncio
async def test_a_non_admin_cannot_unset_the_flag(async_client, test_session):
    from main import app

    _seed_task_row(test_session)
    cleanup = _override(app, is_admin=False)
    try:
        response = await async_client.post(
            "/api/tasks/stream_probe/schedules",
            json={"schedule_type": "interval", "interval_seconds": 3600,
                  "parameters": {FLAG: False}},
        )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert _stored_parameters(test_session, response.json()["id"]) == {FLAG: True}


@pytest.mark.asyncio
async def test_a_non_admin_schedule_update_stamps_the_schedule(async_client, test_session):
    """Even with no parameters in the PATCH (re-enabling or re-timing an
    admin's schedule), the schedule a non-admin touched stops refreshing."""
    from main import app

    _seed_task_row(test_session)
    schedule = TaskSchedule(
        task_id="stream_probe", name="admin", enabled=False,
        schedule_type="interval", interval_seconds=3600,
        parameters=json.dumps({"channel_groups": ["Sports"]}),
    )
    test_session.add(schedule)
    test_session.commit()

    cleanup = _override(app, is_admin=False)
    try:
        response = await async_client.patch(
            f"/api/tasks/stream_probe/schedules/{schedule.id}",
            json={"enabled": True, "interval_seconds": 60},
        )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert _stored_parameters(test_session, schedule.id) == {
        "channel_groups": ["Sports"], FLAG: True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_admin", "expected_config"), [
    (False, {"timeout": 20, FLAG: True}),
    (True, {"timeout": 20}),
], ids=["non-admin", "admin"])
async def test_task_level_config_records_the_requester(async_client, is_admin, expected_config):
    """The legacy task-level schedule runs on this config."""
    from main import app

    registry = MagicMock()
    registry.update_task_config.return_value = {"task_id": "stream_probe"}
    cleanup = _override(app, is_admin=is_admin)
    try:
        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.patch(
                "/api/tasks/stream_probe",
                json={"enabled": True, "config": {"timeout": 20}},
            )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert registry.update_task_config.call_args.kwargs["task_config"] == expected_config


@pytest.mark.asyncio
async def test_a_non_admin_task_level_patch_without_config_is_stamped(async_client):
    from main import app

    registry = MagicMock()
    registry.update_task_config.return_value = {"task_id": "stream_probe"}
    cleanup = _override(app, is_admin=False)
    try:
        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.patch(
                "/api/tasks/stream_probe",
                json={"enabled": True, "schedule_type": "interval", "interval_seconds": 60},
            )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert registry.update_task_config.call_args.kwargs["task_config"] == {FLAG: True}


# ---------------------------------------------------------------------------
# End to end through the real engine and real schedule rows
# ---------------------------------------------------------------------------
@pytest.fixture
def _probe_runtime(test_engine, monkeypatch):
    session_factory = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    )
    monkeypatch.setattr(database, "_SessionLocal", session_factory)
    registry = task_registry.get_registry()
    previous = registry._instances.get("stream_probe")
    task = StreamProbeTask()
    prober = _prober()
    task.set_prober(prober)
    registry._instances["stream_probe"] = task

    session = session_factory()
    _seed_task_row(session)
    session.close()

    yield task, prober, session_factory

    if previous is None:
        registry._instances.pop("stream_probe", None)
    else:
        registry._instances["stream_probe"] = previous


def _due_schedule(session_factory, name, parameters):
    schedule = TaskSchedule(
        task_id="stream_probe", name=name, enabled=True,
        schedule_type="interval", interval_seconds=3600,
        parameters=json.dumps(parameters) if parameters is not None else None,
        next_run_at=datetime.utcnow() - timedelta(minutes=1),
    )
    session = session_factory()
    session.add(schedule)
    session.commit()
    session.refresh(schedule)
    session.expunge(schedule)
    session.close()
    return schedule


@pytest.mark.asyncio
async def test_a_non_admin_schedule_skips_and_an_admin_schedule_refreshes(_probe_runtime):
    task, prober, session_factory = _probe_runtime
    non_admin = _due_schedule(session_factory, "non-admin", {FLAG: True})
    admin = _due_schedule(session_factory, "admin", None)

    await TaskEngine()._execute_task_with_schedules("stream_probe", [non_admin, admin])

    assert _skips(prober) == [True, False]
    assert task.get_config()[FLAG] is False


@pytest.mark.asyncio
async def test_manual_runs_through_the_engine(_probe_runtime):
    task, prober, _ = _probe_runtime
    engine = TaskEngine()

    flagged = await engine.run_task("stream_probe", parameters={FLAG: True})
    plain = await engine.run_task("stream_probe")

    assert _skips(prober) == [True, False]
    assert flagged.details["m3u_refresh_skipped"] is True
    assert "m3u_refresh_skipped" not in plain.details


@pytest.mark.asyncio
async def test_a_task_level_stamp_reaches_only_the_legacy_schedule(_probe_runtime):
    """A non-admin's task-level PATCH stamps the config the legacy task-level
    schedule runs on. An admin's run or TaskSchedule must still refresh."""
    task, prober, session_factory = _probe_runtime
    task.update_config({FLAG: True})
    admin = _due_schedule(session_factory, "admin", None)
    engine = TaskEngine()

    await engine.run_task("stream_probe")
    await engine._execute_task_with_schedules("stream_probe", [admin])
    await engine._execute_task("stream_probe", triggered_by="scheduled")

    assert _skips(prober) == [False, False, True]
    assert task.get_config()[FLAG] is True
