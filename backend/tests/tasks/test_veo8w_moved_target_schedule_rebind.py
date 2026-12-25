"""A confirmed Apply to a moved sync target re-authorizes its apply schedules (bead veo8w).

A move bumps the target's ``credential_version``, and a schedule applies only
while the version it captured when saved matches. Before this bead, confirming
the Apply for the new host (bead lpx5d) cleared ``destination_unconfirmed`` but
left every schedule refused until it was re-saved. The confirmed manual Apply
now rebinds the target's apply schedules to the version it confirmed, in the
same commit, and its result names them. Nothing else rebinds a schedule: a
preview, a refused Apply and a scheduled run leave them as they were.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import database
from dbas.restore_contracts import RestoreOutcome, RestoreReport
from export_models import SyncTarget
from models import TaskSchedule

NEW_URL = "https://c.example.net:8443/dispatcharr"
VERSION = 3


@pytest.fixture
def _wire_db(test_engine, monkeypatch):
    session_local = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", session_local)
    return session_local


def _make_target(session_local, *, unconfirmed=True, name="replica-b") -> int:
    session = session_local()
    try:
        target = SyncTarget(
            name=name, base_url=NEW_URL, credentials="{}", enabled=True,
            credential_version=VERSION, insecure=False,
            destination_unconfirmed=unconfirmed,
        )
        session.add(target)
        session.commit()
        return target.id
    finally:
        session.close()


def _add_schedule(session_local, task_id, params, *, name=None, **fields) -> int:
    session = session_local()
    try:
        schedule = TaskSchedule(
            task_id=task_id, name=name, enabled=True,
            schedule_type=fields.pop("schedule_type", "daily"),
            schedule_time=fields.pop("schedule_time", "03:00"),
            timezone="UTC", **fields,
        )
        schedule.set_parameters(params)
        session.add(schedule)
        session.commit()
        return schedule.id
    finally:
        session.close()


def _params(session_local, schedule_id) -> dict:
    session = session_local()
    try:
        return session.query(TaskSchedule).filter_by(id=schedule_id).one().get_parameters()
    finally:
        session.close()


def _apply_report() -> RestoreReport:
    report = RestoreReport(is_dry_run=False)
    report.outcome = RestoreOutcome.SUCCESS
    return report


async def _run(target_id, *, trigger, params, report=None):
    from tasks import dbas_sync
    from tasks.dbas_sync import DbasSyncTask

    with patch.object(
        dbas_sync, "run_sync", new=AsyncMock(return_value=report or _apply_report()),
    ) as mock_run:
        task = DbasSyncTask()
        task.set_run_trigger(trigger)
        task.update_config({"sync_target_id": target_id, **params})
        result = await task.execute()
    return result, mock_run


CONFIRMED = {"confirm_apply": True, "confirm_destination_version": VERSION}


@pytest.mark.asyncio
async def test_a_confirmed_apply_rebinds_the_targets_apply_schedules_and_names_them(_wire_db):
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db)
    task_id = sync_task_id_for(target_id)
    named = _add_schedule(
        _wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": 2}, name="Nightly",
    )
    unnamed = _add_schedule(
        _wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": 1},
        schedule_type="interval", schedule_time=None, interval_seconds=3600,
    )

    result, mock_run = await _run(target_id, trigger="manual", params=CONFIRMED)

    assert mock_run.await_count == 1 and result.success is True
    assert _params(_wire_db, named)["cloud_credential_version"] == VERSION
    assert _params(_wire_db, unnamed)["cloud_credential_version"] == VERSION
    assert _params(_wire_db, named)["confirm_apply"] is True
    names = result.details["rebound_schedules"]
    assert names[0] == "Nightly"
    assert len(names) == 2 and names[1]  # the unnamed one by its description
    assert "'Nightly'" in result.message
    assert "apply to the new address again" in result.message
    # Operator text names schedules, never their ids.
    assert f"schedule {named}" not in result.message


@pytest.mark.asyncio
async def test_a_rebound_schedule_then_runs(_wire_db):
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db)
    schedule_id = _add_schedule(
        _wire_db, sync_task_id_for(target_id),
        {"confirm_apply": True, "cloud_credential_version": 2}, name="Nightly",
    )

    stale, stale_run = await _run(
        target_id, trigger="scheduled", params=_params(_wire_db, schedule_id),
    )
    assert stale_run.await_count == 0 and stale.success is False

    await _run(target_id, trigger="manual", params=CONFIRMED)

    result, mock_run = await _run(
        target_id, trigger="scheduled", params=_params(_wire_db, schedule_id),
    )
    assert mock_run.await_count == 1
    assert result.success is True


@pytest.mark.asyncio
async def test_only_saved_apply_schedules_of_this_target_are_rebound(_wire_db):
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db)
    other_id = _make_target(_wire_db, unconfirmed=False, name="replica-c")
    task_id = sync_task_id_for(target_id)
    no_apply = _add_schedule(_wire_db, task_id, {"confirm_apply": False, "cloud_credential_version": 2})
    no_version = _add_schedule(_wire_db, task_id, {"confirm_apply": True})
    current = _add_schedule(_wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": VERSION})
    other = _add_schedule(
        _wire_db, sync_task_id_for(other_id), {"confirm_apply": True, "cloud_credential_version": 2},
    )

    result, _ = await _run(target_id, trigger="manual", params=CONFIRMED)

    assert _params(_wire_db, no_apply) == {"confirm_apply": False, "cloud_credential_version": 2}
    assert _params(_wire_db, no_version) == {"confirm_apply": True}
    assert _params(_wire_db, current)["cloud_credential_version"] == VERSION
    assert _params(_wire_db, other)["cloud_credential_version"] == 2
    assert "rebound_schedules" not in result.details
    assert "again" not in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger, params", [
    # A schedule carrying the confirmation is refused, and rebinds nothing.
    ("scheduled", {"confirm_apply": True, "cloud_credential_version": 2,
                   "confirm_destination_version": VERSION}),
    # A manual Apply confirming another version (the target moved again).
    ("manual", {"confirm_apply": True, "confirm_destination_version": VERSION - 1}),
    # A preview confirms nothing.
    ("manual", {"confirm_apply": False, "confirm_destination_version": VERSION}),
], ids=["scheduled", "stale-confirmation", "preview"])
async def test_nothing_but_a_confirmed_manual_apply_rebinds(_wire_db, trigger, params):
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db)
    schedule_id = _add_schedule(
        _wire_db, sync_task_id_for(target_id),
        {"confirm_apply": True, "cloud_credential_version": 2}, name="Nightly",
    )
    preview = RestoreReport(is_dry_run=True)

    result, _ = await _run(target_id, trigger=trigger, params=params, report=preview)

    assert _params(_wire_db, schedule_id)["cloud_credential_version"] == 2
    assert "rebound_schedules" not in result.details


@pytest.mark.asyncio
async def test_a_target_that_did_not_move_rebinds_nothing(_wire_db):
    """An ordinary credential change still needs the schedule re-saved."""
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db, unconfirmed=False)
    schedule_id = _add_schedule(
        _wire_db, sync_task_id_for(target_id), {"confirm_apply": True, "cloud_credential_version": 2},
    )

    await _run(target_id, trigger="manual", params=CONFIRMED)

    assert _params(_wire_db, schedule_id)["cloud_credential_version"] == 2


@pytest.mark.asyncio
async def test_the_rebound_names_do_not_outlive_their_run(_wire_db):
    from tasks import dbas_sync
    from tasks.dbas_sync import DbasSyncTask, sync_task_id_for

    target_id = _make_target(_wire_db)
    _add_schedule(
        _wire_db, sync_task_id_for(target_id),
        {"confirm_apply": True, "cloud_credential_version": 2}, name="Nightly",
    )
    task = DbasSyncTask()
    with patch.object(dbas_sync, "run_sync", new=AsyncMock(return_value=_apply_report())):
        task.set_run_trigger("manual")
        task.update_config({"sync_target_id": target_id, **CONFIRMED})
        await task.execute()
        task.update_config({"sync_target_id": target_id, "confirm_apply": True})
        second = await task.execute()

    assert task._rebound_schedules == []
    assert "rebound_schedules" not in second.details
