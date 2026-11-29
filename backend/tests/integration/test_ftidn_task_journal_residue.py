"""A task run that cannot write its journal rows says so on its own artifacts.

Bead ``enhancedchannelmanager-ftidn``, the PO split of 2026-08-16:

* RULE 1. The five lifecycle rows ``_execute_task`` writes (start, cancel,
  fail, complete, error) record ECM's own execution. When one cannot be
  written the count is recorded on the run's ``TaskExecution`` row as
  ``journal_rows_unwritten`` and logged at ERROR. The task is NOT failed, and
  no alert is raised for it: the history row and the completion notification
  already carry what the lost row said.
* RULE 2. A scheduled run that MUTATES upstream and loses a row recording that
  change raises it through the existing alert path: the run's one completion
  alert is amended, never duplicated.

Journal failure is injected at ``task_engine.log_entry`` itself (it returns
``None`` on failure, which is the real contract), so what is asserted is the
persisted ``TaskExecution`` row and the notification the engine sent, not a
helper's return value.

Harness modelled on ``test_task_run_notification_severity.py``.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import database
import journal_residue
import task_registry
from models import ScheduledTask, TaskExecution
from task_engine import TaskEngine
from task_scheduler import ScheduleConfig, ScheduleType, TaskResult, TaskScheduler


def _result(**overrides) -> TaskResult:
    now = datetime.utcnow()
    kwargs = dict(
        success=True, message="ok", started_at=now, completed_at=now,
        total_items=3, success_count=3, failed_count=0,
    )
    kwargs.update(overrides)
    return TaskResult(**kwargs)


class _CleanTask(TaskScheduler):
    task_id = "test_ftidn_clean"
    task_name = "Ftidn Clean"
    task_description = "Clean success."
    default_enabled = False

    async def execute(self) -> TaskResult:
        return _result()


class _CancelledTask(TaskScheduler):
    task_id = "test_ftidn_cancelled"
    task_name = "Ftidn Cancelled"
    task_description = "Cancelled part way."
    default_enabled = False

    async def execute(self) -> TaskResult:
        return _result(success=False, error="CANCELLED", message="cancelled", success_count=1)


class _FailedTask(TaskScheduler):
    task_id = "test_ftidn_failed"
    task_name = "Ftidn Failed"
    task_description = "Reports failure."
    default_enabled = False

    async def execute(self) -> TaskResult:
        return _result(success=False, error="boom", message="failed", success_count=0, failed_count=3)


class _RaisingTask(TaskScheduler):
    """Raises out of ``run`` itself: ``execute`` exceptions are caught inside
    ``TaskScheduler.run`` and take the ``fail`` path instead."""

    task_id = "test_ftidn_raising"
    task_name = "Ftidn Raising"
    task_description = "Raises."
    default_enabled = False

    async def execute(self) -> TaskResult:  # pragma: no cover - run() raises first
        return _result()

    async def run(self, *args, **kwargs) -> TaskResult:
        raise RuntimeError("exploded")


class _MutatingTask(TaskScheduler):
    """Stands in for a scheduled path whose upstream write landed but whose row did not."""

    task_id = "test_ftidn_mutating"
    task_name = "Ftidn Mutating"
    task_description = "Mutates upstream; its journal row is lost."
    default_enabled = False
    suppress = False

    async def execute(self) -> TaskResult:
        await journal_residue.note_mutation(
            None, context="smart_sort channel 7", log_tag="TEST", source="test",
        )
        result = _result()
        result.suppress_completion_notification = self.suppress
        return result


class _MutatingSuppressedTask(_MutatingTask):
    task_id = "test_ftidn_mutating_suppressed"
    task_name = "Ftidn Mutating Suppressed"
    suppress = True


@pytest.fixture
def registered_task(request):
    task_cls = request.param
    registry = task_registry.get_registry()
    registry.register(task_cls)
    registry._instances[task_cls.task_id] = task_cls(
        ScheduleConfig(schedule_type=ScheduleType.MANUAL)
    )
    yield task_cls
    registry.unregister(task_cls.task_id)
    registry._instances.pop(task_cls.task_id, None)


async def _run(test_engine, monkeypatch, task_cls, *, journal_fails: bool):
    SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", SessionLocal)
    session = SessionLocal()
    try:
        session.query(ScheduledTask).filter(ScheduledTask.task_id == task_cls.task_id).delete()
        session.query(TaskExecution).filter(TaskExecution.task_id == task_cls.task_id).delete()
        session.add(ScheduledTask(
            task_id=task_cls.task_id, task_name=task_cls.task_name,
            description=task_cls.task_description, enabled=True,
            schedule_type="manual", send_alerts=True, alert_on_success=True,
            alert_on_warning=True, alert_on_error=True, show_notifications=True,
        ))
        session.commit()
    finally:
        session.close()

    engine = TaskEngine()
    engine._create_notification_callback = AsyncMock(return_value={"id": 1})
    engine._update_notification_callback = AsyncMock()
    engine._delete_notification_callback = AsyncMock()
    notify = AsyncMock(return_value={"id": 2})
    lifecycle_rows: list[str] = []

    def fake_log_entry(**row):
        lifecycle_rows.append(row["action_type"])
        return None if journal_fails else object()

    with patch("services.notification_service.create_notification_internal", new=notify), \
         patch("task_engine.log_entry", side_effect=fake_log_entry):
        result = await engine._execute_task(task_id=task_cls.task_id, triggered_by="test")

    session = SessionLocal()
    try:
        execution = session.query(TaskExecution).filter(
            TaskExecution.task_id == task_cls.task_id
        ).one()
        stored = execution.to_dict()
        details = json.loads(execution.details) if execution.details else {}
    finally:
        session.close()
    return result, stored, details, [c.kwargs for c in notify.await_args_list], lifecycle_rows


class TestRuleOneLifecycleRows:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered_task", [_CleanTask], indirect=True)
    async def test_lost_start_and_complete_rows_are_counted_on_the_run(
        self, test_engine, monkeypatch, registered_task, caplog,
    ):
        with caplog.at_level(logging.ERROR):
            result, stored, details, notes, rows = await _run(
                test_engine, monkeypatch, registered_task, journal_fails=True,
            )

        assert rows == ["start", "complete"]
        assert result.success is True
        assert stored["status"] == "completed"
        assert stored["journal_rows_unwritten"] == 2
        assert details["journal_rows_unwritten"] == 2
        # No lifecycle-only alert: the one completion notification is unchanged.
        assert [n["notification_type"] for n in notes] == ["success"]
        assert notes[0]["title"] == "Task Completed: Ftidn Clean"
        assert "Journal" not in notes[0]["message"]
        errors = [r for r in caplog.records if r.levelno == logging.ERROR and "Journal row not written" in r.getMessage()]
        assert len(errors) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered_task", [_CleanTask], indirect=True)
    async def test_a_clean_run_records_zero(self, test_engine, monkeypatch, registered_task):
        _result_, stored, details, notes, _rows = await _run(
            test_engine, monkeypatch, registered_task, journal_fails=False,
        )
        assert stored["journal_rows_unwritten"] == 0
        assert "journal_rows_unwritten" not in details
        assert [n["notification_type"] for n in notes] == ["success"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("registered_task", "terminal", "status", "severity"),
        [
            (_CancelledTask, "cancel", "cancelled", None),
            (_FailedTask, "fail", "failed", "error"),
        ],
        indirect=["registered_task"],
    )
    async def test_cancel_and_fail_rows_are_counted(
        self, test_engine, monkeypatch, registered_task, terminal, status, severity,
    ):
        _r, stored, _d, notes, rows = await _run(
            test_engine, monkeypatch, registered_task, journal_fails=True,
        )
        assert rows == ["start", terminal]
        assert stored["status"] == status
        assert stored["journal_rows_unwritten"] == 2
        assert len(notes) == 1
        assert "Journal row(s)" not in notes[0]["message"]
        if severity:
            assert notes[0]["notification_type"] == severity

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered_task", [_RaisingTask], indirect=True)
    async def test_error_row_is_counted_without_changing_the_failure(
        self, test_engine, monkeypatch, registered_task,
    ):
        result, stored, _d, notes, rows = await _run(
            test_engine, monkeypatch, registered_task, journal_fails=True,
        )
        assert rows == ["start", "error"]
        assert result.success is False
        assert stored["status"] == "failed"
        assert stored["journal_rows_unwritten"] == 2
        assert [n["notification_type"] for n in notes] == ["error"]


class TestRuleTwoMutationRows:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered_task", [_MutatingTask], indirect=True)
    async def test_the_completion_alert_is_amended_not_duplicated(
        self, test_engine, monkeypatch, registered_task,
    ):
        _r, stored, _d, notes, _rows = await _run(
            test_engine, monkeypatch, registered_task, journal_fails=False,
        )
        assert len(notes) == 1
        assert notes[0]["notification_type"] == "warning"
        assert notes[0]["title"] == "Task Completed with Warnings: Ftidn Mutating"
        assert "1 Journal row(s) recording changes this run made could not be written" in notes[0]["message"]
        assert stored["journal_rows_unwritten"] == 1
        # The run's own outcome is not rewritten: it completed.
        assert stored["status"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered_task", [_MutatingSuppressedTask], indirect=True)
    async def test_a_task_that_suppressed_its_completion_alert_still_raises_one(
        self, test_engine, monkeypatch, registered_task,
    ):
        _r, _s, _d, notes, _rows = await _run(
            test_engine, monkeypatch, registered_task, journal_fails=False,
        )
        assert len(notes) == 1
        assert notes[0]["notification_type"] == "warning"
        assert "could not be written" in notes[0]["message"]
