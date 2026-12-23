"""A restore cannot fill a volume either (bead enhancedchannelmanager-52tym).

Beads ykq87 and nh5gb made every VACUUM and every backup check free space on
each volume it writes to, and remove partial files when a write runs out
anyway. Restore was outside their scope. This audit followed every byte a
restore writes:

==========================  ======================  ==========================
Write                       Volume                  Before this bead
==========================  ======================  ==========================
upload -> restore pool      /config (pool dir)      2 GiB cap, no free check;
(``/restore``,                                      ENOSPC removed the partial
``/restore-initial``,                               but answered a bare 500
``/restore-dbas``)
legacy members -> private   system temp dir         bomb caps (1 GiB declared,
workspace                                           ratio, 10k entries), no free
(``_validate_backup_zip``)                          check; ENOSPC -> bare 500
legacy members -> stage     /config                 no free check; ENOSPC ->
beside each destination                             "could not be restored",
(``_restore_from_zip``)                             no reason given
encrypted DBAS artifact ->  /config (pool dir)      no free check; ENOSPC was
decrypted sibling                                   reported as "wrong
(``DbasRestoreTask``)                               passphrase or corrupted"
saved DBAS snapshot         /config (pool dir)      checked (``restore_dbas_saved``)
==========================  ======================  ==========================

WHAT THIS PINS
--------------

* Each of the four unchecked writes is preflighted with the nh5gb
  ``_require_free_space`` (needs summed per volume, plus the 64 MiB headroom)
  and refused with 507 and a message naming the volume, what goes there, and
  the figures, before a byte is written.
* Running out anyway removes the partial file and answers 507 with fixed text
  saying what was removed and that nothing was changed.
* The decompression-bomb caps still refuse an archive before any member is
  staged (pinned here end to end; they predate this bead).
"""
from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

import database
from routers import backup as backup_mod

MB = 1024 * 1024
HEADROOM = backup_mod._DISK_HEADROOM_BYTES


def _usage(free: int):
    return shutil._ntuple_diskusage(1 << 40, (1 << 40) - free, free)


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def _volumes(monkeypatch, free_by_root: dict[Path, int]):
    """Each root is its own volume; anything else is roomy.

    A root's free space is the figure given less what has been written under
    it since, so a check made partway through a write sees the space shrink as
    it would on a real disk.
    """

    def _root(path) -> Path | None:
        p = Path(path)
        for root in free_by_root:
            if p == root or root in p.parents:
                return root
        return None

    def _used(root: Path) -> int:
        if not root.exists():
            return 0
        return sum(p.lstat().st_size for p in root.rglob("*") if p.is_file())

    def _disk_usage(path):
        root = _root(path)
        if root is None:
            return _usage(1 << 40)
        return _usage(max(free_by_root[root] - _used(root), 0))

    monkeypatch.setattr(database, "_disk_usage", _disk_usage)
    monkeypatch.setattr(
        backup_mod, "_volume_id", lambda path: str(_root(path) or "elsewhere")
    )


_DECLARED = object()


def _upload(data: bytes, *, size=_DECLARED) -> UploadFile:
    """An upload; ``size`` defaults to the data's length, and None means not declared."""
    return UploadFile(file=io.BytesIO(data), size=len(data) if size is _DECLARED else size,
                      filename="backup.zip")


def _legacy_zip(members: dict[str, bytes], *, compression=zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        zf.writestr("ecm_backup.json", json.dumps({"version": "0.18.2-0257", "files": []}))
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.rglob("*")) if directory.exists() else []


# ---------------------------------------------------------------------------
# 1. Upload staging (all three upload routes share _stream_upload_to_temp)
# ---------------------------------------------------------------------------


class TestUploadStaging:
    def test_refused_before_writing_when_the_pool_volume_is_short(self, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        data = os.urandom(2 * MB)
        _volumes(monkeypatch, {pool: len(data) + HEADROOM - 1})
        with pytest.raises(HTTPException) as info:
            asyncio.run(backup_mod._stream_upload_to_temp(_upload(data), pool))
        assert info.value.status_code == 507
        assert str(pool) in info.value.detail
        assert "uploaded backup" in info.value.detail
        assert _leftovers(pool) == []

    def test_accepted_when_it_fits(self, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        data = os.urandom(2 * MB)
        _volumes(monkeypatch, {pool: len(data) + HEADROOM})
        path = asyncio.run(backup_mod._stream_upload_to_temp(_upload(data), pool))
        assert path.read_bytes() == data

    def test_an_upload_larger_than_it_declared_is_still_bounded_by_free_space(
        self, tmp_path, monkeypatch
    ):
        """``UploadFile.size`` is what the server counted; if it is absent or low the
        stream re-checks as it writes, so the declared size is not trusted."""
        pool = tmp_path / "pool"
        data = os.urandom(3 * MB)
        _volumes(monkeypatch, {pool: HEADROOM + 1 * MB})
        with pytest.raises(HTTPException) as info:
            asyncio.run(backup_mod._stream_upload_to_temp(_upload(data, size=None), pool))
        assert info.value.status_code == 507
        assert _leftovers(pool) == []

    def test_an_upload_that_declares_less_than_it_sends_is_bounded_too(self, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        data = os.urandom(3 * MB)
        _volumes(monkeypatch, {pool: HEADROOM + 1 * MB})
        with pytest.raises(HTTPException) as info:
            asyncio.run(backup_mod._stream_upload_to_temp(_upload(data, size=1024), pool))
        assert info.value.status_code == 507
        assert _leftovers(pool) == []

    def test_a_known_oversize_upload_is_413_before_writing(self, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        monkeypatch.setattr(backup_mod, "_RESTORE_MAX_UPLOAD_BYTES", 1024)
        upload = _upload(b"x" * 2048)
        read_spy = MagicMock(side_effect=AssertionError("the upload was read"))
        monkeypatch.setattr(upload, "read", read_spy)
        with pytest.raises(HTTPException) as info:
            asyncio.run(backup_mod._stream_upload_to_temp(upload, pool))
        assert info.value.status_code == 413
        read_spy.assert_not_called()
        assert _leftovers(pool) == []

    def test_enospc_while_streaming_is_507_and_removes_the_partial(self, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        real_fdopen = os.fdopen

        class _Full:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()
                return False

            def close(self):
                self.fh.close()

            def write(self, data):
                self.fh.write(data[:10])
                self.fh.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(backup_mod.os, "fdopen", lambda *a, **k: _Full(real_fdopen(*a, **k)))
        with pytest.raises(HTTPException) as info:
            asyncio.run(backup_mod._stream_upload_to_temp(_upload(b"x" * 4096), pool))
        monkeypatch.undo()
        assert info.value.status_code == 507
        assert "ran out of space" in info.value.detail
        assert _leftovers(pool) == []

    @pytest.mark.asyncio
    async def test_restore_route_answers_507(self, async_client, tmp_path, monkeypatch):
        pool = tmp_path / "pool"
        monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", pool)
        data = _legacy_zip({"settings.json": b"{}"})
        _volumes(monkeypatch, {pool: HEADROOM})
        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", data, "application/zip")},
        )
        assert response.status_code == 507, response.text
        assert "Insufficient free disk for the restore" in response.json()["detail"]
        assert _leftovers(pool) == []


# ---------------------------------------------------------------------------
# 2. Legacy member staging into the private workspace
# ---------------------------------------------------------------------------


class TestLegacyWorkspaceStaging:
    def test_refused_before_staging_when_the_temp_volume_is_short(self, temp_dir, monkeypatch):
        member = os.urandom(2 * MB)
        data = _legacy_zip({"uploads/logos/a.png": member})
        _volumes(monkeypatch, {temp_dir: len(member) + HEADROOM - 1})
        stage_spy = MagicMock()
        monkeypatch.setattr(backup_mod._ValidatedLegacyBackup, "stage", stage_spy)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(HTTPException) as info:
                backup_mod._validate_backup_zip(zf)
        assert info.value.status_code == 507
        assert str(temp_dir) in info.value.detail
        assert "staged copy of the backup's files" in info.value.detail
        stage_spy.assert_not_called()
        assert _leftovers(temp_dir) == []

    def test_enospc_while_staging_is_507_and_removes_the_workspace(self, temp_dir, monkeypatch):
        data = _legacy_zip({"uploads/logos/a.png": b"x" * 1000})

        def _stage(self, zf, name):
            (self._workspace / "member-0").write_bytes(b"partial")
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(backup_mod._ValidatedLegacyBackup, "stage", _stage)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(HTTPException) as info:
                backup_mod._validate_backup_zip(zf)
        assert info.value.status_code == 507
        assert "Nothing was changed" in info.value.detail
        assert _leftovers(temp_dir) == []

    def test_a_ratio_bomb_is_refused_before_any_member_is_staged(self, temp_dir, monkeypatch):
        bomb = _legacy_zip({"uploads/logos/a.png": b"\0" * (8 * MB)},
                           compression=zipfile.ZIP_DEFLATED)
        stage_spy = MagicMock()
        monkeypatch.setattr(backup_mod._ValidatedLegacyBackup, "stage", stage_spy)
        with zipfile.ZipFile(io.BytesIO(bomb)) as zf:
            with pytest.raises(HTTPException) as info:
                backup_mod._validate_backup_zip(zf)
        assert info.value.status_code == 400
        stage_spy.assert_not_called()
        assert _leftovers(temp_dir) == []

    def test_an_archive_declaring_more_than_the_total_cap_is_refused(self, temp_dir, monkeypatch):
        monkeypatch.setattr(backup_mod, "_ARTIFACT_MAX_TOTAL_UNCOMPRESSED", 3 * MB)
        data = _legacy_zip({
            "uploads/logos/a.png": os.urandom(2 * MB),
            "uploads/logos/b.png": os.urandom(2 * MB),
        })
        stage_spy = MagicMock()
        monkeypatch.setattr(backup_mod._ValidatedLegacyBackup, "stage", stage_spy)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(HTTPException) as info:
                backup_mod._validate_backup_zip(zf)
        assert info.value.status_code == 400
        stage_spy.assert_not_called()

    def test_too_many_members_is_refused(self, temp_dir, monkeypatch):
        monkeypatch.setattr(backup_mod, "_ARTIFACT_MAX_ENTRIES", 5)
        data = _legacy_zip({"uploads/logos/%d.png" % i: b"x" for i in range(6)})
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with pytest.raises(HTTPException) as info:
                backup_mod._validate_backup_zip(zf)
        assert info.value.status_code == 400
        assert _leftovers(temp_dir) == []


# ---------------------------------------------------------------------------
# 3. Staging beside each destination on /config
# ---------------------------------------------------------------------------


class _Plan:
    """The slice of ``_ValidatedLegacyBackup`` the stage preflight reads."""

    def __init__(self, sizes: dict[str, int]):
        self.staged_paths = {name: Path("/nonexistent") / name for name in sizes}
        self._sizes = sizes

    def staged_size(self, name: str) -> int:
        return self._sizes[name]


class TestConfigStaging:
    def test_needs_cover_the_journal_and_each_restored_directory(self, tmp_path, monkeypatch):
        config = tmp_path / "config"
        monkeypatch.setattr(backup_mod, "CONFIG_DIR", config)
        monkeypatch.setattr(backup_mod, "JOURNAL_DB_FILE", config / "journal.db")
        plan = _Plan({
            "journal.db": 5 * MB, "settings.json": 100,
            "uploads/logos/a.png": 2 * MB, "tls/cert.pem": 1000,
        })
        needs = backup_mod._restore_stage_needs(plan)
        assert sum(n for _, n, _ in needs) == 5 * MB + 2 * MB + 1000
        assert {p for p, _, _ in needs} <= {config, config / "uploads"}

    def test_refused_before_staging_and_nothing_changes(self, tmp_path, monkeypatch):
        config = tmp_path / "config"
        config.mkdir()
        journal = config / "journal.db"
        journal.write_bytes(b"live database bytes")
        monkeypatch.setattr(backup_mod, "CONFIG_DIR", config)
        monkeypatch.setattr(backup_mod, "JOURNAL_DB_FILE", journal)
        _volumes(monkeypatch, {config: 5 * MB + HEADROOM - 1})
        stage_spy = MagicMock()
        monkeypatch.setattr(backup_mod, "_stage_restore_file", stage_spy)
        close_spy = MagicMock()
        monkeypatch.setattr(backup_mod, "close_db", close_spy)
        for name in ("_capture_existing_alert_method_configs", "_capture_existing_auth_rows",
                     "_count_reestablish_rows"):
            monkeypatch.setattr(backup_mod, name, MagicMock(return_value={}))
        monkeypatch.setattr(backup_mod, "_capture_live_alert_method_rows",
                            MagicMock(return_value={}))
        monkeypatch.setattr(backup_mod, "_redacted_legacy_notification_types",
                            MagicMock(return_value=set()))
        plan = _Plan({"journal.db": 5 * MB})
        with pytest.raises(HTTPException) as info:
            backup_mod._apply_legacy_restore(MagicMock(), plan)
        assert info.value.status_code == 507
        assert str(config) in info.value.detail
        stage_spy.assert_not_called()
        close_spy.assert_not_called()
        assert journal.read_bytes() == b"live database bytes"
        assert sorted(p.name for p in config.iterdir()) == ["journal.db"]

    def test_enospc_while_staging_on_config_is_507(self, monkeypatch):
        monkeypatch.setattr(
            backup_mod, "_restore_from_zip",
            MagicMock(side_effect=OSError(errno.ENOSPC, "No space left on device")),
        )
        with pytest.raises(HTTPException) as info:
            backup_mod._apply_legacy_restore(MagicMock(), _Plan({}))
        assert info.value.status_code == 507
        assert "ran out of space" in info.value.detail
        assert "Nothing was changed" in info.value.detail

    def test_a_recovery_failure_is_not_reported_as_disk_full(self, monkeypatch):
        """If the rollback could not be confirmed, say that, not "nothing changed"."""
        err = backup_mod.LegacyRestoreRecoveryError("x")
        err.__cause__ = OSError(errno.ENOSPC, "full")
        monkeypatch.setattr(backup_mod, "_restore_from_zip", MagicMock(side_effect=err))
        with pytest.raises(backup_mod.LegacyRestoreFailed) as info:
            backup_mod._apply_legacy_restore(MagicMock(), _Plan({}))
        assert info.value.detail == backup_mod.LEGACY_RESTORE_RECOVERY_FAILED_DETAIL

    def test_staged_size_is_the_staged_files_size(self, temp_dir):
        data = _legacy_zip({"uploads/logos/a.png": b"y" * 1234})
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            plan = backup_mod._ValidatedLegacyBackup({"version": "x"})
            try:
                plan.stage(zf, "uploads/logos/a.png")
                assert plan.staged_size("uploads/logos/a.png") == 1234
            finally:
                plan.close()


# ---------------------------------------------------------------------------
# 4. DBAS: decrypting an encrypted artifact beside itself
# ---------------------------------------------------------------------------


class TestDbasDecryptSpace:
    def _task(self, passphrase="a-long-enough-passphrase"):
        from tasks.dbas_restore import DbasRestoreTask

        task = DbasRestoreTask()
        task._set_progress = MagicMock()
        task.passphrase = passphrase
        return task

    def test_refused_before_decrypting_when_the_pool_volume_is_short(self, tmp_path, monkeypatch):
        from dbas import artifact_crypto

        pool = tmp_path / "pool"
        pool.mkdir()
        artifact = pool / "ecm-restore-abcd1234.zip"
        artifact.write_bytes(os.urandom(3 * MB))
        monkeypatch.setattr(artifact_crypto, "is_encrypted_artifact", lambda p: True)
        monkeypatch.setattr(artifact_crypto, "read_header", lambda p: {})
        decrypt_spy = MagicMock()
        monkeypatch.setattr(artifact_crypto, "decrypt_file", decrypt_spy)
        _volumes(monkeypatch, {pool: artifact.stat().st_size + HEADROOM - 1})

        task = self._task()
        effective, decrypted, failure = asyncio.run(
            task._decrypt_gate(datetime.now(timezone.utc), artifact)
        )
        assert decrypted is None
        assert failure is not None and failure.success is False
        assert "Insufficient free disk for the restore" in failure.message
        assert "wrong passphrase" not in failure.message
        decrypt_spy.assert_not_called()
        assert sorted(p.name for p in pool.iterdir()) == [artifact.name]


# ---------------------------------------------------------------------------
# Message wording: the backup text is unchanged; the restore text names restore.
# ---------------------------------------------------------------------------


def test_backup_refusal_text_is_unchanged(tmp_path, monkeypatch):
    _volumes(monkeypatch, {tmp_path: 0})
    with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
        backup_mod._require_free_space([(tmp_path, 10, "x")])
    assert str(info.value).startswith("Insufficient free disk for the backup:")
    assert str(info.value).endswith("then run the backup again.")


def test_restore_refusal_text_names_the_restore(tmp_path, monkeypatch):
    _volumes(monkeypatch, {tmp_path: 0})
    with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
        backup_mod._require_free_space([(tmp_path, 10, "x")], operation="restore")
    assert str(info.value).startswith("Insufficient free disk for the restore:")
    assert str(info.value).endswith("then run the restore again.")


# ---------------------------------------------------------------------------
# 5. A killed restore's upload copy is swept at startup, not only at the next
#    DBAS restore
# ---------------------------------------------------------------------------


def test_startup_sweep_reclaims_a_stale_restore_upload_and_keeps_a_fresh_one(
    tmp_path, temp_dir, monkeypatch
):
    pool = tmp_path / "pool"
    pool.mkdir()
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", pool)
    stale = pool / "ecm-restore-abcd1234.zip"
    fresh = pool / "ecm-restore-efgh5678.zip"
    stale.write_bytes(b"PK stale")
    fresh.write_bytes(b"PK fresh")
    old = stale.stat().st_mtime - backup_mod._DBAS_RESTORE_TMP_MAX_AGE_SECONDS - 60
    os.utime(stale, (old, old))
    backup_mod.sweep_stale_backup_temps()
    assert sorted(p.name for p in pool.iterdir()) == [fresh.name]
