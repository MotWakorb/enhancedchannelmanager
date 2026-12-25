"""The restore upload copy is locked for its whole life (bead uzoii).

Before: a restore upload streamed into ``/config/dbas/restore_uploads`` as a
plain ``mkstemp`` file named ``ecm-restore-XXXXXXXX.zip``. A container restart
mid-upload or mid-restore left up to 2 GiB there, counted against the next
restore's free-space check, until the 6-hour age sweep removed it; the startup
sweep saw it as fresh and kept it.

Now the copy is created with ``_create_locked_temp`` under its own prefix,
``ecm-restore-up-``, which ``_RESTORE_POOL_KINDS`` lists, and an exclusive
``flock`` on it is held until the copy is removed: by the request for the
legacy routes, and for a DBAS restore by the scheduled run, which holds it
until the task has finished (or never ran). A crash releases the lock with the
process, so the next startup sweep removes the copy at once, while a copy a
live process holds is kept.

Layers: the copy and the sweep with real files and locks (one test kills a
real child process that holds a lock); the DBAS and legacy restore routes
through the ASGI client with the task engine faked.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from routers import backup as backup_mod
from routers.backup import _RESTORE_POOL_KINDS, _RestoreUploadCopy, _sweep_and_log


def _locked_elsewhere(path: Path) -> bool:
    """Whether another open file description holds an exclusive lock on ``path``."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _sweep(directory: Path) -> dict:
    total = {"removed_files": 0, "removed_bytes": 0, "skipped_in_use": 0}
    _sweep_and_log(directory, _RESTORE_POOL_KINDS, total)
    return total


def _upload_copy(directory: Path, body: bytes = b"PK\x03\x04 upload"):
    copy = _RestoreUploadCopy(directory, source="upload")
    copy.write(body)
    assert copy.finish() == copy.lease.path
    return copy.lease


class TestTheCopyIsLockedForLife:
    def test_copy_has_its_own_prefix_and_is_locked_until_cleanup(self, tmp_path):
        lease = _upload_copy(tmp_path)
        try:
            assert lease.path.parent == tmp_path
            assert lease.path.name.startswith("ecm-restore-up-")
            assert lease.path.read_bytes() == b"PK\x03\x04 upload"
            assert _locked_elsewhere(lease.path)
            # The startup sweep keeps a copy a live process holds.
            assert _sweep(tmp_path)["skipped_in_use"] == 1
            assert lease.path.exists()
        finally:
            lease.cleanup()
        assert not lease.path.exists()

    def test_cleanup_is_idempotent_and_releases_the_lock(self, tmp_path):
        lease = _upload_copy(tmp_path)
        lease.cleanup()
        lease.cleanup()
        assert list(tmp_path.iterdir()) == []

    def test_cleanup_never_removes_a_replacement_file(self, tmp_path):
        lease = _upload_copy(tmp_path)
        lease.path.unlink()
        lease.path.write_bytes(b"someone else's file")
        lease.cleanup()
        assert lease.path.read_bytes() == b"someone else's file"

    def test_a_refused_upload_leaves_no_copy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(backup_mod, "_RESTORE_MAX_UPLOAD_BYTES", 8)
        copy = _RestoreUploadCopy(tmp_path, source="upload")
        with pytest.raises(HTTPException) as info:
            copy.write(b"x" * 16)
        assert info.value.status_code == 413
        discarded = copy.discard(info.value)
        assert discarded is None
        assert list(tmp_path.iterdir()) == []

    def test_an_empty_upload_leaves_no_copy(self, tmp_path):
        copy = _RestoreUploadCopy(tmp_path, source="upload")
        with pytest.raises(HTTPException) as info:
            copy.finish()
        assert info.value.status_code == 400
        assert list(tmp_path.iterdir()) == []

    def test_saved_backup_snapshot_copy_keeps_its_name(self, tmp_path):
        """The saved-restore snapshot sits in a leased directory; unchanged."""
        copy = _RestoreUploadCopy(tmp_path, source="saved")
        copy.write(b"PK\x03\x04 saved")
        path = copy.finish()
        try:
            assert isinstance(path, Path)
            assert path.name.startswith("ecm-restore-")
            assert not path.name.startswith("ecm-restore-up-")
        finally:
            path.unlink()


def test_a_copy_left_by_a_killed_process_is_swept_at_once(tmp_path):
    """A real child holds the lock, is SIGKILLed, and the fresh copy goes."""
    copy = tmp_path / "ecm-restore-up-k1lled00.zip"
    child = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import fcntl, os, sys, time
            fd = os.open({str(copy)!r}, os.O_CREAT | os.O_WRONLY, 0o600)
            os.write(fd, b"PK" * 1024)
            fcntl.flock(fd, fcntl.LOCK_EX)
            sys.stdout.write("locked\\n"); sys.stdout.flush()
            time.sleep(60)
        """)],
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.readline() == b"locked\n"
        # Alive: kept.
        assert _sweep(tmp_path)["skipped_in_use"] == 1
        assert copy.exists()
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdout.close()
    # Dead: removed at once, though it is seconds old.
    summary = _sweep(tmp_path)
    assert (summary["removed_files"], summary["removed_bytes"]) == (1, 2048)
    assert not copy.exists()


def test_startup_sweep_covers_the_restore_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    monkeypatch.setattr(backup_mod, "BACKUPS_DIR", tmp_path / "backups")
    orphan = tmp_path / "ecm-restore-up-0rphan00.zip"
    orphan.write_bytes(b"PK")
    backup_mod.sweep_stale_backup_temps()
    assert not orphan.exists()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _capture_tasks(monkeypatch):
    scheduled = []
    real_create_task = asyncio.create_task

    def capture(coro, *args, **kwargs):
        task = real_create_task(coro, *args, **kwargs)
        scheduled.append(task)
        return task

    monkeypatch.setattr(backup_mod.asyncio, "create_task", capture)
    return scheduled


@pytest.mark.asyncio
async def test_dbas_restore_holds_the_lock_until_the_task_finishes(
    async_client, tmp_path, monkeypatch,
):
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    scheduled = _capture_tasks(monkeypatch)
    seen = {}

    async def run_task(task_id, parameters, run_id):
        path = Path(parameters["artifact_path"])
        seen["name"] = path.name
        seen["locked"] = _locked_elsewhere(path)
        seen["swept"] = _sweep(tmp_path)
        return MagicMock(success=True)

    engine = MagicMock(run_task=run_task)
    with patch("task_engine.get_engine", return_value=engine):
        resp = await async_client.post(
            "/api/backup/restore-dbas",
            files={"file": ("artifact.zip", b"PK\x03\x04 artifact", "application/zip")},
        )
        assert resp.status_code == 200
        assert len(scheduled) == 1
        await asyncio.gather(*scheduled)

    assert seen["name"].startswith("ecm-restore-up-")
    assert seen["locked"] is True
    assert seen["swept"]["skipped_in_use"] == 1
    # The task never removed it (faked), so the run's owner did.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_dbas_restore_that_never_runs_removes_the_copy_at_once(
    async_client, tmp_path, monkeypatch,
):
    """run_task returns None (not registered) or ALREADY_RUNNING without executing."""
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    scheduled = _capture_tasks(monkeypatch)

    async def run_task(task_id, parameters, run_id):
        return None

    with patch("task_engine.get_engine", return_value=MagicMock(run_task=run_task)):
        resp = await async_client.post(
            "/api/backup/restore-dbas",
            files={"file": ("artifact.zip", b"PK\x03\x04 artifact", "application/zip")},
        )
        assert resp.status_code == 200
        await asyncio.gather(*scheduled)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_dbas_restore_scheduling_failure_removes_the_copy(
    async_client, tmp_path, monkeypatch,
):
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    with patch("task_engine.get_engine", side_effect=RuntimeError("no engine")):
        resp = await async_client.post(
            "/api/backup/restore-dbas",
            files={"file": ("artifact.zip", b"PK\x03\x04 artifact", "application/zip")},
        )
    assert resp.status_code == 500
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_legacy_restore_holds_the_lock_while_it_reads_the_copy(
    async_client, tmp_path, monkeypatch,
):
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    seen = {}
    real_zipfile = backup_mod.zipfile.ZipFile

    def spy(path, *args, **kwargs):
        seen["name"] = Path(path).name
        seen["locked"] = _locked_elsewhere(Path(path))
        return real_zipfile(path, *args, **kwargs)

    monkeypatch.setattr(backup_mod.zipfile, "ZipFile", spy)
    resp = await async_client.post(
        "/api/backup/restore",
        files={"file": ("backup.zip", b"PK\x03\x04 not really a zip", "application/zip")},
    )
    assert resp.status_code == 400
    assert seen["name"].startswith("ecm-restore-up-")
    assert seen["locked"] is True
    assert list(tmp_path.iterdir()) == []
