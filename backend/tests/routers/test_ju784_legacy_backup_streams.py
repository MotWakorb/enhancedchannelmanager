"""The legacy backup routes write the ZIP to disk, not RAM (bead enhancedchannelmanager-ju784).

WHAT WAS WRONG
--------------

``GET /api/backup/create`` and ``POST /api/backup/save`` built the whole backup
ZIP in an ``io.BytesIO``: the scrubbed ``journal.db``, every uploaded logo and
``settings.json``. ``/save`` then copied it once more with ``getvalue()``. On a
multi-gigabyte database that is a multi-gigabyte allocation in the single
uvicorn worker, and the OOM killer takes the whole application with it.

WHAT THIS PINS
--------------

* Neither route builds the ZIP in memory: ``io.BytesIO`` is not used, and the
  peak traced allocation while building a ZIP around a 24 MiB logo stays far
  below that logo's size.
* ``/create`` streams the ZIP from a temp file in the system temp directory;
  ``/save`` writes it straight into the backups directory. Both check free
  space first (the nh5gb ``_require_free_space``), counting the ZIP and the
  scrub copy that sits beside it, and answer 507 with the volume and the
  figures when it is short.
* The response contract is unchanged: ``/create`` sends ``application/zip``
  with ``Content-Disposition: attachment; filename="ecm-backup-<UTC ts>.zip"``
  and no ``Content-Length`` (it was a ``StreamingResponse`` before too), and
  the same members with the same bytes. ``/save`` answers
  ``{filename, size_bytes, created_at}`` with ``size_bytes`` the file's size.
* The temp file is gone once the response is sent, when the client
  disconnects partway, and on every failure path while building.
"""
from __future__ import annotations

import errno
import io
import re
import shutil
import sqlite3
import tempfile
import tracemalloc
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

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
    monkeypatch.delenv("SQLITE_TMPDIR", raising=False)
    return path


def _make_db(path: Path) -> Path:
    permitted = sorted(backup_mod._STANDARD_ARTIFACT_TABLES)[0]
    conn = sqlite3.connect(str(path))
    try:
        conn.execute('CREATE TABLE "%s" (id INTEGER PRIMARY KEY, body TEXT)' % permitted)
        conn.executemany('INSERT INTO "%s" (body) VALUES (?)' % permitted, [("x" * 500,)] * 20)
        conn.commit()
    finally:
        conn.close()
    return path


@pytest.fixture
def legacy_config(tmp_path, temp_dir):
    """A synthetic /config: settings.json, a real journal.db, one logo."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    journal = _make_db(config_dir / "journal.db")
    settings_file = config_dir / "settings.json"
    settings_file.write_text('{"url": "http://test:9191"}')
    logos = config_dir / "uploads" / "logos"
    logos.mkdir(parents=True)
    (logos / "a.png").write_bytes(b"\x89PNG" + b"\x01" * 4000)
    engine = MagicMock()
    engine.connect.return_value.__enter__ = MagicMock(return_value=MagicMock())
    engine.connect.return_value.__exit__ = MagicMock(return_value=False)
    patches = [
        patch.object(backup_mod, "CONFIG_DIR", config_dir),
        patch.object(backup_mod, "CONFIG_FILE", settings_file),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=engine),
        patch.object(backup_mod, "BACKUPS_DIR", tmp_path / "backups"),
    ]
    for p in patches:
        p.start()
    try:
        yield config_dir
    finally:
        for p in patches:
            p.stop()


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


class _NoBytesIO:
    """Stands in for ``routers.backup.io``: any BytesIO use fails the test."""

    def __getattr__(self, name):
        if name == "BytesIO":
            raise AssertionError("the legacy backup built its ZIP in io.BytesIO")
        return getattr(io, name)


def _members(data_or_path) -> dict[str, bytes]:
    source = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path
    with zipfile.ZipFile(source) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


class TestNoInMemoryZip:
    @pytest.mark.asyncio
    async def test_create_never_uses_bytesio(self, async_client, legacy_config, temp_dir):
        with patch.object(backup_mod, "io", _NoBytesIO()):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 200, response.text
        assert "journal.db" in _members(response.content)

    @pytest.mark.asyncio
    async def test_save_never_uses_bytesio(self, async_client, legacy_config, temp_dir):
        with patch.object(backup_mod, "io", _NoBytesIO()):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 200, response.text

    def test_building_the_zip_does_not_hold_it_in_memory(self, legacy_config, temp_dir):
        """Peak traced allocation stays far below a large incompressible member."""
        big = legacy_config / "uploads" / "logos" / "big.png"
        with open(big, "wb") as fh:
            for _ in range(24):
                fh.write(__import__("os").urandom(MB))
        tracemalloc.start()
        try:
            handle = backup_mod._build_legacy_backup_temp()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        try:
            assert peak < 8 * MB, "peak %.1f MB while zipping a 24 MB logo" % (peak / MB)
            with zipfile.ZipFile(handle) as zf:
                assert zf.getinfo("uploads/logos/big.png").file_size == 24 * MB
        finally:
            handle.close()


class TestCreateContract:
    @pytest.mark.asyncio
    async def test_headers_filename_and_content_are_unchanged(
        self, async_client, legacy_config, temp_dir
    ):
        response = await async_client.get("/api/backup/create")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/zip"
        assert re.fullmatch(
            r'attachment; filename="ecm-backup-\d{4}-\d{2}-\d{2}_\d{6}\.zip"',
            response.headers["content-disposition"],
        )
        # A StreamingResponse before and after: no declared length.
        assert "content-length" not in response.headers
        members = _members(response.content)
        assert set(members) == {
            "settings.json", "journal.db", "uploads/logos/a.png", "ecm_backup.json",
        }
        # Same bytes the in-memory builder produces for the same /config.
        expected = _members(backup_mod._create_backup_zip())
        assert {k: v for k, v in members.items() if k != "ecm_backup.json"} == {
            k: v for k, v in expected.items() if k != "ecm_backup.json"
        }

    @pytest.mark.asyncio
    async def test_temp_file_is_gone_once_the_response_is_sent(
        self, async_client, legacy_config, temp_dir
    ):
        response = await async_client.get("/api/backup/create")
        assert response.status_code == 200
        assert _leftovers(temp_dir) == []

    def test_temp_file_name_is_gone_before_the_first_byte(self, legacy_config, temp_dir):
        """The file is unlinked once built; only the open handle keeps its bytes."""
        handle = backup_mod._build_legacy_backup_temp()
        try:
            assert _leftovers(temp_dir) == []
            assert handle.read(2) == b"PK"
        finally:
            handle.close()

    @pytest.mark.asyncio
    async def test_client_disconnect_closes_the_handle(self, legacy_config, temp_dir):
        handle = backup_mod._build_legacy_backup_temp()
        response = backup_mod._TempFileStreamingResponse(
            handle,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="x.zip"'},
        )
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body":
                raise OSError(errno.EPIPE, "client went away")

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET",
                 "path": "/api/backup/create", "headers": []}
        with pytest.raises(Exception):
            await response(scope, receive, send)
        assert handle.closed
        assert _leftovers(temp_dir) == []


class TestFreeSpace:
    @pytest.mark.asyncio
    async def test_create_counts_the_zip_and_the_scrub_copy_on_the_temp_volume(
        self, async_client, legacy_config, temp_dir
    ):
        journal = legacy_config / "journal.db"
        need = backup_mod._legacy_zip_bytes_estimate() + journal.stat().st_size + HEADROOM
        with patch.object(database, "_disk_usage", return_value=_usage(need - 1)):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 507, response.text
        detail = response.json()["detail"]
        assert str(temp_dir) in detail
        assert "temporary backup ZIP" in detail
        assert _leftovers(temp_dir) == []
        with patch.object(database, "_disk_usage", return_value=_usage(need)):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    async def test_save_checks_the_backups_volume_for_the_zip(
        self, async_client, legacy_config, temp_dir, tmp_path, monkeypatch
    ):
        backups = tmp_path / "backups"
        backups.mkdir()
        estimate = backup_mod._legacy_zip_bytes_estimate()

        def _disk_usage(path):
            if Path(path) == backups:
                return _usage(estimate + HEADROOM - 1)
            return _usage(1 << 40)

        monkeypatch.setattr(database, "_disk_usage", _disk_usage)
        monkeypatch.setattr(
            backup_mod, "_volume_id", lambda p: "dest" if Path(p) == backups else "tmp"
        )
        response = await async_client.post("/api/backup/save")
        assert response.status_code == 507, response.text
        assert str(backups) in response.json()["detail"]
        assert _leftovers(backups) == []
        assert _leftovers(temp_dir) == []

    def test_estimate_bounds_the_zip_that_is_written(self, legacy_config, temp_dir):
        handle = backup_mod._build_legacy_backup_temp()
        try:
            handle.seek(0, 2)
            assert handle.tell() <= backup_mod._legacy_zip_bytes_estimate()
        finally:
            handle.close()


class TestFailurePathsLeaveNothing:
    @pytest.mark.asyncio
    async def test_a_scrub_failure_leaves_no_zip_or_copy(self, async_client, legacy_config, temp_dir):
        with patch.object(
            backup_mod, "_scrub_journal_db_in_place",
            side_effect=backup_mod.BackupScrubError("boom"),
        ):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 500
        assert _leftovers(temp_dir) == []

    @pytest.mark.asyncio
    async def test_enospc_while_zipping_is_507_and_leaves_nothing(
        self, async_client, legacy_config, temp_dir
    ):
        real_write = zipfile.ZipFile.write

        def _full(self, filename, arcname=None, *args, **kwargs):
            if arcname == "journal.db":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(self, filename, arcname, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", _full):
            response = await async_client.get("/api/backup/create")
        assert response.status_code == 507, response.text
        assert _leftovers(temp_dir) == []

    @pytest.mark.asyncio
    async def test_a_save_failure_leaves_no_partial_file(
        self, async_client, legacy_config, temp_dir, tmp_path
    ):
        with patch.object(
            backup_mod, "_scrub_journal_db_in_place",
            side_effect=backup_mod.BackupScrubError("boom"),
        ):
            response = await async_client.post("/api/backup/save")
        assert response.status_code == 500
        assert _leftovers(tmp_path / "backups") == []
        assert _leftovers(temp_dir) == []

    def test_an_interrupt_while_building_leaves_nothing(self, legacy_config, temp_dir):
        held_before = set(backup_mod._HELD_TEMP_LOCKS)
        with patch.object(backup_mod, "_build_manifest", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                backup_mod._build_legacy_backup_temp()
        assert _leftovers(temp_dir) == []
        # Only this test's locks: others on the same xdist worker are not ours.
        assert set(backup_mod._HELD_TEMP_LOCKS) == held_before


class TestSave:
    @pytest.mark.asyncio
    async def test_save_persists_the_zip_and_reports_its_size(
        self, async_client, legacy_config, temp_dir, tmp_path
    ):
        response = await async_client.post("/api/backup/save")
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"filename", "size_bytes", "created_at"}
        saved = tmp_path / "backups" / body["filename"]
        assert body["size_bytes"] == saved.stat().st_size
        assert "journal.db" in _members(saved)
        assert (saved.stat().st_mode & 0o777) == 0o600
        assert _leftovers(temp_dir) == []
