"""Bead yii02: downloading a saved backup refuses a hard-linked file.

``GET /api/backup/saved/{filename}`` refused a symlink (bead z3dju) but served
a file whose inode has another name (``st_nlink > 1``), while the saved
restore refuses one. A second name means bytes from somewhere else reached a
backup's name: a file outside the folder hard-linked in, or another backup.

A backup is published by ``_publish_partial_backup``: ``os.link`` of the
finished ``.partial`` to the final name, then ``unlink`` of the ``.partial``.
So a published backup has one name, and two only between those two calls.
Download therefore re-reads the open file's link count for a short, bounded
time before refusing, so a request that lands in that window gets the
backup once the ``.partial`` name is gone.

Real files and hard links under tmp_path.
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from routers import backup

ZIP = "ecm-backup-2026-01-01_000000.zip"
OTHER_ZIP = "ecm-backup-2026-01-02_000000.zip"
YAML = "ecm-backup-2026-01-03_000000.yaml"


@pytest.fixture
def backups_dir(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    return d


@pytest.fixture
def pauses(monkeypatch):
    """Count the settle pauses and take no real time; run ``on_pause`` hooks."""
    state = {"count": 0, "hooks": []}

    async def _pause():
        state["count"] += 1
        for hook in state["hooks"]:
            hook(state["count"])

    monkeypatch.setattr(backup, "_publish_settle_pause", _pause, raising=False)
    return state


async def _download(async_client, backups_dir, name):
    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        return await async_client.get(f"/api/backup/saved/{name}")


def _assert_named_hard_link_refusal(response, name):
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert name in detail
    assert "hard link" in detail
    assert "Nothing was downloaded" in detail


@pytest.mark.asyncio
async def test_a_file_outside_the_folder_hard_linked_in_is_not_served(
    async_client, backups_dir, tmp_path, pauses,
):
    outside = tmp_path / "outside-secret.zip"
    outside.write_bytes(b"top-secret-contents")
    os.link(outside, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_hard_link_refusal(response, ZIP)
    assert b"top-secret-contents" not in response.content
    assert str(tmp_path) not in response.text
    # Both names are left alone.
    assert outside.read_bytes() == b"top-secret-contents"
    assert (backups_dir / ZIP).read_bytes() == b"top-secret-contents"


@pytest.mark.asyncio
async def test_two_backup_names_for_one_file_are_not_served(async_client, backups_dir, pauses):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    os.link(backups_dir / OTHER_ZIP, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_hard_link_refusal(response, ZIP)
    assert b"other backup bytes" not in response.content


@pytest.mark.asyncio
async def test_a_hard_linked_yaml_export_is_not_served(async_client, backups_dir, tmp_path, pauses):
    outside = tmp_path / "outside.yaml"
    outside.write_text("secret: value\n")
    os.link(outside, backups_dir / YAML)

    response = await _download(async_client, backups_dir, YAML)

    _assert_named_hard_link_refusal(response, YAML)
    assert "secret: value" not in response.text


@pytest.mark.asyncio
async def test_the_wait_for_a_publish_to_finish_is_bounded(
    async_client, backups_dir, tmp_path, pauses,
):
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"bytes")
    os.link(outside, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 400
    assert 1 <= pauses["count"] <= 20


@pytest.mark.asyncio
async def test_a_backup_caught_mid_publish_is_served_once_the_partial_name_is_gone(
    async_client, backups_dir, pauses,
):
    """Between ``os.link`` and the ``.partial``'s unlink the backup has two names."""
    partial = backups_dir / (ZIP + ".partial")
    partial.write_bytes(b"finished backup bytes")
    os.link(partial, backups_dir / ZIP)
    # The publisher's unlink lands during the second settle pause.
    pauses["hooks"].append(lambda n: partial.unlink() if n == 2 else None)

    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 200, response.text
    assert response.content == b"finished backup bytes"
    assert pauses["count"] == 2


@pytest.mark.asyncio
async def test_a_backup_published_the_normal_way_is_served_without_waiting(
    async_client, backups_dir, pauses,
):
    partial, handle = backup._allocate_partial_backup_file(backups_dir / ZIP)
    with handle:
        handle.write(b"published backup bytes")
        handle.flush()
        final = backup._publish_partial_backup(partial, backups_dir / ZIP)
    assert os.stat(final).st_nlink == 1

    response = await _download(async_client, backups_dir, final.name)

    assert response.status_code == 200
    assert response.content == b"published backup bytes"
    assert pauses["count"] == 0
