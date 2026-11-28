"""The DBAS restore never reads or deletes a caller-chosen path (bead iuf0f).

``POST /api/tasks/{task_id}/run`` used to forward ad-hoc ``dbas_restore``
parameters verbatim, including any ``artifact_path``. Because
``cleanup_artifact`` defaults to True, an admin request naming an arbitrary
file had the task delete that file after the run, bypassing the private
snapshot binding of ``POST /api/backup/restore-dbas-saved``.

The layers pinned here:

* the run endpoint refuses an ``artifact_path`` key outright (no legitimate
  caller sends it there: both HTTP restore routes call the engine in-process);
  the schedule validator refuses it too, and the engine applies that validator
  to a manual ``schedule_id`` run, so an old stored schedule cannot replay one;
* a task-config ``PATCH`` refuses a non-null ``artifact_path`` and an armed
  ``confirm_apply``;
* at execute time the task binds its artifact to the private restore pool
  (resolved directory inside the pool, final component a regular non-symlink
  file) before opening it, whatever channel configured it;
* cleanup deletes only such an in-pool file, as defence in depth;
* the saved-restore route refuses a hard-linked source before snapshotting.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from routers import backup
from tasks.dbas_restore import DbasRestoreTask

_RUN_URL = "/api/tasks/dbas_restore/run"
_JUNK = b"not a zip archive; the restore fails and reaches cleanup"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    private = tmp_path / "restore_uploads"
    private.mkdir(mode=0o700)
    monkeypatch.setattr(backup, "_DBAS_RESTORE_TMP_DIR", private)
    return private


@pytest.fixture
def outside(tmp_path):
    victim = tmp_path / "outside" / "victim.zip"
    victim.parent.mkdir()
    victim.write_bytes(_JUNK)
    return victim


def _engine():
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    return MagicMock(run_task=AsyncMock(return_value=result))


def _no_path_in(text: str, *paths) -> None:
    for path in paths:
        assert str(path) not in text
        assert os.path.basename(str(path)) not in text


# ---------------------------------------------------------------------------
# Run endpoint: an artifact_path key is refused before the engine is reached.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRunEndpointRefusesArtifactPath:
    @pytest.mark.parametrize("value", ["/etc/passwd", "outside", "pool", None])
    async def test_artifact_path_key_present_is_refused(
        self, async_client, pool, outside, value
    ):
        """Refuse, not pool-only: no caller of the run endpoint sends a path.

        The upload and saved restores hand the engine their pool path
        in-process (``engine.run_task``), never through this endpoint, so even
        a pool path (or an explicit null) arriving here is refused.
        """
        in_pool = pool / "ecm-restore-abcdefgh.zip"
        in_pool.write_bytes(_JUNK)
        supplied = {"outside": str(outside), "pool": str(in_pool)}.get(value, value)
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": supplied}}
            )
        assert response.status_code == 422
        _no_path_in(response.json()["detail"], outside, in_pool, "/etc/passwd")
        engine.run_task.assert_not_called()
        assert outside.read_bytes() == _JUNK
        assert in_pool.read_bytes() == _JUNK

    async def test_parameters_without_artifact_path_still_reach_the_engine(
        self, async_client
    ):
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"confirm_apply": False}}
            )
        assert response.status_code == 200
        engine.run_task.assert_awaited_once()

    async def test_registry_failure_fails_closed_for_privileged_task(
        self, async_client, outside
    ):
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine), patch(
            "task_registry.get_registry", side_effect=RuntimeError("registry down")
        ):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": str(outside)}}
            )
        assert response.status_code == 503
        _no_path_in(response.json()["detail"], outside)
        engine.run_task.assert_not_called()

    async def test_ordinary_task_still_runs_when_registry_is_down(self, async_client):
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine), patch(
            "task_registry.get_registry", side_effect=RuntimeError("registry down")
        ):
            response = await async_client.post("/api/tasks/stream_probe/run")
        assert response.status_code == 200
        engine.run_task.assert_awaited_once()


class TestScheduleParametersRefuseArtifactPath:
    def test_task_validators_refuse_artifact_path(self):
        # Opted in, so the engine also applies this to a manual schedule_id run.
        assert DbasRestoreTask.validate_manual_schedule_replay is True
        for validator in (
            DbasRestoreTask.validate_run_parameters,
            DbasRestoreTask.validate_schedule_parameters,
        ):
            with pytest.raises(ValueError) as caught:
                validator({"artifact_path": "/etc/passwd"})
            assert "/etc/passwd" not in str(caught.value)
            validator(None)
            validator({"confirm_apply": False})

    def test_schedule_route_validator_refuses_artifact_path(self):
        from routers.tasks import _validate_schedule_parameters

        with pytest.raises(HTTPException) as caught:
            _validate_schedule_parameters("dbas_restore", {"artifact_path": "/etc/passwd"})
        assert caught.value.status_code == 422
        assert "/etc/passwd" not in str(caught.value.detail)


@pytest.mark.asyncio
async def test_manual_run_of_a_stored_schedule_with_artifact_path_is_refused(
    async_client, test_session, pool, outside
):
    """F1: a schedule stored before the validator existed cannot replay a path."""
    from models import ScheduledTask, TaskSchedule
    from task_engine import TaskEngine
    from task_registry import get_registry

    test_session.add(
        ScheduledTask(
            task_id="dbas_restore", task_name="DBAS Restore", enabled=False,
            schedule_type="manual",
        )
    )
    schedule = TaskSchedule(
        task_id="dbas_restore", name="legacy", enabled=False,
        schedule_type="interval", interval_seconds=3600,
        parameters=json.dumps(
            {"artifact_path": str(outside), "cleanup_artifact": True}
        ),
    )
    test_session.add(schedule)
    test_session.commit()

    instance = get_registry().get_task_instance("dbas_restore")
    applied = []
    real_update = instance.update_config

    def record(config):
        applied.append(dict(config))
        real_update(config)

    engine = TaskEngine()
    with patch("task_engine.get_engine", return_value=engine), patch.object(
        instance, "update_config", side_effect=record
    ), patch.object(instance, "execute", AsyncMock()) as execute, patch.object(
        TaskEngine, "_notify_task_result", AsyncMock()
    ):
        response = await async_client.post(_RUN_URL, json={"schedule_id": schedule.id})

    body = response.json()
    # The run endpoint returns the engine's TaskResult: a refused, failed run.
    assert response.status_code == 200
    assert body["success"] is False
    assert "artifact_path cannot be supplied to a manual run" in body["message"]
    _no_path_in(json.dumps(body), outside)
    execute.assert_not_called()
    assert not any(cfg.get("artifact_path") for cfg in applied)
    assert instance.artifact_path is None
    assert outside.read_bytes() == _JUNK


@pytest.mark.asyncio
async def test_manual_replay_validation_is_opt_in_for_channel_pipeline():
    """R1: auto_creation's stale-selection audit record keeps its manual origin.

    Only tasks that opt in (``validate_manual_schedule_replay``) get their
    stored row validated by the engine on a manual Run Now. ChannelPipelineTask
    does not: its own boundary records the stale selection as a ``manual`` run
    of schedule 22, which the engine-level check used to turn into a
    ``scheduled_selected`` run with no schedule.
    """
    from selected_pipeline_rules import SelectedRuleValidationError
    from task_engine import TaskEngine
    from tasks.channel_pipeline import ChannelPipelineTask

    assert ChannelPipelineTask.validate_manual_schedule_replay is False
    error = SelectedRuleValidationError(
        "selected_rules_not_runnable",
        "Every selected rule must be runnable",
        issues=[{"rule_id": 7, "rule_name": "D", "reason": "disabled"}],
    )
    pipeline = AsyncMock()
    pipeline.start_selected_execution.return_value = 61
    task = ChannelPipelineTask()
    registry = MagicMock()
    registry.get_task_instance.return_value = task
    with patch("task_engine.get_registry", return_value=registry), patch(
        "selected_pipeline_rules.load_selected_rule_snapshots", side_effect=error
    ), patch(
        "channel_pipeline_engine.get_channel_pipeline_engine", return_value=pipeline
    ), patch("task_engine.log_entry"), patch.object(
        TaskEngine, "_notify_task_result", AsyncMock()
    ), patch("task_engine.get_session", MagicMock()):
        result = await TaskEngine()._execute_task(
            "auto_creation",
            triggered_by="manual",
            parameters={"rule_ids": [4, 7]},
            schedule_id=22,
        )

    assert result.success is False
    kwargs = pipeline.start_selected_execution.await_args.kwargs
    assert kwargs["triggered_by"] == "manual"
    assert kwargs["execution_origin"]["schedule_id"] == 22


@pytest.mark.asyncio
async def test_upload_restore_route_passes_the_pool_binding_end_to_end(
    async_client, pool, monkeypatch
):
    """Route -> real engine -> real _execute_run, no task or engine mocks.

    The upload route stages into the pool, so the run gets past the binding
    and fails later, on the invalid zip, never with the pool refusal.
    """
    from task_engine import TaskEngine

    scheduled = []
    real_create_task = asyncio.create_task

    def capture(coro, *args, **kwargs):
        task = real_create_task(coro, *args, **kwargs)
        scheduled.append(task)
        return task

    monkeypatch.setattr(backup.asyncio, "create_task", capture)
    engine = TaskEngine()
    with patch("task_engine.get_engine", return_value=engine), patch.object(
        TaskEngine, "_notify_task_result", AsyncMock()
    ):
        response = await async_client.post(
            "/api/backup/restore-dbas",
            files={"file": ("artifact.zip", b"PK\x03\x04 not a zip", "application/zip")},
        )
        assert response.status_code == 200
        assert len(scheduled) == 1
        (result,) = await asyncio.gather(*scheduled)

    assert result is not None
    assert result.success is False
    assert "private restore pool" not in result.message
    assert "missing" not in result.message.lower()
    assert list(pool.iterdir()) == []  # in-pool upload temp cleaned up


# ---------------------------------------------------------------------------
# F2: the task-config PATCH cannot stage a path or arm an apply.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestConfigPatch:
    async def test_patch_artifact_path_is_refused(self, async_client, outside):
        response = await async_client.patch(
            "/api/tasks/dbas_restore", json={"config": {"artifact_path": str(outside)}}
        )
        assert response.status_code == 422
        _no_path_in(response.json()["detail"], outside)
        from task_registry import get_registry

        assert get_registry().get_task_instance("dbas_restore").artifact_path is None

    async def test_patch_confirm_apply_true_is_refused(self, async_client):
        response = await async_client.patch(
            "/api/tasks/dbas_restore", json={"config": {"confirm_apply": True}}
        )
        assert response.status_code == 422
        from task_registry import get_registry

        assert get_registry().get_task_instance("dbas_restore").confirm_apply is False

    async def test_patch_of_the_editor_baseline_is_accepted(self, async_client):
        """TaskEditorModal sends the whole get_config() back when it is dirty."""
        baseline = DbasRestoreTask().get_config()
        assert baseline["artifact_path"] is None
        response = await async_client.patch(
            "/api/tasks/dbas_restore", json={"config": baseline}
        )
        assert response.status_code == 200

    def test_engine_baseline_restore_still_applies(self):
        task = DbasRestoreTask()
        baseline = task.get_config()
        task.update_config({"artifact_path": "x", "confirm_apply": True})
        task.restore_invocation_config(baseline)
        assert task.artifact_path is None
        assert task.confirm_apply is False


# ---------------------------------------------------------------------------
# F2: execute-time binding. The task never opens an out-of-pool artifact.
# ---------------------------------------------------------------------------


def _out_of_pool(kind, pool, outside):
    if kind == "outside":
        return outside
    if kind == "traversal":
        return pool / ".." / "outside" / outside.name
    if kind == "symlink":
        link = pool / "ecm-restore-abcdefgh.zip"
        link.symlink_to(outside)
        return link
    if kind == "symlinked_dir":
        hop = pool / "ecm-saved-restore-abcdefgh"
        hop.symlink_to(outside.parent, target_is_directory=True)
        return hop / outside.name
    if kind == "directory":
        directory = pool / "ecm-restore-abcdefgh.zip"
        directory.mkdir()
        return directory
    raise AssertionError(kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["outside", "traversal", "symlink", "symlinked_dir", "directory"]
)
async def test_execute_refuses_out_of_pool_artifact_before_opening(
    pool, outside, kind, caplog
):
    caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
    path = _out_of_pool(kind, pool, outside)
    task = DbasRestoreTask()
    task.update_config({"artifact_path": str(path), "cleanup_artifact": True})
    with patch("dbas.artifact_crypto.is_encrypted_artifact") as sniff, patch(
        "tasks.dbas_restore.zipfile.ZipFile"
    ) as opened:
        result = await task.execute()
    assert result.success is False
    assert "private restore pool" in result.message
    _no_path_in(result.message, outside, path)
    _no_path_in("\n".join(r.getMessage() for r in caplog.records), outside)
    sniff.assert_not_called()
    opened.assert_not_called()
    assert outside.read_bytes() == _JUNK
    assert os.path.lexists(path)


@pytest.mark.asyncio
async def test_missing_pool_artifact_keeps_its_missing_message(pool):
    task = DbasRestoreTask()
    task.update_config({"artifact_path": str(pool / "ecm-restore-abcdefgh.zip")})
    result = await task.execute()
    assert result.success is False
    assert "missing" in result.message.lower()


# ---------------------------------------------------------------------------
# Cleanup: defence in depth, exercised directly.
# ---------------------------------------------------------------------------


def _refusal_logged(caplog) -> bool:
    return any(
        record.levelno == logging.WARNING
        and "outside the private restore pool" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("kind", ["outside", "traversal", "symlink", "symlinked_dir"])
def test_cleanup_never_removes_out_of_pool_path(pool, outside, kind, caplog):
    caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
    path = _out_of_pool(kind, pool, outside)
    task = DbasRestoreTask()
    task.cleanup_artifact = True
    task._cleanup(path)
    assert outside.read_bytes() == _JUNK
    assert os.path.lexists(path)
    assert _refusal_logged(caplog)
    _no_path_in("\n".join(r.getMessage() for r in caplog.records), outside)


@pytest.mark.asyncio
class TestPoolArtifactsAreCleanedUp:
    async def test_pool_upload_temp_is_removed(self, pool, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        artifact = pool / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        task = DbasRestoreTask()
        task.update_config({"artifact_path": str(artifact), "cleanup_artifact": True})
        result = await task.execute()
        assert result.success is False  # junk bytes: refused at the zip stage
        assert not artifact.exists()
        assert not _refusal_logged(caplog)

    async def test_pool_saved_snapshot_is_removed(self, pool, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        snapshot_dir = pool / "ecm-saved-restore-abcdefgh"
        snapshot_dir.mkdir(mode=0o700)
        artifact = snapshot_dir / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        task = DbasRestoreTask()
        task.update_config({"artifact_path": str(artifact), "cleanup_artifact": True})
        await task.execute()
        assert not artifact.exists()
        assert not _refusal_logged(caplog)

    async def test_cleanup_disabled_still_keeps_pool_file(self, pool):
        artifact = pool / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        task = DbasRestoreTask()
        task.update_config({"artifact_path": str(artifact), "cleanup_artifact": False})
        await task.execute()
        assert artifact.read_bytes() == _JUNK


def test_decrypted_cleanup_failure_logs_no_path(tmp_path, caplog):
    """N2: an OSError carries its filename; the warning must not."""
    caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
    undeletable = tmp_path / "ecm-restore-dec-secretname.zip"
    undeletable.mkdir()  # exists(), but unlink() raises with the path attached
    DbasRestoreTask()._cleanup_decrypted(undeletable)
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "Failed to clean up decrypted temp" in messages
    _no_path_in(messages, undeletable)


# ---------------------------------------------------------------------------
# N-4: a hard-linked saved backup is neither snapshotted nor parsed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hard_linked_saved_backup_is_refused_without_snapshot(
    async_client, tmp_path, monkeypatch, pool
):
    saved = tmp_path / "backups"
    saved.mkdir()
    monkeypatch.setattr(backup, "BACKUPS_DIR", saved)
    elsewhere = tmp_path / "elsewhere.zip"
    elsewhere.write_bytes(b"bytes reachable through a second name")
    name = "ecm-backup-2026-01-01_000000.zip"
    os.link(elsewhere, saved / name)
    assert os.stat(saved / name).st_nlink == 2

    created = []
    real_create_task = asyncio.create_task
    monkeypatch.setattr(
        backup.asyncio,
        "create_task",
        lambda coro, *a, **k: created.append(real_create_task(coro, *a, **k)),
    )
    engine = MagicMock(run_task=AsyncMock())
    with patch("task_engine.get_engine", return_value=engine):
        response = await async_client.post(
            "/api/backup/restore-dbas-saved", json={"filename": name}
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Backup not found"
    engine.run_task.assert_not_called()
    assert not created
    assert list(pool.iterdir()) == []
    assert elsewhere.read_bytes() == b"bytes reachable through a second name"
