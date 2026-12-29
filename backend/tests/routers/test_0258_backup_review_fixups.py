"""Security-review follow-ups to build 0.18.2-0258 (beads 4khr9, ju784, 52tym).

F3. A DBAS restore decrypts an encrypted artifact into ``ecm-restore-dec-<8>.zip``
    beside it in ``/config/dbas/restore_uploads`` (or inside a saved-restore
    snapshot directory). That copy is the plaintext backup and can carry
    credentials. A restore killed mid-run left it for up to six hours, because
    the restore-pool sweep keeps a six-hour age floor. The decrypt gate now
    holds an exclusive ``flock`` on the copy for its whole life, and the
    startup sweep removes every unlocked one with no age floor, under the same
    name, owner, regular-file and no-follow checks as the ``/tmp`` sweep.

F4. The sweep locked a file, then unlinked it by name. If the name was
    replaced after the lock, the replacement went instead. Every unlink, side
    files included, now goes through the directory's descriptor and only after
    checking that the name still refers to the inode that was checked.

F5. ``POST /save`` wrote under its final ``ecm-backup-<ts>.zip`` name for the
    whole write. Killed partway, it left a truncated backup that ``GET /saved``
    lists and keep-last-N retention counts. It now writes
    ``ecm-backup-<ts>.zip.partial`` (locked, 0600), fsyncs it and links it to
    the final name, which never clobbers an existing file; the listing and
    retention never match ``.partial``, and the startup sweep removes unlocked
    ones.

F6. ``GET /create`` computed its filename after building the ZIP, so a
    failure there left the open, unlinked file to the garbage collector. The
    name is computed first.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import database
from routers import backup as backup_mod
from tests.routers.test_ju784_legacy_backup_streams import (  # noqa: F401 - fixtures
    legacy_config,
    temp_dir,
)


@pytest.fixture
def temp_dirs(tmp_path, monkeypatch):
    sys_tmp = tmp_path / "tmp"
    sqlite_tmp = tmp_path / "var-tmp"
    pool = tmp_path / "pool"
    backups = tmp_path / "backups"
    for d in (sys_tmp, sqlite_tmp, pool, backups):
        d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(sys_tmp))
    monkeypatch.setattr(database, "sqlite_temp_dir", lambda: sqlite_tmp)
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", pool)
    monkeypatch.setattr(backup_mod, "BACKUPS_DIR", backups)
    return sys_tmp, pool, backups


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _locked(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


# ---------------------------------------------------------------------------
# F3: the decrypted plaintext copy
# ---------------------------------------------------------------------------


class TestDecryptedCopySweep:
    def test_a_fresh_unlocked_decrypted_copy_in_the_pool_is_swept(self, temp_dirs):
        _, pool, _ = temp_dirs
        (pool / "ecm-restore-dec-abcd1234.zip").write_bytes(b"PK plaintext")
        backup_mod.sweep_stale_backup_temps()
        assert _names(pool) == []

    def test_a_decrypted_copy_inside_a_saved_restore_snapshot_is_swept(self, temp_dirs):
        _, pool, _ = temp_dirs
        snap = pool / "ecm-saved-restore-k3j4h5g6"
        snap.mkdir(mode=0o700)
        (snap / "ecm-restore-dec-abcd1234.zip").write_bytes(b"PK plaintext")
        backup_mod.sweep_stale_backup_temps()
        assert _names(snap) == []

    def test_a_locked_decrypted_copy_is_kept(self, temp_dirs):
        _, pool, _ = temp_dirs
        live = pool / "ecm-restore-dec-abcd1234.zip"
        live.write_bytes(b"PK plaintext")
        holder = _locked(live)
        try:
            summary = backup_mod.sweep_stale_backup_temps()
        finally:
            os.close(holder)
        assert live.exists()
        assert summary["skipped_in_use"] == 1

    def test_the_uploaded_artifact_keeps_its_age_floor(self, temp_dirs):
        """Only -dec- loses the floor; a fresh upload copy stays."""
        _, pool, _ = temp_dirs
        (pool / "ecm-restore-abcd1234.zip").write_bytes(b"PK upload")
        backup_mod.sweep_stale_backup_temps()
        assert _names(pool) == ["ecm-restore-abcd1234.zip"]

    @pytest.mark.parametrize("make", ["symlink", "other_owner", "bad_name", "directory"])
    def test_only_ecms_own_regular_files_are_swept(self, temp_dirs, tmp_path, make):
        _, pool, _ = temp_dirs
        name = "ecm-restore-dec-abcd1234.zip"
        if make == "symlink":
            target = tmp_path / "operator.zip"
            target.write_bytes(b"keep")
            (pool / name).symlink_to(target)
        elif make == "bad_name":
            name = "ecm-restore-dec-abcd123.zip"
            (pool / name).write_bytes(b"keep")
        elif make == "directory":
            (pool / name).mkdir()
        else:
            (pool / name).write_bytes(b"keep")
        uid = os.geteuid() + (1 if make == "other_owner" else 0)
        with patch.object(backup_mod.os, "geteuid", return_value=uid):
            backup_mod.sweep_stale_backup_temps()
        assert name in _names(pool)

    def test_the_decrypt_gate_holds_the_lock_while_decrypting(self, temp_dirs, monkeypatch):
        held_before = set(backup_mod._HELD_TEMP_LOCKS)
        from dbas import artifact_crypto
        from tasks.dbas_restore import DbasRestoreTask

        _, pool, _ = temp_dirs
        artifact = pool / "ecm-restore-abcd1234.zip"
        artifact.write_bytes(b"x" * 1000)
        monkeypatch.setattr(artifact_crypto, "is_encrypted_artifact", lambda p: True)
        monkeypatch.setattr(artifact_crypto, "read_header", lambda p: {})
        seen = {}

        def _decrypt(src, passphrase, dest):
            Path(dest).write_bytes(b"PK plaintext")
            probe = os.open(dest, os.O_RDONLY)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["locked"] = False
            except BlockingIOError:
                seen["locked"] = True
            finally:
                os.close(probe)
            seen["swept"] = backup_mod.sweep_stale_backup_temps()
            seen["exists"] = Path(dest).exists()

        monkeypatch.setattr(artifact_crypto, "decrypt_file", _decrypt)
        task = DbasRestoreTask()
        task._set_progress = MagicMock()
        task.passphrase = "a-long-enough-passphrase"
        effective, decrypted, failure = asyncio.run(
            task._decrypt_gate(datetime.now(timezone.utc), artifact)
        )
        assert failure is None
        assert seen == {"locked": True, "exists": True, "swept": seen["swept"]}
        assert seen["swept"]["skipped_in_use"] == 1
        task._cleanup_decrypted(decrypted)
        assert not decrypted.exists()
        assert set(backup_mod._HELD_TEMP_LOCKS) == held_before

    def test_a_failed_decrypt_releases_the_lock(self, temp_dirs, monkeypatch):
        held_before = set(backup_mod._HELD_TEMP_LOCKS)
        from dbas import artifact_crypto
        from tasks.dbas_restore import DbasRestoreTask

        _, pool, _ = temp_dirs
        artifact = pool / "ecm-restore-abcd1234.zip"
        artifact.write_bytes(b"x" * 1000)
        monkeypatch.setattr(artifact_crypto, "is_encrypted_artifact", lambda p: True)
        monkeypatch.setattr(artifact_crypto, "read_header", lambda p: {})

        def _decrypt(src, passphrase, dest):
            Path(dest).unlink()
            raise artifact_crypto.ArtifactDecryptError()

        monkeypatch.setattr(artifact_crypto, "decrypt_file", _decrypt)
        task = DbasRestoreTask()
        task._set_progress = MagicMock()
        task.passphrase = "a-long-enough-passphrase"
        _, decrypted, failure = asyncio.run(
            task._decrypt_gate(datetime.now(timezone.utc), artifact)
        )
        assert decrypted is None and failure is not None
        assert "wrong passphrase" in failure.message
        assert _names(pool) == [artifact.name]
        assert set(backup_mod._HELD_TEMP_LOCKS) == held_before


# ---------------------------------------------------------------------------
# F4: unlink only the inode that was locked and checked
# ---------------------------------------------------------------------------


class TestSweepUnlinksOnlyTheCheckedInode:
    def test_a_copy_replaced_after_the_lock_is_kept(self, temp_dirs, tmp_path):
        sys_tmp, _, _ = temp_dirs
        name = "ecm-backup-journal-ab12cd34.db"
        (sys_tmp / name).write_bytes(b"stale copy")
        moved = tmp_path / "moved-away.db"
        real_flock = fcntl.flock

        def _flock(fd, op):
            result = real_flock(fd, op)
            if op & fcntl.LOCK_NB and not moved.exists():
                os.rename(sys_tmp / name, moved)
                (sys_tmp / name).write_bytes(b"new file under the same name")
            return result

        with patch.object(backup_mod.fcntl, "flock", side_effect=_flock):
            backup_mod.sweep_stale_backup_temps()
        assert (sys_tmp / name).read_bytes() == b"new file under the same name"

    def test_a_side_file_replaced_before_its_unlink_is_kept(self, temp_dirs, tmp_path):
        sys_tmp, _, _ = temp_dirs
        name = "ecm-backup-journal-ab12cd34.db"
        side = name + "-wal"
        (sys_tmp / name).write_bytes(b"stale copy")
        (sys_tmp / side).write_bytes(b"stale wal")
        moved = tmp_path / "moved-away.wal"
        real_stat = os.stat
        calls = {"n": 0}

        def _stat(path, *args, **kwargs):
            if path == side or str(path).endswith(side):
                calls["n"] += 1
                if calls["n"] == 2:  # the re-check just before the unlink
                    os.rename(sys_tmp / side, moved)
                    (sys_tmp / side).write_bytes(b"new wal under the same name")
            return real_stat(path, *args, **kwargs)

        with patch.object(backup_mod.os, "stat", side_effect=_stat):
            backup_mod.sweep_stale_backup_temps()
        assert calls["n"] >= 2, "the side file was not re-checked before its unlink"
        assert (sys_tmp / side).read_bytes() == b"new wal under the same name"
        assert not (sys_tmp / name).exists()

    def test_a_directory_swapped_for_a_symlink_is_not_followed(self, temp_dirs, tmp_path):
        sys_tmp, _, _ = temp_dirs
        name = "ecm-legacy-restore-k3j4h5g6"
        (sys_tmp / name).mkdir(mode=0o700)
        target = tmp_path / "operator-dir"
        target.mkdir()
        (target / "keep").write_bytes(b"operator data")
        moved = tmp_path / "moved-workspace"
        real_flock = fcntl.flock

        def _flock(fd, op):
            result = real_flock(fd, op)
            if op & fcntl.LOCK_NB and not moved.exists():
                os.rename(sys_tmp / name, moved)
                (sys_tmp / name).symlink_to(target, target_is_directory=True)
            return result

        with patch.object(backup_mod.fcntl, "flock", side_effect=_flock):
            backup_mod.sweep_stale_backup_temps()
        assert (sys_tmp / name).is_symlink()
        assert (target / "keep").exists()


    def test_a_workspace_replaced_by_another_directory_after_the_lock_is_kept(
        self, temp_dirs, tmp_path
    ):
        sys_tmp, _, _ = temp_dirs
        name = "ecm-legacy-restore-k3j4h5g6"
        (sys_tmp / name).mkdir(mode=0o700)
        moved = tmp_path / "moved-workspace"
        real_flock = fcntl.flock

        def _flock(fd, op):
            result = real_flock(fd, op)
            if op & fcntl.LOCK_NB and not moved.exists():
                os.rename(sys_tmp / name, moved)
                (sys_tmp / name).mkdir(mode=0o700)
                (sys_tmp / name / "keep").write_bytes(b"another restore's file")
            return result

        with patch.object(backup_mod.fcntl, "flock", side_effect=_flock):
            backup_mod.sweep_stale_backup_temps()
        assert (sys_tmp / name / "keep").read_bytes() == b"another restore's file"


# ---------------------------------------------------------------------------
# F5: POST /save writes a .partial and publishes it whole
# ---------------------------------------------------------------------------


class TestSaveWritesAPartial:
    @pytest.mark.asyncio
    async def test_only_a_partial_exists_while_writing(self, async_client, temp_dirs):
        _, _, backups = temp_dirs
        seen = {}

        def _write(out):
            out.write(b"PK first half")
            seen["during"] = _names(backups)
            probe = os.open(backups / seen["during"][0], os.O_RDONLY)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["locked"] = False
            except BlockingIOError:
                seen["locked"] = True
            finally:
                os.close(probe)
            out.write(b" second half")

        with patch.object(backup_mod, "_write_backup_zip", side_effect=_write):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(seen["during"]) == 1
        assert seen["during"][0].endswith(".zip.partial")
        assert seen["during"][0] == body["filename"] + ".partial"
        assert seen["locked"] is True
        assert _names(backups) == [body["filename"]]
        saved = backups / body["filename"]
        assert saved.read_bytes() == b"PK first half second half"
        assert (saved.stat().st_mode & 0o777) == 0o600
        assert body["size_bytes"] == saved.stat().st_size

    @pytest.mark.asyncio
    async def test_the_partial_is_fsynced_before_it_is_published(self, async_client, temp_dirs):
        _, _, backups = temp_dirs
        order = []
        real_fsync, real_link = os.fsync, os.link

        def _fsync(fd):
            order.append("fsync")
            return real_fsync(fd)

        def _link(src, dst, *a, **k):
            order.append("link")
            return real_link(src, dst, *a, **k)

        with patch.object(backup_mod, "_write_backup_zip", side_effect=lambda out: out.write(b"PK")), \
                patch.object(backup_mod.os, "fsync", side_effect=_fsync), \
                patch.object(backup_mod.os, "link", side_effect=_link):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 200, response.text
        assert "link" in order and "fsync" in order[: order.index("link")]

    @pytest.mark.asyncio
    async def test_a_failed_write_leaves_neither_partial_nor_final(self, async_client, temp_dirs):
        _, _, backups = temp_dirs

        def _write(out):
            out.write(b"PK partial")
            raise backup_mod.BackupScrubError("boom")

        with patch.object(backup_mod, "_write_backup_zip", side_effect=_write):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 500
        assert _names(backups) == []

    @pytest.mark.asyncio
    async def test_publishing_never_clobbers_an_existing_backup(self, async_client, temp_dirs):
        _, _, backups = temp_dirs
        name = "ecm-backup-2026-12-23_010203.zip"
        (backups / name).write_bytes(b"existing backup")
        with patch.object(backup_mod, "_get_backup_filename", return_value=name), \
                patch.object(backup_mod, "_write_backup_zip", side_effect=lambda out: out.write(b"PK new")):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 200, response.text
        new_name = response.json()["filename"]
        assert new_name != name
        assert (backups / name).read_bytes() == b"existing backup"
        assert (backups / new_name).read_bytes() == b"PK new"
        assert not [n for n in _names(backups) if n.endswith(".partial")]

    @pytest.mark.asyncio
    async def test_a_killed_saves_partial_is_not_listed_or_counted_and_is_swept(
        self, async_client, temp_dirs
    ):
        from dbas import retention

        _, _, backups = temp_dirs
        partial = backups / "ecm-backup-2026-12-23_010203.zip.partial"
        partial.write_bytes(b"PK truncated")
        response = await async_client.get("/api/backup/saved")
        assert response.status_code == 200
        assert response.json() == []
        result = retention.prune_local_backups(True, last_n=1, max_age_days=1, backups_dir=backups)
        assert partial.exists(), result
        backup_mod.sweep_stale_backup_temps()
        assert _names(backups) == []

    def test_a_partial_being_written_is_kept_by_the_sweep(self, temp_dirs):
        _, _, backups = temp_dirs
        partial = backups / "ecm-backup-2026-12-23_010203-0123abcd.zip.partial"
        partial.write_bytes(b"PK in progress")
        holder = _locked(partial)
        try:
            backup_mod.sweep_stale_backup_temps()
        finally:
            os.close(holder)
        assert partial.exists()

    @pytest.mark.parametrize("name", [
        "ecm-backup-2026-12-23_010203.zip",           # a finished backup
        "ecm-backup-2026-12-23_010203.zip.partialx",
        "other-2026-12-23_010203.zip.partial",
    ])
    def test_the_sweep_leaves_anything_but_an_exact_partial(self, temp_dirs, name):
        _, _, backups = temp_dirs
        (backups / name).write_bytes(b"keep")
        backup_mod.sweep_stale_backup_temps()
        assert _names(backups) == [name]


# ---------------------------------------------------------------------------
# F6: GET /create names the file before it builds it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_computes_the_filename_before_building(async_client, legacy_config, tmp_path):  # noqa: F811
    build = MagicMock(side_effect=AssertionError("built before the name was known"))
    with patch.object(backup_mod, "_get_backup_filename", side_effect=RuntimeError("clock")), \
            patch.object(backup_mod, "_build_legacy_backup_temp", build):
        response = await async_client.get("/api/backup/create")
    assert response.status_code == 500
    build.assert_not_called()


# ---------------------------------------------------------------------------
# Every production caller releases its locks on its own failure paths
#
# The autouse guard in tests/conftest.py fails any test that leaves a lock
# held, so a production leak cannot hide behind it; these tests also assert
# it in their own body, against the locks held when the test began, so the
# check does not depend on the guard or on what else shares the worker.
# ---------------------------------------------------------------------------


def _new_locks(before: set) -> set:
    return set(backup_mod._HELD_TEMP_LOCKS) - before


def _scrub_then(exc):
    """Let the real scrub copy be made and locked, then fail the ZIP write."""
    real = zipfile.ZipFile.write
    seen = {}

    def _write(self, filename, arcname=None, *a, **k):
        if arcname == "journal.db":
            seen["held"] = set(backup_mod._HELD_TEMP_LOCKS)
            raise exc
        return real(self, filename, arcname, *a, **k)

    return _write, seen


class TestRoutesReleaseTheirLocks:
    @pytest.mark.asyncio
    async def test_create_releases_the_scrub_lock_when_the_zip_write_fails(
        self, async_client, legacy_config, temp_dir  # noqa: F811
    ):
        before = set(backup_mod._HELD_TEMP_LOCKS)
        write, seen = _scrub_then(OSError(28, "No space left on device"))
        with patch.object(zipfile.ZipFile, "write", write):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 507, response.text
        assert seen["held"] - before, "the scrub copy was never locked"
        assert _new_locks(before) == set()

    @pytest.mark.asyncio
    async def test_create_releases_everything_after_a_full_download(
        self, async_client, legacy_config, temp_dir  # noqa: F811
    ):
        before = set(backup_mod._HELD_TEMP_LOCKS)
        response = await async_client.get("/api/backup/create")
        assert response.status_code == 200
        assert response.content[:2] == b"PK"
        assert _new_locks(before) == set()

    @pytest.mark.asyncio
    async def test_save_releases_the_scrub_lock_when_the_zip_write_fails(
        self, async_client, legacy_config, temp_dir  # noqa: F811
    ):
        before = set(backup_mod._HELD_TEMP_LOCKS)
        write, seen = _scrub_then(RuntimeError("boom"))
        with patch.object(zipfile.ZipFile, "write", write):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 500
        assert seen["held"] - before
        assert _new_locks(before) == set()

    @pytest.mark.asyncio
    async def test_save_releases_the_scrub_lock_on_the_vacuum_space_refusal(
        self, async_client, legacy_config, temp_dir  # noqa: F811
    ):
        """The 5wbii stage-2 refusal is raised from inside the scrub."""
        before = set(backup_mod._HELD_TEMP_LOCKS)
        real = backup_mod._require_free_space
        calls = {"n": 0}

        def _refuse_vacuum(needs, **kwargs):
            if any("VACUUM" in str(what) for _, _, what in needs):
                calls["n"] += 1
                raise backup_mod.BackupInsufficientSpaceError("refused")
            return real(needs, **kwargs)

        with patch.object(backup_mod, "_require_free_space", side_effect=_refuse_vacuum):
            response = await async_client.post("/api/backup/save")
        assert calls["n"] == 1, "the VACUUM preflight did not run"
        assert response.status_code == 507
        assert _new_locks(before) == set()

    def test_the_dbas_artifact_releases_the_scrub_lock_when_the_zip_write_fails(
        self, tmp_path, temp_dir  # noqa: F811
    ):
        from tests.routers.test_nh5gb_backup_free_space import _build

        before = set(backup_mod._HELD_TEMP_LOCKS)
        real = zipfile.ZipFile.open
        seen = {}

        def _open(self, name, mode="r", *a, **k):
            if mode == "w" and getattr(name, "filename", name) == "journal.db":
                seen["held"] = set(backup_mod._HELD_TEMP_LOCKS)
                raise RuntimeError("boom")
            return real(self, name, mode, *a, **k)

        with patch.object(zipfile.ZipFile, "open", _open):
            with pytest.raises(Exception):
                _build(tmp_path, tmp_path / "dest")
        assert seen["held"] - before
        assert _new_locks(before) == set()
