"""Bead 73rsh: deleting a saved backup also deletes its ``.sha256`` checksum file.

Every backup ZIP is written with ``<zip>.sha256`` beside it. Retention removes
both (bead 0o3kq), but ``DELETE /api/backup/saved/{filename}`` removed only the
ZIP, so each manual delete left a checksum file behind in ``/config/backups``.

The checksum file goes only after its backup has, from the same folder, under
the same containment check. A missing one is not an error, and a symlink in its
place is never followed: what it points to survives. There is no cloud
counterpart to test: the only cloud delete is retention's.
"""
import logging
import os

import pytest
from unittest.mock import patch

ZIP = "ecm-backup-2026-01-01_000000.zip"
OTHER_ZIP = "ecm-backup-2026-01-02_000000.zip"
YAML = "ecm-backup-2026-01-03_000000.yaml"


@pytest.fixture
def backups_dir(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    return d


async def _delete(async_client, backups_dir, name):
    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        return await async_client.delete(f"/api/backup/saved/{name}")


@pytest.mark.asyncio
async def test_delete_removes_the_zip_and_its_checksum_file(async_client, backups_dir):
    (backups_dir / ZIP).write_bytes(b"zip")
    (backups_dir / (ZIP + ".sha256")).write_text("ab" * 32)

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "deleted": ZIP}
    assert sorted(os.listdir(backups_dir)) == []


@pytest.mark.asyncio
async def test_a_missing_checksum_file_is_not_an_error(async_client, backups_dir):
    (backups_dir / ZIP).write_bytes(b"zip")

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert not (backups_dir / ZIP).exists()


@pytest.mark.asyncio
async def test_other_backups_keep_their_checksum_files(async_client, backups_dir):
    for name in (ZIP, OTHER_ZIP):
        (backups_dir / name).write_bytes(b"zip")
        (backups_dir / (name + ".sha256")).write_text("cd" * 32)
    (backups_dir / YAML).write_text("a: 1\n")

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert sorted(os.listdir(backups_dir)) == sorted([OTHER_ZIP, OTHER_ZIP + ".sha256", YAML])


@pytest.mark.asyncio
async def test_deleting_a_yaml_export_touches_no_zip_checksum(async_client, backups_dir):
    (backups_dir / YAML).write_text("a: 1\n")
    (backups_dir / ZIP).write_bytes(b"zip")
    (backups_dir / (ZIP + ".sha256")).write_text("ef" * 32)

    response = await _delete(async_client, backups_dir, YAML)

    assert response.status_code == 200
    assert sorted(os.listdir(backups_dir)) == sorted([ZIP, ZIP + ".sha256"])


@pytest.mark.asyncio
async def test_a_backup_not_found_leaves_its_checksum_file(async_client, backups_dir):
    """Like retention, a checksum file whose ZIP is already gone is left alone."""
    (backups_dir / (ZIP + ".sha256")).write_text("ab" * 32)

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 404
    assert (backups_dir / (ZIP + ".sha256")).exists()


@pytest.mark.asyncio
async def test_a_symlinked_checksum_file_inside_the_folder_is_not_followed(async_client, backups_dir):
    """A link named like the checksum file must not delete the backup it points to."""
    (backups_dir / ZIP).write_bytes(b"zip")
    (backups_dir / OTHER_ZIP).write_bytes(b"other zip")
    os.symlink(backups_dir / OTHER_ZIP, backups_dir / (ZIP + ".sha256"))

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert not (backups_dir / ZIP).exists()
    assert (backups_dir / OTHER_ZIP).read_bytes() == b"other zip"


@pytest.mark.asyncio
async def test_a_symlinked_checksum_file_outside_the_folder_is_not_followed(
    async_client, backups_dir, tmp_path,
):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    (backups_dir / ZIP).write_bytes(b"zip")
    os.symlink(outside, backups_dir / (ZIP + ".sha256"))

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert not (backups_dir / ZIP).exists()
    assert outside.read_text() == "keep me"


@pytest.mark.asyncio
async def test_a_checksum_file_that_cannot_be_deleted_is_logged_not_fatal(
    async_client, backups_dir, caplog,
):
    """The backup is gone either way, so the request still succeeds."""
    (backups_dir / ZIP).write_bytes(b"zip")
    (backups_dir / (ZIP + ".sha256")).mkdir()  # unlink() raises IsADirectoryError

    with caplog.at_level(logging.WARNING, logger="routers.backup"):
        response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert not (backups_dir / ZIP).exists()
    assert any(ZIP + ".sha256" in r.getMessage() for r in caplog.records)


pytestmark = pytest.mark.usefixtures("no_real_dns")
