"""A killed backup's temp files are swept at startup (bead enhancedchannelmanager-4khr9).

WHAT WAS WRONG
--------------

A backup copies ``journal.db`` to ``ecm-backup-journal-XXXXXXXX.db`` in the
system temp directory and scrubs the copy there. Every failure the process
survives removes the copy (beads gi4zn, nh5gb), but a backup killed outright
(SIGKILL, the OOM killer, a lost container) runs no cleanup. The copy, mode
0600 and holding the database before or partway through its scrub, stayed in
the temp directory with its ``-wal``/``-shm``/``-journal`` files. Nothing
removed it, and the space it held could make the next backup's free-space
check refuse.

WHAT THIS PINS
--------------

* :func:`routers.backup.sweep_stale_backup_temps` removes ECM's own stale copies
  and their SQLite side files from the temp directory AND SQLite's temp
  directory, and the other temp files a killed backup or restore leaves
  (the legacy download ZIP, the legacy restore workspace).
* It matches only ECM's own files: the exact name pattern, owned by this
  user, a regular file (or, for the workspace, a directory), never a symlink.
* It never removes a file a running backup still uses. A backup holds an
  exclusive ``flock`` on its copy for as long as the copy exists, and the
  sweep skips any file it cannot lock. Startup ordering alone is not enough:
  the HTTPS subprocess is a second ``main:app`` process sharing ``/tmp``, and
  it runs this startup while the main process may be mid-backup.
* It logs counts and sizes, never contents, and never raises.
* ``main.startup_event`` runs it.
"""
from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

import database
from routers import backup as backup_mod


SECRET_MARKER = "4khr9-pre-scrub-secret-value"


@pytest.fixture
def temp_dirs(tmp_path, monkeypatch):
    """Separate system and SQLite temp directories, both empty."""
    sys_tmp = tmp_path / "tmp"
    sqlite_tmp = tmp_path / "var-tmp"
    sys_tmp.mkdir()
    sqlite_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(sys_tmp))
    monkeypatch.setattr(database, "sqlite_temp_dir", lambda: sqlite_tmp)
    return sys_tmp, sqlite_tmp


def _orphan_copy(directory: Path, name: str = "ecm-backup-journal-ab12cd_9.db",
                 sidecars: tuple[str, ...] = ("-wal", "-shm", "-journal")) -> Path:
    """A copy a killed backup left: a real SQLite file holding a marker, plus side files."""
    path = directory / name
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES (?)", (SECRET_MARKER,))
        conn.commit()
    finally:
        conn.close()
    os.chmod(path, 0o600)
    for suffix in sidecars:
        Path(str(path) + suffix).write_bytes(b"x" * 4096)
    return path


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


class TestSweepRemovesStaleCopies:
    def test_removes_a_stale_copy_and_its_side_files_in_the_temp_dir(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        _orphan_copy(sys_tmp)
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == []

    def test_removes_a_stale_copy_in_sqlites_temp_dir(self, temp_dirs):
        _, sqlite_tmp = temp_dirs
        _orphan_copy(sqlite_tmp, name="ecm-backup-journal-zz99yy88.db")
        backup_mod.sweep_stale_backup_temps()
        assert _names(sqlite_tmp) == []

    def test_removes_side_files_whose_copy_is_already_gone(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        for suffix in ("-wal", "-shm", "-journal"):
            (sys_tmp / ("ecm-backup-journal-qwertyui.db" + suffix)).write_bytes(b"x")
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == []

    def test_removes_a_stale_legacy_download_zip(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        (sys_tmp / "ecm-backup-download-abcd1234.zip").write_bytes(b"PK partial")
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == []

    def test_removes_a_stale_legacy_restore_workspace(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        workspace = sys_tmp / "ecm-legacy-restore-k3j4h5g6"
        workspace.mkdir(mode=0o700)
        (workspace / "member-0").write_bytes(b"staged journal.db bytes")
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == []

    def test_one_directory_named_twice_is_swept_once(self, tmp_path, monkeypatch):
        shared = tmp_path / "shared"
        shared.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(shared))
        monkeypatch.setattr(database, "sqlite_temp_dir", lambda: shared)
        _orphan_copy(shared)
        summary = backup_mod.sweep_stale_backup_temps()
        assert _names(shared) == []
        assert summary["removed_files"] == 4


class TestSweepMatchesOnlyEcmsOwnFiles:
    @pytest.mark.parametrize(
        "name",
        [
            "ecm-backup-journal-ab12cd34.db.bak",       # extra suffix
            "ecm-backup-journal-ab12cd3.db",            # seven random characters
            "ecm-backup-journal-AB12CD34.db",           # upper case is not mkstemp's
            "ecm-backup-journal-ab12cd34.sqlite",       # wrong suffix
            "xecm-backup-journal-ab12cd34.db",          # prefix not anchored
            "ecm-backup-journal-ab12cd34.db-walx",      # unknown side file
            "ecm-backup-2026-01-01_000000.zip",         # an operator's saved backup name
            "ecm-restore-abcd1234.zip",                 # the restore pool's, not here
            "journal.db",
        ],
    )
    def test_leaves_names_outside_the_exact_pattern(self, temp_dirs, name):
        sys_tmp, _ = temp_dirs
        (sys_tmp / name).write_bytes(b"keep me")
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == [name]

    def test_leaves_a_symlink_and_its_target(self, temp_dirs, tmp_path):
        sys_tmp, _ = temp_dirs
        target = tmp_path / "operator-file.db"
        target.write_bytes(b"operator data")
        link = sys_tmp / "ecm-backup-journal-ab12cd34.db"
        link.symlink_to(target)
        backup_mod.sweep_stale_backup_temps()
        assert link.is_symlink()
        assert target.read_bytes() == b"operator data"

    def test_leaves_a_symlinked_workspace_and_its_target(self, temp_dirs, tmp_path):
        sys_tmp, _ = temp_dirs
        target = tmp_path / "operator-dir"
        target.mkdir()
        (target / "keep").write_bytes(b"operator data")
        link = sys_tmp / "ecm-legacy-restore-k3j4h5g6"
        link.symlink_to(target, target_is_directory=True)
        backup_mod.sweep_stale_backup_temps()
        assert link.is_symlink()
        assert (target / "keep").exists()

    def test_leaves_a_directory_named_like_a_copy(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        (sys_tmp / "ecm-backup-journal-ab12cd34.db").mkdir()
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == ["ecm-backup-journal-ab12cd34.db"]

    def test_leaves_a_fifo_named_like_a_copy(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        fifo = sys_tmp / "ecm-backup-journal-ab12cd34.db"
        os.mkfifo(fifo)
        backup_mod.sweep_stale_backup_temps()
        assert _names(sys_tmp) == [fifo.name]

    def test_leaves_a_file_another_user_owns(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        _orphan_copy(sys_tmp)
        real_uid = os.geteuid()
        with patch.object(backup_mod.os, "geteuid", return_value=real_uid + 1):
            backup_mod.sweep_stale_backup_temps()
        assert "ecm-backup-journal-ab12cd_9.db" in _names(sys_tmp)


class TestSweepNeverTouchesAnInUseCopy:
    def test_a_copy_a_running_backup_holds_is_kept_while_a_stale_one_goes(self, temp_dirs):
        """The core guarantee: same directory, one locked (in use), one not."""
        sys_tmp, _ = temp_dirs
        stale = _orphan_copy(sys_tmp, name="ecm-backup-journal-stale000.db")
        live = _orphan_copy(sys_tmp, name="ecm-backup-journal-live0000.db")
        holder = os.open(live, os.O_RDONLY)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX)
            summary = backup_mod.sweep_stale_backup_temps()
            remaining = _names(sys_tmp)
        finally:
            os.close(holder)
        assert not stale.exists()
        assert remaining == [
            "ecm-backup-journal-live0000.db",
            "ecm-backup-journal-live0000.db-journal",
            "ecm-backup-journal-live0000.db-shm",
            "ecm-backup-journal-live0000.db-wal",
        ]
        assert summary["skipped_in_use"] == 1

    def test_a_copy_made_by_the_backup_itself_is_locked_while_it_exists(self, temp_dirs, tmp_path):
        """The real scrub path holds the lock: a sweep during the backup keeps the copy."""
        sys_tmp, _ = temp_dirs
        src = tmp_path / "journal.db"
        conn = sqlite3.connect(str(src))
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.commit()
        conn.close()
        held_before = set(backup_mod._HELD_TEMP_LOCKS)
        copy = backup_mod._scrub_journal_db_to_temp(src, include_credentials=True)
        assert set(backup_mod._HELD_TEMP_LOCKS) - held_before == {str(copy)}
        try:
            summary = backup_mod.sweep_stale_backup_temps()
            assert copy.exists(), "the sweep removed a copy the backup still holds"
            assert summary["skipped_in_use"] == 1
        finally:
            backup_mod._unlink_sqlite_files(copy)
        # Releasing the copy releases its lock; nothing is left.
        assert _names(sys_tmp) == []
        assert set(backup_mod._HELD_TEMP_LOCKS) == held_before

    def test_a_workspace_a_running_restore_holds_is_kept(self, temp_dirs):
        sys_tmp, _ = temp_dirs
        plan = backup_mod._ValidatedLegacyBackup({"version": "x"})
        try:
            backup_mod.sweep_stale_backup_temps()
            assert plan._workspace.exists()
        finally:
            plan.close()
        assert _names(sys_tmp) == []

    def test_a_file_that_cannot_be_locked_is_kept(self, temp_dirs):
        """A filesystem without flock cannot prove the file is free, so it stays."""
        sys_tmp, _ = temp_dirs
        _orphan_copy(sys_tmp)
        with patch.object(backup_mod.fcntl, "flock", side_effect=OSError(95, "not supported")):
            backup_mod.sweep_stale_backup_temps()
        assert "ecm-backup-journal-ab12cd_9.db" in _names(sys_tmp)

    def test_a_backup_whose_new_copy_was_swept_before_it_locked_retries(self, temp_dirs, tmp_path):
        """mkstemp and flock are two steps; a sweep between them must not leave the
        backup writing to a name that no longer refers to its file."""
        sys_tmp, _ = temp_dirs
        real_flock = backup_mod.fcntl.flock
        calls = {"n": 0}

        def _flock(fd, op):
            calls["n"] += 1
            if calls["n"] == 1:
                # Another process swept the fresh name before this lock.
                for entry in sys_tmp.iterdir():
                    entry.unlink()
            return real_flock(fd, op)

        with patch.object(backup_mod.fcntl, "flock", side_effect=_flock):
            fd, path = backup_mod._create_locked_temp("ecm-backup-journal-", ".db", sys_tmp)
        try:
            assert path.exists()
            assert os.fstat(fd).st_ino == os.stat(path).st_ino
        finally:
            os.close(fd)
            path.unlink()


class TestSweepReporting:
    def test_logs_counts_and_sizes_never_contents(self, temp_dirs, caplog):
        sys_tmp, _ = temp_dirs
        copy = _orphan_copy(sys_tmp)
        size = sum(p.stat().st_size for p in sys_tmp.iterdir())
        with caplog.at_level(logging.INFO, logger="routers.backup"):
            summary = backup_mod.sweep_stale_backup_temps()
        assert summary == {"removed_files": 4, "removed_bytes": size, "skipped_in_use": 0}
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "Removed 4 stale backup temp file(s)" in text
        assert str(sys_tmp) in text
        assert SECRET_MARKER not in text
        assert copy.name not in text

    def test_nothing_to_sweep_logs_nothing(self, temp_dirs, caplog):
        with caplog.at_level(logging.INFO, logger="routers.backup"):
            summary = backup_mod.sweep_stale_backup_temps()
        assert summary == {"removed_files": 0, "removed_bytes": 0, "skipped_in_use": 0}
        assert not [r for r in caplog.records if "stale backup temp" in r.getMessage()]

    def test_an_unreadable_directory_never_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
        monkeypatch.setattr(database, "sqlite_temp_dir", lambda: tmp_path / "missing2")
        backup_mod.sweep_stale_backup_temps()

    def test_a_failed_unlink_is_logged_and_the_sweep_continues(self, temp_dirs, caplog):
        sys_tmp, _ = temp_dirs
        _orphan_copy(sys_tmp, sidecars=())
        (sys_tmp / "ecm-backup-download-abcd1234.zip").write_bytes(b"PK")
        real_unlink = os.unlink

        def _unlink(path, *args, **kwargs):
            if str(path).endswith(".db"):
                raise PermissionError(13, "denied")
            return real_unlink(path, *args, **kwargs)

        with patch.object(backup_mod.os, "unlink", side_effect=_unlink), \
                caplog.at_level(logging.WARNING, logger="routers.backup"):
            backup_mod.sweep_stale_backup_temps()
        assert "ecm-backup-download-abcd1234.zip" not in _names(sys_tmp)
        assert any("Could not remove a stale backup temp file" in r.getMessage()
                   for r in caplog.records)


def test_startup_runs_the_sweep():
    """main.startup_event calls the sweep, before the task engine can start a backup."""
    import inspect
    import main

    source = inspect.getsource(main.startup_event)
    assert "sweep_stale_backup_temps()" in source
    assert source.index("sweep_stale_backup_temps()") < source.index("start_engine()")
