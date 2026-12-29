"""A moved sync target's preview names the schedules a confirmed Apply would
re-authorize (bead enhancedchannelmanager-uue87, following veo8w).

veo8w made the confirmed Apply rebind the target's apply schedules and name
them in its result, after the fact. The Cross-Instance Sync card's Apply
confirmation is built from the preview's ``pending_destination``, so the
preview now carries ``schedules``: the names (or descriptions) of exactly the
schedules confirming would rebind. The field is additive and the preview
changes nothing.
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


async def _preview(target_id):
    from tasks import dbas_sync
    from tasks.dbas_sync import DbasSyncTask

    report = RestoreReport(is_dry_run=True)
    report.outcome = RestoreOutcome.SUCCESS
    with patch.object(dbas_sync, "run_sync", new=AsyncMock(return_value=report)):
        task = DbasSyncTask()
        task.set_run_trigger("manual")
        task.update_config({"sync_target_id": target_id, "confirm_apply": False})
        return await task.execute()


@pytest.mark.asyncio
async def test_the_preview_names_the_schedules_confirming_would_rebind(_wire_db):
    from tasks.dbas_sync import sync_task_id_for

    target_id = _make_target(_wire_db)
    other_id = _make_target(_wire_db, unconfirmed=False, name="replica-c")
    task_id = sync_task_id_for(target_id)
    nightly = _add_schedule(
        _wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": 2}, name="Nightly",
    )
    _add_schedule(
        _wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": 1},
        schedule_type="interval", schedule_time=None, interval_seconds=3600,
    )
    _add_schedule(_wire_db, task_id, {"confirm_apply": False, "cloud_credential_version": 2},
                  name="Preview only")
    _add_schedule(_wire_db, task_id, {"confirm_apply": True}, name="Never captured")
    _add_schedule(_wire_db, task_id, {"confirm_apply": True, "cloud_credential_version": VERSION},
                  name="Already current")
    _add_schedule(_wire_db, sync_task_id_for(other_id),
                  {"confirm_apply": True, "cloud_credential_version": 2}, name="Other target")

    result = await _preview(target_id)

    assert result.success is True, result.message
    schedules = result.details["pending_destination"]["schedules"]
    assert schedules[0] == "Nightly"
    assert len(schedules) == 2 and schedules[1]  # the unnamed one by its description
    # The preview changed nothing.
    assert _params(_wire_db, nightly)["cloud_credential_version"] == 2


@pytest.mark.asyncio
async def test_a_preview_with_no_schedule_to_rebind_says_so_with_an_empty_list(_wire_db):
    target_id = _make_target(_wire_db)

    result = await _preview(target_id)

    assert result.details["pending_destination"]["schedules"] == []
