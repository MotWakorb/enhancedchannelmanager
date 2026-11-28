"""The DBAS restore never consumes or deletes a caller-chosen path (bead iuf0f).

``POST /api/tasks/{task_id}/run`` used to forward ad-hoc ``dbas_restore``
parameters verbatim, including any ``artifact_path``. Because
``cleanup_artifact`` defaults to True, an admin request naming an arbitrary
file had the task delete that file after the run, bypassing the private
snapshot binding of ``POST /api/backup/restore-dbas-saved``.

Three layers are pinned here:

* the run endpoint refuses ``artifact_path`` outright (no legitimate caller
  sends it there: both HTTP restore routes call the engine in-process), and the
  schedule validator refuses it too, so it cannot be persisted and replayed;
* ``DbasRestoreTask`` cleanup deletes only a regular, non-symlink file whose
  resolved location is inside the private restore pool, whatever path it was
  handed and however it was invoked;
* the saved-restore route refuses a hard-linked source before snapshotting.
"""
from __future__ import annotations

import asyncio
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


def _assert_fixed_refusal(response, *paths):
    assert response.status_code == 422
    detail = response.json()["detail"]
    for path in paths:
        assert str(path) not in detail
        assert path.name not in detail


# ---------------------------------------------------------------------------
# Run endpoint: artifact_path is refused before the engine is reached.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRunEndpointRefusesArtifactPath:
    @pytest.mark.parametrize("victim", ["/etc/passwd", "outside"])
    async def test_outside_path_is_refused_and_survives(
        self, async_client, pool, outside, victim
    ):
        target = outside if victim == "outside" else victim
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": str(target)}}
            )
        _assert_fixed_refusal(response, outside)
        assert "/etc/passwd" not in response.json()["detail"]
        engine.run_task.assert_not_called()
        assert outside.read_bytes() == _JUNK
        assert os.path.exists("/etc/passwd")

    async def test_symlink_inside_pool_is_refused(self, async_client, pool, outside):
        link = pool / "ecm-restore-abcdefgh.zip"
        link.symlink_to(outside)
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": str(link)}}
            )
        _assert_fixed_refusal(response, outside, link)
        engine.run_task.assert_not_called()
        assert link.is_symlink()
        assert outside.read_bytes() == _JUNK

    async def test_dotdot_traversal_is_refused(self, async_client, pool, outside):
        traversal = pool / ".." / "outside" / outside.name
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": str(traversal)}}
            )
        _assert_fixed_refusal(response, outside)
        engine.run_task.assert_not_called()
        assert outside.read_bytes() == _JUNK

    async def test_pool_path_is_refused_too(self, async_client, pool):
        """Refuse, not pool-only: no caller of the run endpoint sends a path.

        The upload and saved restores hand the engine their pool path
        in-process (``engine.run_task``), never through this endpoint, so a
        pool path arriving here is never a legitimate flow.
        """
        artifact = pool / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        engine = _engine()
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                _RUN_URL, json={"parameters": {"artifact_path": str(artifact)}}
            )
        _assert_fixed_refusal(response, artifact)
        engine.run_task.assert_not_called()
        assert artifact.read_bytes() == _JUNK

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
        assert str(outside) not in response.json()["detail"]
        engine.run_task.assert_not_called()
        assert outside.read_bytes() == _JUNK


class TestScheduleParametersRefuseArtifactPath:
    def test_task_validators_refuse_artifact_path(self):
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


# ---------------------------------------------------------------------------
# Task cleanup: defence in depth for every other way the task can be driven.
# ---------------------------------------------------------------------------


async def _run_direct(path) -> DbasRestoreTask:
    task = DbasRestoreTask()
    task.update_config({"artifact_path": str(path), "cleanup_artifact": True})
    result = await task.execute()
    assert result.success is False  # junk bytes: the restore fails, then cleans up
    return task


def _refusal_logged(caplog) -> bool:
    return any(
        record.levelno == logging.WARNING
        and "outside the private restore pool" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
class TestCleanupStaysInsideThePool:
    async def test_direct_outside_path_survives_with_warning(self, pool, outside, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        await _run_direct(outside)
        assert outside.read_bytes() == _JUNK
        assert _refusal_logged(caplog)
        assert not any(str(outside) in record.getMessage() for record in caplog.records)

    async def test_direct_traversal_path_survives(self, pool, outside, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        await _run_direct(pool / ".." / "outside" / outside.name)
        assert outside.read_bytes() == _JUNK
        assert _refusal_logged(caplog)

    async def test_direct_symlink_in_pool_is_not_followed_or_removed(
        self, pool, outside, caplog
    ):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        link = pool / "ecm-restore-abcdefgh.zip"
        link.symlink_to(outside)
        await _run_direct(link)
        assert link.is_symlink()
        assert outside.read_bytes() == _JUNK
        assert _refusal_logged(caplog)

    async def test_symlinked_directory_inside_pool_is_refused(
        self, pool, outside, caplog
    ):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        hop = pool / "ecm-saved-restore-abcdefgh"
        hop.symlink_to(outside.parent, target_is_directory=True)
        await _run_direct(hop / outside.name)
        assert outside.read_bytes() == _JUNK
        assert _refusal_logged(caplog)

    async def test_pool_upload_temp_is_removed(self, pool, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        artifact = pool / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        await _run_direct(artifact)
        assert not artifact.exists()
        assert not _refusal_logged(caplog)

    async def test_pool_saved_snapshot_is_removed(self, pool, caplog):
        caplog.set_level(logging.WARNING, logger="tasks.dbas_restore")
        snapshot_dir = pool / "ecm-saved-restore-abcdefgh"
        snapshot_dir.mkdir(mode=0o700)
        artifact = snapshot_dir / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        await _run_direct(artifact)
        assert not artifact.exists()
        assert not _refusal_logged(caplog)

    async def test_cleanup_disabled_still_keeps_pool_file(self, pool):
        artifact = pool / "ecm-restore-abcdefgh.zip"
        artifact.write_bytes(_JUNK)
        task = DbasRestoreTask()
        task.update_config({"artifact_path": str(artifact), "cleanup_artifact": False})
        await task.execute()
        assert artifact.read_bytes() == _JUNK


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
