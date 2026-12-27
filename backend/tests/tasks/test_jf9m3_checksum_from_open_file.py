"""The DBAS backup checks the SHA-256 of the file it uploads (bead jf9m3).

The task used to verify the artifact against its ``.sha256`` sidecar by path,
then open both files for upload (bead dn77m). Someone with write access to
the backups folder could replace the ZIP with another regular file between
the two, and the run uploaded that file, called it verified, and let local
retention prune older backups on the strength of it.

Now the task opens the ZIP and the sidecar first and hashes the ZIP from that
open file with ``os.pread``, so the bytes checked are the bytes uploaded. The
hash must match both the sidecar read from its open file and the hash the
builder computed, so a ZIP and sidecar replaced as a matching pair are
refused too. A file that does not match is uploaded to no target, and local
retention prunes nothing.

Layer: the task's run with the builder and the adapters faked; the files are
real files under tmp_path and every swap is a real rename.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from cloud_storage.types import UploadResult
from routers.backup import BackupArtifact
from tests.tasks.test_dbas_backup_upload import (  # noqa: F401 -- fixtures
    _make_target,
    _reset_metrics,
    _wire_db,
)

ORIGINAL = b"PK\x03\x04" + bytes(i % 251 for i in range(300_000))
SWAPPED = b"PK\x03\x04" + b"a different archive" * 1000

MISMATCH_TEXT = "does not match its SHA-256 checksum"


def _write_artifact(dest_dir: Path, data: bytes = ORIGINAL) -> BackupArtifact:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / "ecm-backup-2026-12-27_120000.zip"
    zip_path.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    sidecar_path = Path(str(zip_path) + ".sha256")
    sidecar_path.write_text("%s  %s\n" % (sha, zip_path.name))
    return BackupArtifact(
        zip_path=zip_path, sidecar_path=sidecar_path,
        schema_version=1, sha256=sha, file_count=7,
    )


def _replace(path: Path, data: bytes) -> None:
    """Replace ``path`` with a new regular file by rename, as an attacker would."""
    staged = path.with_name(path.name + ".staged")
    staged.write_bytes(data)
    os.replace(staged, path)


def _recording_adapter(seen: list) -> AsyncMock:
    def _upload(source, remote):
        data = os.pread(source.fileno(), 1 << 22, 0)
        seen.append((remote, data))
        return UploadResult(success=True, remote_url="x", file_size=len(data), duration_ms=1)

    adapter = AsyncMock()
    adapter.upload = AsyncMock(side_effect=_upload)
    adapter.list_files = AsyncMock(return_value=[])
    adapter.delete = AsyncMock(return_value=True)
    return adapter


async def _run(dbas_backup, DbasBackupTask, backups_dir, config, adapters, before_open=None):
    """Run the task with the builder and adapters faked.

    ``before_open(artifact)`` runs just before the task opens the artifact for
    upload: after the point where the old code checked the hash by path.
    """
    async def _fake_build(dest_dir=None, **_kwargs):
        return _write_artifact(dest_dir)

    real_open = dbas_backup._open_artifact_files

    def _open(artifact):
        if before_open is not None:
            before_open(artifact)
        return real_open(artifact)

    with patch.object(dbas_backup, "BACKUPS_DIR", backups_dir), \
         patch.object(dbas_backup, "build_backup_artifact", side_effect=_fake_build), \
         patch.object(dbas_backup, "create_notification_internal", AsyncMock(return_value={"id": 1})), \
         patch.object(dbas_backup, "_open_artifact_files", side_effect=_open), \
         patch("cloud_storage.crypto.decrypt_credentials", return_value={"bucket_name": "b"}), \
         patch("cloud_storage.get_adapter", side_effect=lambda *_a: adapters.pop(0)):
        task = DbasBackupTask()
        task.update_config(config)
        result = await task.execute()
    return result


def _one_target(test_session):
    target = _make_target(test_session, name="only")
    return {"cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}]}


@pytest.mark.asyncio
async def test_an_unswapped_artifact_uploads_its_own_bytes(
    _wire_db, _reset_metrics, test_session, tmp_path,  # noqa: F811
):
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    seen: list = []
    result = await _run(
        dbas_backup, DbasBackupTask, tmp_path / "backups",
        _one_target(test_session), [_recording_adapter(seen)],
    )

    assert result.details["upload"]["run_result"] == "success", result.details
    zips = [data for remote, data in seen if remote.endswith(".zip")]
    assert zips == [ORIGINAL]


@pytest.mark.asyncio
async def test_a_zip_replaced_after_the_old_check_is_uploaded_to_no_target(
    _wire_db, _reset_metrics, test_session, tmp_path,  # noqa: F811
):
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    seen: list = []
    adapter = _recording_adapter(seen)
    result = await _run(
        dbas_backup, DbasBackupTask, tmp_path / "backups",
        _one_target(test_session), [adapter],
        before_open=lambda artifact: _replace(Path(artifact.zip_path), SWAPPED),
    )

    assert seen == [], "the replaced file was uploaded"
    assert adapter.upload.await_count == 0
    assert result.details["upload"]["run_result"] == "failed"
    (outcome,) = result.details["upload"]["results"]
    assert outcome["success"] is False
    assert MISMATCH_TEXT in outcome["reason"]
    assert str(tmp_path) not in outcome["reason"]


@pytest.mark.asyncio
async def test_a_zip_and_sidecar_replaced_as_a_matching_pair_are_refused(
    _wire_db, _reset_metrics, test_session, tmp_path,  # noqa: F811
):
    """The sidecar alone is not enough: the builder's own hash binds the file."""
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    def _swap_pair(artifact):
        zip_path = Path(artifact.zip_path)
        _replace(zip_path, SWAPPED)
        _replace(
            Path(artifact.sidecar_path),
            ("%s  %s\n" % (hashlib.sha256(SWAPPED).hexdigest(), zip_path.name)).encode(),
        )

    seen: list = []
    result = await _run(
        dbas_backup, DbasBackupTask, tmp_path / "backups",
        _one_target(test_session), [_recording_adapter(seen)],
        before_open=_swap_pair,
    )

    assert seen == []
    assert result.details["upload"]["run_result"] == "failed"
    (outcome,) = result.details["upload"]["results"]
    assert MISMATCH_TEXT in outcome["reason"]


@pytest.mark.asyncio
async def test_a_replaced_zip_prunes_no_local_backup(
    _wire_db, _reset_metrics, tmp_path,  # noqa: F811
):
    """Retention keys off the check of the open file, not the path."""
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    backups = tmp_path / "backups"
    backups.mkdir()
    for ts in ("2020-01-01_000000", "2020-01-02_000000"):
        (backups / ("ecm-backup-%s.zip" % ts)).write_bytes(b"old")

    await _run(
        dbas_backup, DbasBackupTask, backups,
        {"retention_enabled": True, "retention_last_n": 1, "retention_max_age_days": 30},
        [],
        before_open=lambda artifact: _replace(Path(artifact.zip_path), SWAPPED),
    )

    assert len(list(backups.glob("ecm-backup-*.zip"))) == 3


def test_the_check_reads_the_open_file_without_moving_its_position(tmp_path):
    from cloud_storage.types import open_upload_file
    from tasks.dbas_backup import _artifact_matches_checksum

    artifact = _write_artifact(tmp_path)
    with open_upload_file(artifact.zip_path) as zip_file, \
            open_upload_file(artifact.sidecar_path) as sidecar_file:
        zip_file.seek(7)
        sidecar_file.seek(3)
        matched = _artifact_matches_checksum(artifact, (zip_file, sidecar_file))
        assert matched is True
        assert zip_file.tell() == 7
        assert sidecar_file.tell() == 3
        # Replacing the names now changes nothing: the open files are checked.
        _replace(Path(artifact.zip_path), SWAPPED)
        matched_after_rename = _artifact_matches_checksum(artifact, (zip_file, sidecar_file))
        assert matched_after_rename is True


def test_the_check_refuses_an_unreadable_or_empty_sidecar(tmp_path):
    from cloud_storage.types import open_upload_file
    from tasks.dbas_backup import _artifact_matches_checksum

    artifact = _write_artifact(tmp_path)
    Path(artifact.sidecar_path).write_bytes(b"")
    with open_upload_file(artifact.zip_path) as zip_file, \
            open_upload_file(artifact.sidecar_path) as sidecar_file:
        matched = _artifact_matches_checksum(artifact, (zip_file, sidecar_file))
    assert matched is False
