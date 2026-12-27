"""Bead z3dju: downloading a saved backup never follows a symlink in the backups folder.

``GET /api/backup/saved/{filename}`` resolved the name and read the RESOLVED
path, so a link with one backup's name inside the backups folder served
another file's contents under that name (bead a0ifh fixed the delete side; this
is the read side). A link pointing outside the folder was already refused by
containment, but with "Invalid filename".

- Download refuses a link with a 400 that names the file, the message style
  a0ifh's delete uses. Nothing of the target is served.
- The file is opened once with ``O_NOFOLLOW`` and streamed from that open
  file, so a link swapped in after the check is still refused, not followed.
- Something that is not a regular file (a FIFO, a folder) gets 404 instead of
  hanging the request or failing with a 500.
- A self-looping link gets the named message from delete too, not
  "Invalid filename".
- The listing skips links: a link is not a backup (a0ifh's retention rule),
  so it is not listed with its target's size and date, and a broken link no
  longer fails the whole listing.
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

ZIP = "ecm-backup-2026-01-01_000000.zip"
OTHER_ZIP = "ecm-backup-2026-01-02_000000.zip"
YAML = "ecm-backup-2026-01-03_000000.yaml"
OTHER_YAML = "ecm-backup-2026-01-04_000000.yaml"


@pytest.fixture
def backups_dir(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    return d


async def _download(async_client, backups_dir, name):
    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        return await async_client.get(f"/api/backup/saved/{name}")


def _resolve_nothing(path, *args, **kwargs):
    """Stand-in for ``os.path.realpath`` that sees no link: the check passes."""
    return os.path.abspath(path)


def _assert_named_link_refusal(response, name):
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert name in detail
    assert "symbolic link" in detail


# ---------------------------------------------------------------------------
# Download: GET /api/backup/saved/{filename}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_of_a_zip_link_to_another_backup_serves_nothing(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    link = backups_dir / ZIP
    os.symlink(backups_dir / OTHER_ZIP, link)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)
    assert b"other backup bytes" not in response.content
    assert link.is_symlink()
    assert (backups_dir / OTHER_ZIP).read_bytes() == b"other backup bytes"


@pytest.mark.asyncio
async def test_download_of_a_yaml_link_to_another_export_serves_nothing(async_client, backups_dir):
    (backups_dir / OTHER_YAML).write_text("other: export\n")
    os.symlink(backups_dir / OTHER_YAML, backups_dir / YAML)

    response = await _download(async_client, backups_dir, YAML)

    _assert_named_link_refusal(response, YAML)
    assert "other: export" not in response.text


@pytest.mark.asyncio
async def test_download_of_a_relative_link_is_refused(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    os.symlink(OTHER_ZIP, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)


@pytest.mark.asyncio
async def test_download_of_a_link_outside_the_folder_names_the_file(async_client, backups_dir, tmp_path):
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"top-secret-contents")
    os.symlink(outside, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)
    assert b"top-secret-contents" not in response.content


@pytest.mark.asyncio
async def test_download_of_a_self_looping_link_names_the_file(async_client, backups_dir):
    os.symlink(ZIP, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)


@pytest.mark.asyncio
async def test_download_of_a_broken_link_names_the_file(async_client, backups_dir):
    os.symlink(backups_dir / OTHER_ZIP, backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)


@pytest.mark.asyncio
async def test_download_opens_without_following_a_link_swapped_in_after_the_check(
    async_client, backups_dir,
):
    """The path check can pass on a regular file that a link then replaces.

    Simulated by making the resolve step see no link at all: only the
    ``O_NOFOLLOW`` open stands between the request and the target's bytes.
    """
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    os.symlink(backups_dir / OTHER_ZIP, backups_dir / ZIP)

    with patch("os.path.realpath", side_effect=_resolve_nothing):
        response = await _download(async_client, backups_dir, ZIP)

    _assert_named_link_refusal(response, ZIP)
    assert b"other backup bytes" not in response.content


@pytest.mark.asyncio
async def test_download_of_a_fifo_with_a_backup_name_does_not_hang(async_client, backups_dir):
    os.mkfifo(backups_dir / ZIP)

    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_download_of_a_folder_with_a_backup_name_is_not_found(async_client, backups_dir):
    (backups_dir / ZIP).mkdir()

    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_download_of_a_real_zip_streams_its_exact_bytes(async_client, backups_dir):
    payload = os.urandom(3 * 1024 * 1024 + 17)
    (backups_dir / ZIP).write_bytes(payload)

    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == f'attachment; filename="{ZIP}"'


@pytest.mark.asyncio
async def test_download_of_a_real_yaml_returns_its_text(async_client, backups_dir):
    (backups_dir / YAML).write_text("name: café\n", encoding="utf-8")

    response = await _download(async_client, backups_dir, YAML)

    assert response.status_code == 200
    assert response.text == "name: café\n"
    assert "text/yaml" in response.headers["content-type"]
    assert response.headers["content-disposition"] == f'attachment; filename="{YAML}"'


@pytest.mark.asyncio
async def test_download_of_a_missing_backup_is_not_found(async_client, backups_dir):
    response = await _download(async_client, backups_dir, ZIP)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_download_through_a_linked_backups_folder_still_works(async_client, tmp_path):
    """The folder itself may be a link (a bind-mount layout): only the entry is checked."""
    real = tmp_path / "real-backups"
    real.mkdir()
    (real / ZIP).write_bytes(b"zip bytes")
    linked = tmp_path / "backups"
    os.symlink(real, linked)

    response = await _download(async_client, linked, ZIP)

    assert response.status_code == 200
    assert response.content == b"zip bytes"


# ---------------------------------------------------------------------------
# Delete: a self-looping link gets a0ifh's named message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_of_a_self_looping_link_names_the_file(async_client, backups_dir):
    link = backups_dir / ZIP
    os.symlink(ZIP, link)

    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        response = await async_client.delete(f"/api/backup/saved/{ZIP}")

    _assert_named_link_refusal(response, ZIP)
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_delete_of_a_link_swapped_in_after_the_check_keeps_its_target(
    async_client, backups_dir,
):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    link = backups_dir / ZIP
    os.symlink(backups_dir / OTHER_ZIP, link)

    with patch("os.path.realpath", side_effect=_resolve_nothing), patch(
        "routers.backup.BACKUPS_DIR", backups_dir
    ):
        response = await async_client.delete(f"/api/backup/saved/{ZIP}")

    _assert_named_link_refusal(response, ZIP)
    assert (backups_dir / OTHER_ZIP).read_bytes() == b"other backup bytes"
    assert link.is_symlink()


# ---------------------------------------------------------------------------
# Listing: GET /api/backup/saved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listing_skips_a_link_to_another_backup(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    os.symlink(backups_dir / OTHER_ZIP, backups_dir / ZIP)

    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        response = await async_client.get("/api/backup/saved")

    assert response.status_code == 200
    assert [entry["filename"] for entry in response.json()] == [OTHER_ZIP]


@pytest.mark.asyncio
async def test_listing_survives_a_broken_or_looping_link(async_client, backups_dir):
    (backups_dir / OTHER_ZIP).write_bytes(b"other backup bytes")
    os.symlink(backups_dir / "gone.zip", backups_dir / ZIP)
    os.symlink(YAML, backups_dir / YAML)

    with patch("routers.backup.BACKUPS_DIR", backups_dir):
        response = await async_client.get("/api/backup/saved")

    assert response.status_code == 200
    assert [entry["filename"] for entry in response.json()] == [OTHER_ZIP]
