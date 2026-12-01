"""Modules the backup, restore and task paths delegate to log no raw
exception text (enhancedchannelmanager-f88y3.13, slice A).

The SEC-6 review ran the 3hob5 log guard over the modules ``routers/backup.py``
delegates to and found raw exception logging in each: ``logger.exception``
(whose traceback is the original, unscrubbed one), ``exc_info=True``, and an
exception passed as a bare ``%s`` argument. A Dispatcharr error can quote a
provider URL with credentials, and its ``__cause__`` can carry more. The
persistent JSON handler scrubs, but stdout (the docker log) does not.

Each site now logs ``redact_exception(e)`` (the whole chain, scrubbed) where
it kept a traceback and ``redact_exception_text(e)`` for message text, at the
same level as before. The guard below runs, widened, over every one of those
modules and the three routers already guarded; the runtime tests push a
registered secret and a credential URL through four real failure paths.
"""
from __future__ import annotations

import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from tests.security._exception_text_ast import LOCAL_TEXT_MARKER
from tests.security.test_channels_router_log_redaction import (
    SECRETS,
    _error,
    _raw_exception_log_calls,
)

BACKEND = Path(__file__).resolve().parents[2]

GUARDED_MODULES = sorted([
    "routers/channels.py",
    "routers/channel_pipeline.py",
    "routers/backup.py",
    "tasks/dbas_restore.py",
    "notification_migration.py",
    "tasks/dbas_backup.py",
    "tasks/dbas_sync.py",
    "dbas/placeholder_rebind.py",
    "dispatcharr_client.py",
    "config.py",
    "tasks/yaml_backup.py",
    "task_engine.py",
    # Not in the SEC-6 list: the runtime task-failure test found its
    # ``logger.exception("Task error")`` was the line a failing task reaches.
    "task_scheduler.py",
    "database.py",
] + [
    str(path.relative_to(BACKEND))
    for path in (BACKEND / "dbas" / "importers").glob("*.py")
])


def test_guarded_module_list_names_real_files():
    """A renamed module must not drop silently out of the guard."""
    missing = [name for name in GUARDED_MODULES if not (BACKEND / name).is_file()]
    assert missing == []
    assert len([n for n in GUARDED_MODULES if n.startswith("dbas/importers/")]) >= 9


@pytest.mark.parametrize("module", GUARDED_MODULES)
def test_no_guarded_module_log_passes_a_raw_exception(module):
    assert _raw_exception_log_calls((BACKEND / module).read_text()) == []


@pytest.mark.parametrize("module", GUARDED_MODULES)
def test_every_local_text_exemption_names_its_reason(module):
    bare = [
        line.strip() for line in (BACKEND / module).read_text().splitlines()
        if LOCAL_TEXT_MARKER in line
        and not line.split(LOCAL_TEXT_MARKER, 1)[1].strip()
    ]
    assert bare == []


# -- runtime: the captured records ------------------------------------------

def _assert_scrubbed(caplog, logger_name: str, fragment: str, *, chain: bool) -> None:
    records = [r for r in caplog.records if r.name == logger_name]
    matching = [r for r in records if fragment in r.getMessage()]
    assert matching, [r.getMessage()[:160] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        # No raw traceback rides alongside the scrubbed one.
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    message = matching[0].getMessage()
    # The diagnostic survives, scrubbed.
    assert "outer-marker" in message
    if chain:
        assert "Traceback" in message and "cause-marker" in message


@pytest.mark.asyncio
async def test_dbas_restore_orchestration_failure_is_scrubbed(tmp_path, caplog):
    from tasks.dbas_restore import DbasRestoreTask

    artifact = tmp_path / "artifact.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("manifest.yaml", "x: 1\n")
    task = DbasRestoreTask()
    with patch("routers.backup.validate_artifact_manifest", return_value={}), \
            patch("dbas.restore_artifact.decode_artifact_to_plan", return_value=MagicMock()), \
            patch("dbas.restore_artifact.logo_content_provider", return_value=None), \
            patch("dispatcharr_client.get_client", return_value=MagicMock()), \
            patch("dbas.destination_read.destination_read_reason", new=AsyncMock(return_value=None)), \
            patch("dbas.restore_orchestrator.run_dry_run", new=AsyncMock(side_effect=_error())), \
            caplog.at_level("DEBUG", logger="tasks.dbas_restore"):
        result = await task._run_restore(datetime.utcnow(), artifact)

    assert result.success is False
    assert result.error == "Restore failed during orchestration"
    _assert_scrubbed(caplog, "tasks.dbas_restore", "Restore orchestration failed", chain=True)
    record = next(r for r in caplog.records if "Restore orchestration failed" in r.getMessage())
    assert record.levelname == "ERROR"


def test_notification_migration_failures_are_scrubbed(caplog):
    import notification_migration

    manager = MagicMock()
    manager.load_methods.side_effect = _error()
    with patch.object(notification_migration, "migrate_legacy_notification_settings",
                      side_effect=_error()), \
            patch("alert_methods.get_alert_manager", return_value=manager), \
            caplog.at_level("DEBUG", logger="notification_migration"):
        notification_migration.migrate_after_settings_restore()

    _assert_scrubbed(caplog, "notification_migration",
                     "Post-restore notification migration failed", chain=False)
    _assert_scrubbed(caplog, "notification_migration",
                     "Could not reload alert methods after restore", chain=False)
    assert {r.levelname for r in caplog.records if r.name == "notification_migration"} == {"WARNING"}


class _TaskFailure:
    """A task whose ``execute`` raises (``TaskScheduler.run`` catches it), or
    whose ``run`` itself raises (the engine's own handler catches it)."""

    @staticmethod
    def build(where: str):
        from task_scheduler import TaskScheduler

        class _RaisingTask(TaskScheduler):
            task_id = f"test_f88y3_13_raising_{where}"
            task_name = "F88y3.13 Raising Test"
            task_description = "Synthetic task that raises a chained error."
            default_enabled = False

            async def execute(self):
                raise _error()

            if where == "run":
                async def run(self, *args, **kwargs):
                    raise _error()

        return _RaisingTask


# (where the error is raised, the logger and line that must carry the scrubbed
# chain, then a second line that carries the scrubbed message only).
TASK_FAILURES = [
    ("execute", ("task_scheduler", "Task error"), ("task_engine", "Task failed")),
    ("run", ("task_engine", "Task execution failed"), None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("where", "chain_line", "text_line"), TASK_FAILURES,
                         ids=[where for where, _, _ in TASK_FAILURES])
async def test_task_engine_task_failure_is_scrubbed(
    test_engine, monkeypatch, caplog, where, chain_line, text_line
):
    import database
    import task_registry
    from models import ScheduledTask
    from task_engine import TaskEngine
    from task_scheduler import ScheduleConfig, ScheduleType

    _RaisingTask = _TaskFailure.build(where)
    SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", SessionLocal)
    session = SessionLocal()
    try:
        session.add(ScheduledTask(
            task_id=_RaisingTask.task_id, task_name=_RaisingTask.task_name,
            description=_RaisingTask.task_description, enabled=True,
            schedule_type="manual", send_alerts=False, show_notifications=False,
        ))
        session.commit()
    finally:
        session.close()

    registry = task_registry.get_registry()
    registry.register(_RaisingTask)
    registry._instances[_RaisingTask.task_id] = _RaisingTask(
        ScheduleConfig(schedule_type=ScheduleType.MANUAL)
    )
    engine = TaskEngine()
    engine._create_notification_callback = AsyncMock(return_value={"id": 1})
    engine._update_notification_callback = AsyncMock()
    engine._delete_notification_callback = AsyncMock()
    try:
        with patch("services.notification_service.create_notification_internal",
                   new=AsyncMock(return_value={"id": 2})), \
                caplog.at_level("DEBUG"):
            await engine._execute_task(task_id=_RaisingTask.task_id, triggered_by="test")
    finally:
        registry.unregister(_RaisingTask.task_id)
        registry._instances.pop(_RaisingTask.task_id, None)

    logger_name, fragment = chain_line
    _assert_scrubbed(caplog, logger_name, fragment, chain=True)
    record = next(r for r in caplog.records
                  if r.name == logger_name and fragment in r.getMessage())
    assert record.levelname == "ERROR"
    if text_line is not None:
        _assert_scrubbed(caplog, *text_line, chain=False)
    for other in ("task_engine", "task_scheduler"):
        for logged in [r for r in caplog.records if r.name == other]:
            for secret in SECRETS:
                assert secret not in logged.getMessage()


@pytest.mark.asyncio
async def test_dispatcharr_client_epg_refresh_failure_is_scrubbed(caplog):
    from config import DispatcharrSettings
    from dispatcharr_client import DispatcharrClient

    client = DispatcharrClient(DispatcharrSettings(
        url="http://dispatcharr-f88y3-13.invalid:9191", auth_method="api_key",
        api_key="test-only-f88y3-13-api-key",
    ))
    client.get_epg_sources = AsyncMock(return_value=[
        {"id": 3, "name": "Guide", "source_type": "xmltv", "is_active": True},
    ])
    client.refresh_epg_source = AsyncMock(side_effect=_error())
    with caplog.at_level("DEBUG", logger="dispatcharr_client"):
        result = await client.trigger_epg_import()

    assert result["success"] is False
    _assert_scrubbed(caplog, "dispatcharr_client", "EPG refresh failed for Guide", chain=False)
    record = next(r for r in caplog.records if "EPG refresh failed" in r.getMessage())
    assert record.levelname == "ERROR"


def test_dispatcharr_client_cache_invalidation_failure_is_scrubbed(caplog):
    from dispatcharr_client import _invalidate_epg_match_cache

    with patch("cache.get_cache", side_effect=_error()), \
            caplog.at_level("DEBUG", logger="dispatcharr_client"):
        _invalidate_epg_match_cache()

    _assert_scrubbed(caplog, "dispatcharr_client", "Could not invalidate EPG match cache",
                     chain=True)
    record = next(r for r in caplog.records if "invalidate EPG match cache" in r.getMessage())
    assert record.levelname == "WARNING"
