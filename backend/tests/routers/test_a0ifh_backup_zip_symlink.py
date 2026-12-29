"""Bead a0ifh: a symlinked backup in the backups folder never deletes its target.

The manual saved-backup delete and local retention resolved the
``ecm-backup-*`` path and then unlinked the RESOLVED path, so a link with a
backup's name inside the backups folder deleted whatever it pointed to, for
example another backup. A link pointing outside the folder was already refused
by the containment check.

The rule the checksum-file deletes follow (beads 73rsh and bx56s) now covers
the backup itself: the resolved path must equal the literal one under the
resolved root.

- Manual delete refuses a link with a 400 that names the file. Neither the
  link nor its target is removed.
- Local retention neither deletes a link nor counts it as a kept backup: a
  link occupying one of the last-N slots would push a real backup out, and if
  it pointed at that backup the folder would be left with no backup at all
  (never-zero).
- The YAML backup task's retention follows the same counting rule. It already
  unlinked the literal path (the link, not its target), but a link still took
  a kept slot.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from dbas import retention
from tasks import yaml_backup

ZIP = "ecm-backup-2026-01-01_000000.zip"
OTHER_ZIP = "ecm-backup-2026-01-02_000000.zip"
YAML_LINK = "ecm-backup-2026-01-03_000000.yaml"

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _name(days_ago: int) -> str:
    return "ecm-backup-%s.zip" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


def _yaml_name(days_ago: int) -> str:
    return "ecm-backup-%s.yaml" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


@pytest.fixture
def backups_dir(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    return d


async def _delete(async_client, backups_dir, name):
    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        return await async_client.delete(f"/api/backup/saved/{name}")


# ---------------------------------------------------------------------------
# Manual delete: DELETE /api/backup/saved/{filename}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_of_a_link_to_another_backup_keeps_that_backup(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other zip")
    (backups_dir / (OTHER_ZIP + ".sha256")).write_text("ab" * 32)
    link = backups_dir / ZIP
    os.symlink(backups_dir / OTHER_ZIP, link)

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert ZIP in detail
    assert "symbolic link" in detail
    assert (backups_dir / OTHER_ZIP).read_bytes() == b"other zip"
    assert (backups_dir / (OTHER_ZIP + ".sha256")).exists()
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_delete_of_a_link_outside_the_folder_names_the_file(async_client, backups_dir, tmp_path):
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"keep me")
    link = backups_dir / ZIP
    os.symlink(outside, link)

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 400
    assert ZIP in response.json()["detail"]
    assert outside.read_bytes() == b"keep me"
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_delete_of_a_yaml_link_keeps_its_target(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other zip")
    link = backups_dir / YAML_LINK
    os.symlink(backups_dir / OTHER_ZIP, link)

    response = await _delete(async_client, backups_dir, YAML_LINK)

    assert response.status_code == 400
    assert YAML_LINK in response.json()["detail"]
    assert (backups_dir / OTHER_ZIP).read_bytes() == b"other zip"
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_delete_of_a_real_backup_still_works(async_client, backups_dir):
    (backups_dir / ZIP).write_bytes(b"zip")

    response = await _delete(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert not (backups_dir / ZIP).exists()


@pytest.mark.asyncio
async def test_delete_through_a_linked_backups_folder_still_works(async_client, tmp_path):
    """The folder itself may be a link (a bind-mount layout): only the entry is checked."""
    real = tmp_path / "real-backups"
    real.mkdir()
    (real / ZIP).write_bytes(b"zip")
    linked = tmp_path / "backups"
    os.symlink(real, linked)

    response = await _delete(async_client, linked, ZIP)

    assert response.status_code == 200
    assert not (real / ZIP).exists()


# ---------------------------------------------------------------------------
# Local retention: dbas.retention.prune_local_backups
# ---------------------------------------------------------------------------


def _prune(backups, last_n):
    return retention.prune_local_backups(
        verified_success=True, last_n=last_n, max_age_days=3650, now=_NOW,
        backups_dir=backups,
    )


def test_retention_does_not_follow_a_pruned_link_to_a_kept_backup(backups_dir):
    kept = _name(0)
    (backups_dir / kept).write_bytes(b"kept zip")
    link = backups_dir / _name(5)
    os.symlink(backups_dir / kept, link)

    result = _prune(backups_dir, last_n=1)

    assert result == {"deleted": 0, "failed": 0, "skipped_reason": None}
    assert (backups_dir / kept).read_bytes() == b"kept zip"
    assert link.is_symlink()


def test_retention_does_not_count_a_link_as_a_kept_backup(backups_dir):
    """A link newer than the only real backup, pointing at it, must not take its slot.

    Counting the link would keep the link and prune the backup it points to,
    leaving no backup at all (never-zero).
    """
    real = _name(5)
    (backups_dir / real).write_bytes(b"only backup")
    link = backups_dir / _name(0)
    os.symlink(backups_dir / real, link)

    result = _prune(backups_dir, last_n=1)

    assert result == {"deleted": 0, "failed": 0, "skipped_reason": None}
    assert (backups_dir / real).read_bytes() == b"only backup"
    assert link.is_symlink()


def test_retention_does_not_count_a_link_outside_the_folder(backups_dir, tmp_path):
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"keep me")
    real = _name(5)
    (backups_dir / real).write_bytes(b"only backup")
    link = backups_dir / _name(0)
    os.symlink(outside, link)

    result = _prune(backups_dir, last_n=1)

    assert result == {"deleted": 0, "failed": 0, "skipped_reason": None}
    assert (backups_dir / real).read_bytes() == b"only backup"
    assert outside.read_bytes() == b"keep me"
    assert link.is_symlink()


def test_retention_still_prunes_real_backups_beside_a_link(backups_dir, tmp_path):
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"keep me")
    newest, oldest = _name(0), _name(10)
    (backups_dir / newest).write_bytes(b"new")
    (backups_dir / oldest).write_bytes(b"old")
    link = backups_dir / _name(5)
    os.symlink(outside, link)

    result = _prune(backups_dir, last_n=1)

    assert result == {"deleted": 1, "failed": 0, "skipped_reason": None}
    assert (backups_dir / newest).exists()
    assert not (backups_dir / oldest).exists()
    assert link.is_symlink()
    assert outside.read_bytes() == b"keep me"


def test_retention_leaves_a_link_that_replaced_a_listed_backup(backups_dir, monkeypatch):
    """The check at the delete itself: a name listed as a file that is a link by then."""
    kept = _name(0)
    (backups_dir / kept).write_bytes(b"kept zip")
    link_name = _name(5)
    link = backups_dir / link_name
    os.symlink(backups_dir / kept, link)
    monkeypatch.setattr(
        retention, "select_prunable",
        lambda *_args, **_kwargs: ([kept], [(link_name, retention.REASON_LAST_N)]),
    )

    result = _prune(backups_dir, last_n=1)

    assert result == {"deleted": 0, "failed": 0, "skipped_reason": None}
    assert (backups_dir / kept).read_bytes() == b"kept zip"
    assert link.is_symlink()


def test_retention_through_a_linked_backups_folder_still_prunes(tmp_path):
    real_dir = tmp_path / "real-backups"
    real_dir.mkdir()
    newest, oldest = _name(0), _name(10)
    (real_dir / newest).write_bytes(b"new")
    (real_dir / oldest).write_bytes(b"old")
    linked = tmp_path / "backups"
    os.symlink(real_dir, linked)

    result = _prune(linked, last_n=1)

    assert result == {"deleted": 1, "failed": 0, "skipped_reason": None}
    assert (real_dir / newest).exists()
    assert not (real_dir / oldest).exists()


# ---------------------------------------------------------------------------
# YAML backup task retention: YamlBackupTask._cleanup_old_backups
# ---------------------------------------------------------------------------


def test_yaml_retention_does_not_count_a_link_as_a_kept_backup(backups_dir, monkeypatch):
    real = _yaml_name(5)
    (backups_dir / real).write_text("only: backup\n")
    link = backups_dir / _yaml_name(0)
    os.symlink(backups_dir / real, link)
    monkeypatch.setattr(yaml_backup, "BACKUPS_DIR", backups_dir)
    task = yaml_backup.YamlBackupTask()
    task.retention_count = 1

    deleted = task._cleanup_old_backups()

    assert deleted == 0
    assert (backups_dir / real).read_text() == "only: backup\n"
    assert link.is_symlink()


def test_yaml_retention_still_prunes_beside_a_link(backups_dir, monkeypatch, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text("keep: me\n")
    newest, oldest = _yaml_name(0), _yaml_name(10)
    (backups_dir / newest).write_text("new\n")
    (backups_dir / oldest).write_text("old\n")
    link = backups_dir / _yaml_name(5)
    os.symlink(outside, link)
    monkeypatch.setattr(yaml_backup, "BACKUPS_DIR", backups_dir)
    task = yaml_backup.YamlBackupTask()
    task.retention_count = 1

    deleted = task._cleanup_old_backups()

    assert deleted == 1
    assert (backups_dir / newest).exists()
    assert not (backups_dir / oldest).exists()
    assert link.is_symlink()
    assert outside.read_text() == "keep: me\n"
