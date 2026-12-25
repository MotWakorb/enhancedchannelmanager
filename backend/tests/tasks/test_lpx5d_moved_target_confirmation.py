"""A moved sync target pushes nothing until a manual Apply confirms it (bead lpx5d).

``PUT /api/sync-targets/{id}`` sets ``destination_unconfirmed`` when the base
URL moves (``tests/routers/test_lpx5d_sync_target_move_confirmation.py``).
Every apply sends the harvested provider credentials, so while the flag is
set the sync task refuses every apply, scheduled or manual, without calling
``run_sync``. The confirmation is the card's typed Apply, which sends
``confirm_destination_version`` equal to the target's ``credential_version``
(a later move bumps it, so a confirmation cannot carry over to another host).
A preview still runs, writes nothing, and says where the credentials would go
and for which providers, by name.
"""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest
from sqlalchemy.orm import sessionmaker

import database
from dbas.restore_contracts import RestoreOutcome, RestoreReport
from export_models import SyncTarget
from models import Notification

NEW_URL = "https://user:pw@c.example.net:8443/dispatcharr"
NEW_HOST = ("c.example.net", 8443)
SECRET = "provider-secret-value"
_HOST_PORT_TOKEN = re.compile(r"[A-Za-z0-9.-]+:\d+")


def _named_hosts(text: str) -> set:
    """Every ``host:port`` a message names, as parsed (hostname, port) pairs."""
    hosts = set()
    for token in _HOST_PORT_TOKEN.findall(text or ""):
        parts = urlsplit("//" + token)
        hosts.add((parts.hostname, parts.port))
    return hosts


@pytest.fixture
def _wire_db(test_engine, monkeypatch):
    session_local = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", session_local)
    return session_local


def _make_target(session_local, *, unconfirmed=True) -> int:
    session = session_local()
    try:
        target = SyncTarget(
            name="replica-b",
            base_url=NEW_URL,
            credentials="{}",
            enabled=True,
            credential_version=3,
            insecure=False,
            destination_unconfirmed=unconfirmed,
        )
        session.add(target)
        session.commit()
        return target.id
    finally:
        session.close()


def _flag(session_local, target_id) -> bool:
    session = session_local()
    try:
        return session.query(SyncTarget).filter_by(id=target_id).one().destination_unconfirmed
    finally:
        session.close()


def _apply_report() -> RestoreReport:
    report = RestoreReport(is_dry_run=False)
    report.outcome = RestoreOutcome.SUCCESS
    return report


def _preview_report() -> RestoreReport:
    report = RestoreReport(is_dry_run=True)
    report.record_provider_credential_transmission("Provider One (password, username)")
    report.record_provider_credential_transmission("Guide (Sports) (password)")
    return report


async def _run(task_cls, target_id, *, trigger, params, report):
    from tasks import dbas_sync

    with patch.object(dbas_sync, "run_sync", new=AsyncMock(return_value=report)) as mock_run:
        task = task_cls()
        task.set_run_trigger(trigger)
        task.update_config({"sync_target_id": target_id, **params})
        result = await task.execute()
    return result, mock_run


def _assert_refused(result, mock_run):
    assert mock_run.await_count == 0
    assert result.success is False
    assert result.error == "SYNC_DESTINATION_NOT_CONFIRMED"
    # Where, by host; never the URL's userinfo or any credential.
    assert NEW_HOST in _named_hosts(result.message)
    assert "Nothing was sent" in result.message
    assert "user:pw" not in result.message
    assert SECRET not in result.message


@pytest.mark.asyncio
async def test_a_scheduled_apply_to_a_moved_target_pushes_nothing(_wire_db):
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="scheduled",
        params={"confirm_apply": True, "cloud_credential_version": 3},
        report=_apply_report(),
    )

    _assert_refused(result, mock_run)
    assert _flag(_wire_db, target_id) is True
    # A refused scheduled run is not silent.
    session = _wire_db()
    try:
        notes = session.query(Notification).all()
        assert any(NEW_HOST in _named_hosts(n.message) for n in notes)
    finally:
        session.close()


@pytest.mark.asyncio
async def test_a_schedule_cannot_carry_the_confirmation(_wire_db):
    """Only a manual Apply confirms; a schedule that stored the parameter is refused."""
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="scheduled",
        params={
            "confirm_apply": True,
            "cloud_credential_version": 3,
            "confirm_destination_version": 3,
        },
        report=_apply_report(),
    )

    _assert_refused(result, mock_run)
    assert _flag(_wire_db, target_id) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"confirm_destination_version": 2}])
async def test_a_manual_apply_without_a_matching_confirmation_pushes_nothing(_wire_db, params):
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="manual",
        params={"confirm_apply": True, **params},
        report=_apply_report(),
    )

    _assert_refused(result, mock_run)
    assert _flag(_wire_db, target_id) is True


@pytest.mark.asyncio
async def test_a_confirmed_manual_apply_pushes_and_clears_the_flag(_wire_db):
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="manual",
        params={"confirm_apply": True, "confirm_destination_version": 3},
        report=_apply_report(),
    )

    assert mock_run.await_count == 1
    assert mock_run.await_args.kwargs["confirm_apply"] is True
    assert result.success is True
    assert _flag(_wire_db, target_id) is False


@pytest.mark.asyncio
async def test_the_confirmation_does_not_outlive_its_run(_wire_db):
    """The task is a per-target singleton; a confirmation must not arm the next run."""
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)
    task = DbasSyncTask()
    task.update_config({"confirm_destination_version": 3})
    task.prepare_invocation("manual")
    assert task.confirm_destination_version is None

    task.update_config({"confirm_destination_version": 3})
    from tasks import dbas_sync

    with patch.object(dbas_sync, "run_sync", new=AsyncMock(return_value=_preview_report())):
        task.update_config({"sync_target_id": target_id})
        await task.execute()
    assert task.confirm_destination_version is None


@pytest.mark.asyncio
async def test_a_preview_of_a_moved_target_runs_and_says_what_goes_where(_wire_db):
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="manual",
        params={"confirm_apply": False},
        report=_preview_report(),
    )

    assert mock_run.await_count == 1
    assert mock_run.await_args.kwargs["confirm_apply"] is False
    assert result.success is True
    assert result.details["pending_destination"] == {
        "host": "c.example.net:8443",
        "providers": ["Provider One", "Guide (Sports)"],
        "credential_version": 3,
        # The schedules a confirmed Apply would re-authorize (bead uue87).
        "schedules": [],
    }
    assert NEW_HOST in _named_hosts(result.message)
    assert "Provider One, Guide (Sports)" in result.message
    # Field names stay in the audit report, not in the operator line.
    assert "username" not in result.message
    assert "user:pw" not in result.message
    # A preview confirms nothing.
    assert _flag(_wire_db, target_id) is True


@pytest.mark.asyncio
async def test_a_target_that_did_not_move_is_unaffected(_wire_db):
    from tasks.dbas_sync import DbasSyncTask

    target_id = _make_target(_wire_db, unconfirmed=False)

    result, mock_run = await _run(
        DbasSyncTask, target_id, trigger="scheduled",
        params={"confirm_apply": True, "cloud_credential_version": 3},
        report=_apply_report(),
    )
    assert mock_run.await_count == 1
    assert result.success is True

    preview, _ = await _run(
        DbasSyncTask, target_id, trigger="manual",
        params={"confirm_apply": False},
        report=_preview_report(),
    )
    assert "pending_destination" not in preview.details
