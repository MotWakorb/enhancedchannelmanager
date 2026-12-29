"""Raw exception text is never STORED in task history, the journal, a
notification or a restore report (bead enhancedchannelmanager-f88y3.14).

WHAT WAS WRONG
--------------

f88y3.13 scrubbed the LOG lines of the task path, but the same handlers also
wrote ``str(e)`` into rows that outlive the process and come back through the
UI and API:

* ``TaskScheduler.run`` put ``"Task failed with error: <e>"`` and ``str(e)``
  into the ``TaskResult`` the engine copies onto the ``TaskExecution`` row
  (task history) and into the in-memory history.
* ``TaskEngine._execute_task``'s own handler wrote ``str(e)`` into the
  ``error`` journal row, the error notification, the ``TaskExecution.error``
  column and the returned ``TaskResult``.
* ``DbasSyncTask`` and ``YamlBackupTask`` (and every other task in
  ``tasks/``) returned ``str(e)`` in ``TaskResult.message`` / ``.error``.
* The logos importer's restore-report ``FailureDetail.message`` came from
  ``_sanitize_failure``, which passed any text without a path marker straight
  through, registered secrets included.

An upstream Dispatcharr error can quote a provider URL with Xtream Codes
credentials, and its text can carry a registered secret.

WHAT THIS PINS
--------------

* ``stored_exception_text``: the one mapping for stored text, either the safe
  ``upstream_error_detail`` (status plus scrubbed body fields) or a fixed
  ``"<ExceptionType> (see the server log for details)"``.
* The ``_exception_text_ast`` TEXT guard over the task modules and importers,
  and a new PERSISTED-SINK guard over the whole backend: a rendering, a text
  name or a whole exception that reaches a ``TaskResult``, a journal or
  notification call, an alert, a restore ``FailureDetail`` or a stored
  ``.error`` / ``.message`` field is reported even where a
  ``# local-exception-text:`` marker would excuse it in a log line.
* Runtime: a registered secret and a credential URL in the underlying
  exception never reach the ``TaskExecution`` row, the journal row, the
  notification row, the scheduler's history, or the logo restore report,
  through the real writers on the test database.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

# Imported now, with the real database.get_session: tests here patch
# database.get_session and then construct ChannelPipelineTask, whose
# ``from task_engine import ...`` would otherwise import task_engine for the
# first time under that patch and keep the stand-in as its get_session for
# the rest of the session (bead wf6dq.17).
import task_engine  # noqa: F401
from tests.security._exception_text_ast import (
    LOCAL_TEXT_MARKER,
    STORED_TEXT_MARKER,
    Module,
)
from tests.security.test_channel_pipeline_router_log_redaction import _raw_exception_text
from tests.security.test_channels_router_log_redaction import (
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
    _error,
)

BACKEND = Path(__file__).resolve().parents[2]

# The modules the bead names, plus every module whose stored text the same
# sweep found (see the CHANGELOG entry for the full site list).
TEXT_GUARDED_MODULES = sorted(
    ["task_scheduler.py", "task_engine.py", "stream_prober.py",
     # ``retry_error`` is stored, built from a list the sink guard cannot follow.
     "services/profile_conflict_review.py"]
    + [str(p.relative_to(BACKEND)) for p in (BACKEND / "tasks").glob("*.py")]
    + [str(p.relative_to(BACKEND)) for p in (BACKEND / "dbas" / "importers").glob("*.py")]
)


def _backend_sources() -> list[Path]:
    skip = {"tests", "alembic", ".venv", "venv", "node_modules", "__pycache__"}
    return sorted(
        path for path in BACKEND.rglob("*.py")
        if not (set(path.relative_to(BACKEND).parts) & skip)
    )


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text[:400]!r}"


def _sink_leaks(source: str) -> list[str]:
    module = Module(source)
    return sorted(
        {f"{lineno}: {label}" for lineno, label in module.persisted_sink_leaks(module.tree)},
        key=lambda s: (int(s.split(":")[0]), s),
    )


# ---------------------------------------------------------------------------
# The mapping
# ---------------------------------------------------------------------------
def test_stored_text_of_an_unmapped_error_is_its_type_only():
    from log_utils import stored_exception_text

    text = stored_exception_text(_error())
    assert text == "RuntimeError (see the server log for details)"


def test_stored_text_keeps_the_upstream_status_and_drops_the_body_secrets():
    from log_utils import stored_exception_text

    error = RuntimeError(
        f'Create channel failed: 400 - {{"detail": "bad key {REGISTERED} {UNREGISTERED_URL}"}}'
    )
    text = stored_exception_text(error)
    assert "bad key" in text
    _assert_clean(text)
    html = RuntimeError(f"Refresh failed: 502 - <html>{UNREGISTERED_URL}</html>")
    assert "502" in stored_exception_text(html)
    _assert_clean(stored_exception_text(html))


def test_stored_text_fallback_and_unprintable_exception():
    from log_utils import stored_exception_text

    assert stored_exception_text(_error(), fallback="Fixed.") == "Fixed."

    class _Unprintable(Exception):
        def __str__(self):
            raise ValueError(REGISTERED)

    assert stored_exception_text(_Unprintable()) == (
        "_Unprintable (see the server log for details)"
    )


# ---------------------------------------------------------------------------
# The text guard over the task modules and importers
# ---------------------------------------------------------------------------
def test_text_guarded_module_list_names_real_files():
    assert "tasks/dbas_sync.py" in TEXT_GUARDED_MODULES
    assert "tasks/yaml_backup.py" in TEXT_GUARDED_MODULES
    assert "dbas/importers/logos.py" in TEXT_GUARDED_MODULES
    assert all((BACKEND / name).is_file() for name in TEXT_GUARDED_MODULES)


@pytest.mark.parametrize("module", TEXT_GUARDED_MODULES)
def test_no_task_or_importer_text_carries_a_raw_exception(module):
    assert _raw_exception_text((BACKEND / module).read_text()) == []


@pytest.mark.parametrize("module", TEXT_GUARDED_MODULES)
def test_every_task_exemption_names_its_reason(module):
    bare = [
        line.strip() for line in (BACKEND / module).read_text().splitlines()
        for marker in (LOCAL_TEXT_MARKER, STORED_TEXT_MARKER)
        if marker in line and not line.split(marker, 1)[1].strip()
    ]
    assert bare == []


# ---------------------------------------------------------------------------
# The persisted-sink guard
# ---------------------------------------------------------------------------
def _sample(*body: str) -> str:
    """``body`` lines start at line 5, inside an ``except ... as e``."""
    return "def run():\n  try:\n    pass\n  except Exception as e:\n" + "".join(
        f"    {line}\n" for line in body
    )


@pytest.mark.parametrize(("body", "expected"), [
    # Renderings straight into a sink.
    (["return TaskResult(success=False, message=f'x {e}')"],
     ["5: TaskResult: f-string {e}"]),
    (["create_notification_internal(message='x %s' % (e,))"],
     ["5: create_notification_internal: % e"]),
    (["log_entry(after_value={'error': e.args[0]})"],
     ["5: log_entry: e.args", "5: {'error'}: e.args"]),
    # A local-text marker excuses a LOG line, never a stored one.
    (["msg = str(e)  # local-exception-text: only logged",
      "return TaskResult(success=False, error=msg)"],
     ["6: TaskResult: msg"]),
    (["return TaskResult(success=False, error=str(e))  # local-exception-text: x"],
     ["5: TaskResult: str(e)"]),
    # The exception itself, whole or wrapped.
    (["await notify('error', 'title', e, None)"], ["5: notify: e"]),
    (["err = e", "return TaskResult(success=False, error=err)"],
     ["6: TaskResult: err"]),
    (["journal_lifecycle('error', after_value={'detail': e})"],
     ["5: journal_lifecycle: e"]),
    (["journal_lifecycle('error', after_value={'error': e})"],
     ["5: journal_lifecycle: e", "5: {'error'}: e"]),
    # Stored fields, and a failure record bound for a stored list.
    (["errors.append({'id': 1, 'error': str(e)})"], ["5: {'error'}: str(e)"]),
    (["result.error = str(e)"], ["5: .error: str(e)"]),
    (["result.message = f'failed: {e}'"], ["5: .message: f-string {e}"]),
    (["outcomes['r']['error'] = str(e)"], ["5: ['error']: str(e)"]),
    # Safe shapes.
    (["return TaskResult(success=False, message=stored_exception_text(e))"], []),
    (["return TaskResult(success=False, message=type(e).__name__)"], []),
    (["return self._fail(t, str(e))  # stored-exception-text: fixed text by construction"],
     []),
    (["result.error = 'fixed'"], []),
    (["logger.error('x %s', redact_exception(e))"], []),
])
def test_persisted_sink_guard_bites(body, expected):
    assert _sink_leaks(_sample(*body)) == expected


def test_persisted_sink_guard_follows_a_module_helper():
    source = (
        "def _describe(exc):\n"
        "    return (str(exc) or '').strip()\n"
        "\n"
        "def run():\n"
        "  try:\n"
        "    pass\n"
        "  except Exception as e:\n"
        "    return FailureDetail(message=_describe(e))\n"
    )
    assert _sink_leaks(source) == ["8: FailureDetail: _describe(e)"]
    safe = source.replace("(str(exc) or '').strip()", "stored_exception_text(exc)")
    assert _sink_leaks(safe) == []


def test_stored_text_marker_is_also_a_text_guard_exemption():
    sample = _sample("x = str(e)  # stored-exception-text: fixed text by construction")
    assert _raw_exception_text(sample) == []


def test_no_backend_module_stores_raw_exception_text():
    leaks = {}
    for path in _backend_sources():
        found = _sink_leaks(path.read_text())
        if found:
            leaks[str(path.relative_to(BACKEND))] = found
    assert leaks == {}


# ---------------------------------------------------------------------------
# Runtime: through the real engine, scheduler, journal and notification
# writers on the test database
# ---------------------------------------------------------------------------
def _stored_rows(session_factory, task_id: str) -> str:
    from models import JournalEntry, Notification, TaskExecution

    session = session_factory()
    try:
        executions = session.query(TaskExecution).filter(
            TaskExecution.task_id == task_id
        ).all()
        journal = session.query(JournalEntry).filter(
            JournalEntry.category == "task"
        ).all()
        notifications = session.query(Notification).all()
        assert executions, "the run wrote its TaskExecution row"
        rows = [
            {c.name: getattr(row, c.name) for c in row.__table__.columns}
            for row in [*executions, *journal, *notifications]
        ]
    finally:
        session.close()
    return json.dumps(rows, default=str)


async def _run_through_engine(test_engine, monkeypatch, task_cls):
    """Run ``task_cls`` with ``_execute_task``; return (result, stored text,
    scheduler history text)."""
    import database
    import task_registry
    from models import ScheduledTask
    from task_engine import TaskEngine
    from task_scheduler import ScheduleConfig, ScheduleType

    session_factory = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", session_factory)
    session = session_factory()
    try:
        session.add(ScheduledTask(
            task_id=task_cls.task_id, task_name=task_cls.task_name,
            description=task_cls.task_description, enabled=True,
            schedule_type="manual", send_alerts=False, show_notifications=True,
        ))
        session.commit()
    finally:
        session.close()

    registry = task_registry.get_registry()
    registry.register(task_cls)
    instance = task_cls(ScheduleConfig(schedule_type=ScheduleType.MANUAL))
    registry._instances[task_cls.task_id] = instance
    engine = TaskEngine()
    try:
        result = await engine._execute_task(task_id=task_cls.task_id, triggered_by="manual")
    finally:
        registry.unregister(task_cls.task_id)
        registry._instances.pop(task_cls.task_id, None)
    history = json.dumps(instance.get_history_dicts(), default=str)
    return result, _stored_rows(session_factory, task_cls.task_id), history


def _raising_task(where: str, error_factory=_error):
    from task_scheduler import TaskScheduler

    class _RaisingTask(TaskScheduler):
        task_id = f"test_f88y3_14_raising_{where}"
        task_name = "F88y3.14 Raising Test"
        task_description = "Synthetic task that raises a chained error."
        default_enabled = False

        async def execute(self):
            raise error_factory()

        if where == "run":
            async def run(self, *args, **kwargs):
                raise error_factory()

    return _RaisingTask


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["execute", "run"])
async def test_task_failure_stores_no_raw_exception_text(test_engine, monkeypatch, caplog, where):
    """``execute`` raising is the scheduler's handler (task_scheduler.py),
    ``run`` raising is the engine's own (task_engine.py): journal ``error``
    row, error notification, ``TaskExecution.error``."""
    with caplog.at_level("DEBUG"):
        result, stored, history = await _run_through_engine(
            test_engine, monkeypatch, _raising_task(where),
        )

    assert result.success is False
    _assert_clean(result.message)
    _assert_clean(result.error or "")
    _assert_clean(stored)
    _assert_clean(history)
    # Still useful to an operator: what kind of failure, where to look.
    assert "RuntimeError" in result.message
    assert "RuntimeError" in stored
    if where == "run":
        assert '"action_type": "error"' in stored  # the journal row was written
    # The scrubbed chain stays in the log.
    logged = "\n".join(r.getMessage() for r in caplog.records
                       if r.name in ("task_engine", "task_scheduler"))
    assert "outer-marker" in logged
    _assert_clean(logged)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["execute", "run"])
async def test_task_failure_keeps_the_upstream_status(test_engine, monkeypatch, where):
    def _upstream():
        return RuntimeError(f"Refresh M3U account failed: 502 - <html>{UNREGISTERED_URL}</html>")

    result, stored, _history = await _run_through_engine(
        test_engine, monkeypatch, _raising_task(where, _upstream),
    )
    assert "HTTP 502" in result.message
    assert "HTTP 502" in stored
    _assert_clean(stored)


@pytest.mark.asyncio
async def test_yaml_backup_failure_stores_no_raw_exception_text(test_engine, monkeypatch):
    from tasks.yaml_backup import YamlBackupTask

    class _Backup(YamlBackupTask):
        task_id = "test_f88y3_14_yaml_backup"

    with patch("routers.backup.build_yaml_export", new=AsyncMock(side_effect=_error())):
        result, stored, history = await _run_through_engine(test_engine, monkeypatch, _Backup)

    assert result.success is False
    assert result.message.startswith("Backup failed: RuntimeError")
    _assert_clean(stored)
    _assert_clean(history)


@pytest.mark.asyncio
async def test_dbas_sync_failure_stores_no_raw_exception_text(test_engine, monkeypatch):
    from task_scheduler import TaskScheduler
    from tasks.dbas_sync import DbasSyncTask

    sync = DbasSyncTask()
    sync.sync_target_id = 7

    class _Sync(TaskScheduler):
        """Pushes the real ``DbasSyncTask`` result through the real writers."""
        task_id = "test_f88y3_14_dbas_sync"
        task_name = "F88y3.14 Sync"
        task_description = "Delegates to DbasSyncTask._execute_once."
        default_enabled = False

        async def execute(self):
            return await sync._execute_once()

    with patch.object(DbasSyncTask, "_destination_move_gate", return_value=(None, None)), \
            patch.object(DbasSyncTask, "_check_credential_freshness",
                         return_value=(MagicMock(name="target"), None)), \
            patch("tasks.dbas_sync.run_sync", new=AsyncMock(side_effect=_error())), \
            patch("database.get_session", return_value=MagicMock()):
        result, stored, history = await _run_through_engine(test_engine, monkeypatch, _Sync)

    assert result.success is False
    assert result.message == "Sync failed during execution"
    assert result.error.startswith("RuntimeError")
    _assert_clean(stored)
    _assert_clean(history)


# ---------------------------------------------------------------------------
# Runtime: the logo restore report
# ---------------------------------------------------------------------------
LOGO_UPSTREAM_PROBE = f'Logo upload failed: 403 - {{"detail":"bad api key {REGISTERED}"}}'


def _upload_record():
    import base64

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    return {
        "id": 1, "name": "Upload Logo", "filename": "logo.png",
        "content_type": "image/png", "content_b64": base64.b64encode(png).decode(),
    }


def _url_record():
    return {"id": 2, "name": "Remote Logo", "url": "https://cdn.example/x.png"}


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", [
    _error,
    lambda: RuntimeError(LOGO_UPSTREAM_PROBE),
    lambda: RuntimeError(f"marker {REGISTERED} without any path marker"),
], ids=["chained_url", "upstream_body", "bare_registered"])
@pytest.mark.parametrize("record", [_upload_record, _url_record], ids=["upload", "url"])
async def test_logo_restore_report_stores_no_raw_exception_text(make_error, record):
    from dbas.importers.logos import import_logos
    from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger

    client = MagicMock()
    client.get_all_logos_paginated = AsyncMock(return_value=[])
    client.upload_logo_file = AsyncMock(side_effect=make_error())
    client.create_logo = AsyncMock(side_effect=make_error())
    report = RestoreReport(is_dry_run=False)
    await import_logos(
        archive_logos=[record()], client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="f88y3-14"), remap=IdRemapTable(),
    )

    cat = report.category(EntityType.LOGO)
    assert cat.failed == 1, report.model_dump()
    (detail,) = cat.failure_details
    _assert_clean(detail.message)
    _assert_clean(report.model_dump_json())
    assert detail.message


@pytest.mark.asyncio
async def test_logo_restore_report_keeps_the_upstream_status():
    from dbas.importers.logos import import_logos
    from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger

    client = MagicMock()
    client.get_all_logos_paginated = AsyncMock(return_value=[])
    client.upload_logo_file = AsyncMock(side_effect=RuntimeError(LOGO_UPSTREAM_PROBE))
    report = RestoreReport(is_dry_run=False)
    await import_logos(
        archive_logos=[_upload_record()], client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="f88y3-14"), remap=IdRemapTable(),
    )
    (detail,) = report.category(EntityType.LOGO).failure_details
    assert "bad api key" in detail.message
    assert REGISTERED not in detail.message
