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
    CAUSE_REGISTERED,
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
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
    # f88y3.15 slice B1: the five routers with the most hits under the
    # widened guard (SEC-7).
    "routers/epg.py",
    "routers/tasks.py",
    "routers/stats.py",
    "routers/normalization.py",
    "routers/channel_groups.py",
    # f88y3.15 slice B2: the other 14 routers SEC-7 reported (132 hits).
    "routers/stream_stats.py",
    "routers/settings.py",
    "routers/channel_merges.py",
    "routers/event_sync_reviews.py",
    "routers/tags.py",
    "routers/cloud_targets.py",
    "routers/profiles.py",
    "routers/streams.py",
    "routers/alert_methods.py",
    "routers/sync_targets.py",
    "routers/health.py",
    "routers/event_sync_exclusions.py",
    "routers/client_errors.py",
    "routers/m3u_digest.py",
    # f88y3.16 slice C1: the non-router modules with the most hits under the
    # widened guard (SEC-7 S7-5), plus the media clients and the Discord
    # alert method. Stream URLs reach stream_prober's logs.
    "main.py",
    "stream_prober.py",
    "bandwidth_tracker.py",
    "channel_pipeline_executor.py",
    "jellyfin_client.py",
    "plex_client.py",
    "alert_methods_discord.py",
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
        # f88y3.14: this line logs the task's STORED message, which is now the
        # safe mapping (type name, no exception text); the scrubbed chain is
        # the scheduler's line checked above.
        text_logger, text_fragment = text_line
        lines = [r.getMessage() for r in caplog.records
                 if r.name == text_logger and text_fragment in r.getMessage()]
        assert lines and "RuntimeError (see the server log for details)" in lines[0], lines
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


# -- security review follow-ups (S7-1, S7-2, S7-6) ---------------------------
# The reviewer's probe: an upstream body that names a registered secret and no
# path/url marker, so the logos importer's marker check let it through raw.
LOGO_PROBE = f'Logo upload failed: 403 - {{"detail":"bad api key {REGISTERED}"}}'


def _destination_read_error():
    from dbas.destination_read import DestinationReadError

    return DestinationReadError(
        "bulk_delete_logos", category="authentication",
        diagnostic=f"bad api key {REGISTERED}", status_code=403,
    )


# (failing call, its error, the WARN line it produces, a fragment that must
# survive the redaction).
LOGO_FAILURES = [
    ("list", lambda: RuntimeError(LOGO_PROBE), "Could not list destination logos", "bad api key"),
    ("list", _destination_read_error, "Could not list destination logos",
     "category=authentication"),
    ("bulk_delete", lambda: RuntimeError(LOGO_PROBE), "Bulk-delete pre-step failed",
     "bad api key"),
    ("bulk_delete", _destination_read_error, "Bulk-delete pre-step failed",
     "category=authentication"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failing", "error", "line", "kept"), LOGO_FAILURES,
                         ids=["list_probe", "list_destination_read",
                              "bulk_delete_probe", "bulk_delete_destination_read"])
async def test_logo_restore_failure_logs_never_carry_a_registered_secret(
    caplog, failing, error, line, kept
):
    """S7-1: both best-effort WARN lines of the logos importer. The marker
    check passed the probe body through, and a ``DestinationReadError`` was
    returned raw; neither swept registered secrets."""
    from dbas.importers.logos import import_logos
    from dbas.restore_contracts import IdRemapTable, RestoreReport, RollbackLedger

    client = MagicMock()
    if failing == "list":
        client.get_all_logos_paginated = AsyncMock(side_effect=error())
    else:
        client.get_all_logos_paginated = AsyncMock(return_value=[{"id": 9, "name": "x"}])
        client.bulk_delete_logos = AsyncMock(side_effect=error())
    with caplog.at_level("DEBUG", logger="dbas.importers.logos"):
        await import_logos(
            archive_logos=[], client=client, selected=True,
            report=RestoreReport(is_dry_run=False),
            ledger=RollbackLedger(restore_id="f88y3-13"), remap=IdRemapTable(),
            clear_existing=(failing == "bulk_delete"),
        )

    records = [r for r in caplog.records if r.name == "dbas.importers.logos"]
    matching = [r for r in records if line in r.getMessage()]
    assert len(matching) == 1, [r.getMessage() for r in records]
    for record in records:
        assert REGISTERED not in record.getMessage(), record.getMessage()
    # The diagnostic survives around the redaction, at the same level.
    assert kept in matching[0].getMessage()
    assert matching[0].levelname == "WARNING"


@pytest.mark.asyncio
async def test_debug_bundle_failed_channel_page_log_is_scrubbed(caplog):
    """S7-2: a page that gave up comes back from ``gather(...,
    return_exceptions=True)`` as the exception itself, and was logged raw."""
    from routers.channel_pipeline import _DEBUG_BUNDLE_PAGE_SIZE, _fetch_all_channels

    async def get_channels(page, page_size):
        if page == 1:
            return {"count": _DEBUG_BUNDLE_PAGE_SIZE + 1, "results": [{"id": 1}]}
        raise _error()

    client = MagicMock()
    client.get_channels = get_channels
    with caplog.at_level("DEBUG", logger="routers.channel_pipeline"):
        channels, report = await _fetch_all_channels(client)

    assert channels == [{"id": 1}]
    assert report["failed_pages"] == [2] and report["complete"] is False
    _assert_scrubbed(caplog, "routers.channel_pipeline", "channel page 2 gave up",
                     chain=False)
    record = next(r for r in caplog.records if "channel page 2 gave up" in r.getMessage())
    assert record.levelname == "WARNING"


def test_media_diagnostic_sweeps_registered_secrets():
    """S7-6: ``redact_media_diagnostic`` is a guard REDACTOR, so it must sweep
    process-registered secrets as well as its own API key."""
    from media_connection_errors import redact_media_diagnostic

    result = redact_media_diagnostic(
        f"context {REGISTERED} and {CAUSE_REGISTERED}\nX-Emby-Token: own-key-f88y3\n"
        f"via {UNREGISTERED_URL}",
        "own-key-f88y3",
    )
    assert REGISTERED not in result and CAUSE_REGISTERED not in result
    assert "own-key-f88y3" not in result
    for secret in ("p3hob5pw", "xc3hob5user", "xc3hob5pass", "q3hob5pw"):
        assert secret not in result
    assert result.startswith("context ")
    assert "X-Emby-Token: ***REDACTED***" in result
