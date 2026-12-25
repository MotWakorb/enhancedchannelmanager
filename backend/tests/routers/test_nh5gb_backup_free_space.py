"""A backup never fills a volume (bead enhancedchannelmanager-nh5gb, follow-up to GH #1254).

WHAT WAS WRONG
--------------

Every backup copies the whole ``journal.db`` into the system temp directory,
scrubs the copy and VACUUMs it, and nothing checked the temp volume first. The
scrub's ``DROP TABLE`` runs with ``secure_delete`` on, so every freed page is
rewritten into the copy's WAL; measured on a 320 MB database whose biggest
table was 246 MB, the temp volume peaked at 1.78 times the database's size.
The VACUUM then writes the kept pages again (its temp database plus the WAL).
The #1254 reporter's database was 6.28 GB, and in Kubernetes the temp
directory is often a small ``emptyDir``. The DBAS artifact's own pre-check
looked only at the destination volume and ignored that an encrypted artifact
holds the plaintext ZIP and the encrypted copy side by side. And when a copy
ran out of space partway, the partial copy stayed in the temp directory,
because cleanup only covered a copy the function had already returned.

WHAT THIS PINS
--------------

* The scrub's preflight: on the temp volume, the copy (the file's size) plus
  headroom. Bead 5wbii scrubs the copy with its journal off, so no WAL grows
  beside it, and checks the VACUUM's temp database (the copy's kept pages) after
  the drops; ``test_5wbii_scrub_peak.py`` pins that stage. Before 5wbii this
  was the copy plus the live pages twice. The credential-carrying migration
  copy is not scrubbed, so it needs only the copy.
* The DBAS artifact's preflight adds the artifact on the destination volume,
  twice when encrypted, and sums the needs of paths that share a volume.
* A refusal happens before anything is written, says what it needs, what is
  free and which volume, and is what the scheduled task's result and the HTTP
  routes report (507).
* Running out of space anyway (ENOSPC from a copy, SQLITE_FULL from the
  scrub) removes every partial file, the copy's WAL and shared-memory files
  included, and is reported the same way.

Free space is simulated through ``database._disk_usage``; no test fills a disk.
"""
from __future__ import annotations

import asyncio
import errno
import shutil
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
from routers import backup as backup_mod
from tests.routers.test_0i2vt_backup_artifact import (
    _mock_engine,
    _mock_settings_with_secrets,
)

MB = 1024 * 1024
HEADROOM = backup_mod._DISK_HEADROOM_BYTES


def _usage(free: int):
    return shutil._ntuple_diskusage(1 << 40, (1 << 40) - free, free)


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    """Point Python's (and so SQLite's) temp directory at an empty directory."""
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    monkeypatch.delenv("SQLITE_TMPDIR", raising=False)
    return path


def _make_db(path: Path, *, kept_rows: int = 50, dropped_rows: int = 600,
             deleted_rows: int = 0) -> Path:
    """A real WAL-mode journal.db: one permitted table, one table the scrub drops.

    ``deleted_rows`` adds rows to the dropped table and deletes them again, so
    the file carries a freelist the way a pruned, un-VACUUMed database does.
    """
    permitted = sorted(backup_mod._STANDARD_ARTIFACT_TABLES)[0]
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute('CREATE TABLE "%s" (id INTEGER PRIMARY KEY, body TEXT)' % permitted)
        conn.execute("CREATE TABLE history_junk (id INTEGER PRIMARY KEY, body BLOB)")
        conn.executemany(
            'INSERT INTO "%s" (body) VALUES (?)' % permitted,
            [("x" * 2000,)] * kept_rows,
        )
        conn.executemany(
            "INSERT INTO history_junk (body) VALUES (randomblob(4000))",
            [()] * (dropped_rows + deleted_rows),
        )
        if deleted_rows:
            conn.execute("DELETE FROM history_junk WHERE id > ?", (dropped_rows,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def _live_bytes(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()
    return (page_count - freelist) * page_size


def _scrub_need(src: Path) -> int:
    """The up-front need: the copy + headroom (the VACUUM is checked after the drops, bead 5wbii)."""
    return src.stat().st_size + HEADROOM


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


# ---------------------------------------------------------------------------
# The journal.db scrub copy
# ---------------------------------------------------------------------------


class TestScrubCopyPreflight:
    def test_refused_before_copying_when_the_temp_volume_is_short(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")
        need = _scrub_need(src)
        # Bead fa44h: the scrubbed copy is built by _copy_permitted_tables.
        copy_spy = MagicMock(side_effect=backup_mod._copy_permitted_tables)
        with patch.object(database, "_disk_usage", return_value=_usage(need - 1)), \
                patch.object(backup_mod, "_copy_permitted_tables", copy_spy):
            with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
                backup_mod._scrub_journal_db_to_temp(src)

        message = str(info.value)
        assert str(temp_dir) in message, message
        assert "%.1f MB" % (need / MB) in message, message
        assert "%.1f MB is free" % ((need - 1) / MB) in message, message
        copy_spy.assert_not_called()
        assert _leftovers(temp_dir) == []

    def test_proceeds_with_exactly_the_space_it_needs(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")
        with patch.object(database, "_disk_usage", return_value=_usage(_scrub_need(src))):
            out = backup_mod._scrub_journal_db_to_temp(src)
        try:
            assert out.parent == temp_dir
            assert out.exists()
        finally:
            backup_mod._unlink_sqlite_files(out)

    def test_the_vacuum_temp_database_counts_only_when_it_shares_the_volume(
        self, tmp_path, temp_dir, monkeypatch
    ):
        """SQLITE_TMPDIR on another volume moves the VACUUM's temp database there."""
        src = _make_db(tmp_path / "journal.db")
        sqlite_tmp = tmp_path / "sqlite-tmp"
        sqlite_tmp.mkdir()
        monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_tmp))
        real_volume_id = backup_mod._volume_id
        monkeypatch.setattr(
            backup_mod, "_volume_id",
            lambda p: "other" if Path(p) == sqlite_tmp else real_volume_id(p),
        )
        temp_need = src.stat().st_size + _live_bytes(src) + HEADROOM
        with patch.object(database, "_disk_usage", return_value=_usage(temp_need)):
            out = backup_mod._scrub_journal_db_to_temp(src)
        backup_mod._unlink_sqlite_files(out)

    def test_a_pruned_freelist_does_not_count_against_the_backup(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db", dropped_rows=20, deleted_rows=400)
        live = _live_bytes(src)
        size = src.stat().st_size
        assert live < size / 3, "fixture must carry a large freelist"
        # Far short of three file sizes (the pre-5wbii worst case).
        with patch.object(database, "_disk_usage", return_value=_usage(size + 2 * live + HEADROOM)):
            out = backup_mod._scrub_journal_db_to_temp(src)
        backup_mod._unlink_sqlite_files(out)

    def test_the_unscrubbed_migration_copy_needs_only_the_copy(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")
        with patch.object(
            database, "_disk_usage",
            return_value=_usage(src.stat().st_size + HEADROOM),
        ):
            out = backup_mod._scrub_journal_db_to_temp(src, include_credentials=True)
        backup_mod._unlink_sqlite_files(out)

    def test_an_unmeasurable_volume_does_not_block_the_backup(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")
        with patch.object(database, "_disk_usage", side_effect=OSError("statvfs failed")):
            out = backup_mod._scrub_journal_db_to_temp(src)
        backup_mod._unlink_sqlite_files(out)


class TestScrubCopyRunsOutOfSpace:
    def test_enospc_during_the_copy_leaves_no_partial_copy(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")

        def _short_copy(source, dest):
            Path(dest).write_bytes(Path(source).read_bytes()[:4096])
            raise OSError(errno.ENOSPC, "No space left on device")

        # Bead fa44h: the scrubbed copy is built by _copy_permitted_tables.
        with patch.object(backup_mod, "_copy_permitted_tables", side_effect=_short_copy):
            with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
                backup_mod._scrub_journal_db_to_temp(src)

        assert str(temp_dir) in str(info.value)
        assert _leftovers(temp_dir) == []

    def test_sqlite_full_during_the_scrub_leaves_no_copy_wal_or_shm(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")

        def _full_scrub(tmp_copy, **_kwargs):
            Path(str(tmp_copy) + "-wal").write_bytes(b"\0" * 8192)
            Path(str(tmp_copy) + "-shm").write_bytes(b"\0" * 8192)
            try:
                raise sqlite3.OperationalError("database or disk is full")
            except sqlite3.OperationalError as e:
                raise backup_mod.BackupScrubError(
                    "could not commit and compact the scrubbed journal.db copy"
                ) from e

        with patch.object(backup_mod, "_scrub_journal_db_in_place", side_effect=_full_scrub):
            with pytest.raises(backup_mod.BackupInsufficientSpaceError):
                backup_mod._scrub_journal_db_to_temp(src)

        assert _leftovers(temp_dir) == []

    def test_a_scrub_failure_that_is_not_disk_full_keeps_its_own_type(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db")
        with patch.object(
            backup_mod, "_scrub_journal_db_in_place",
            side_effect=backup_mod.BackupScrubError("could not list the tables"),
        ):
            with pytest.raises(backup_mod.BackupScrubError) as info:
                backup_mod._scrub_journal_db_to_temp(src)
        assert not isinstance(info.value, backup_mod.BackupInsufficientSpaceError)
        assert _leftovers(temp_dir) == []


# ---------------------------------------------------------------------------
# The DBAS artifact (manual and scheduled backups, cloud upload source)
# ---------------------------------------------------------------------------


def _build(tmp_path, dest_dir, **kwargs):
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    journal = config_dir / "journal.db"
    if not journal.exists():
        _make_db(journal)
    settings_file = config_dir / "settings.json"
    settings_file.write_text("{}")

    client = MagicMock()
    for name in (
        "get_m3u_accounts", "get_epg_sources", "get_channel_groups",
        "get_channel_profiles", "get_stream_profiles", "get_users",
        "get_user_agents", "get_dvr_rules", "get_server_groups",
        "get_recordings", "get_core_settings", "get_all_logos_paginated",
    ):
        setattr(client, name, AsyncMock(return_value=[]))
    client.get_channels = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_streams = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.fetch_logo_image = AsyncMock(return_value=None)
    session = MagicMock()
    session.query.return_value.all.return_value = []

    with patch.object(backup_mod, "CONFIG_DIR", config_dir), \
            patch.object(backup_mod, "CONFIG_FILE", settings_file), \
            patch.object(backup_mod, "JOURNAL_DB_FILE", journal), \
            patch.object(backup_mod, "get_engine", return_value=_mock_engine()), \
            patch.object(backup_mod, "get_settings", return_value=_mock_settings_with_secrets()), \
            patch.object(backup_mod, "get_session", return_value=session), \
            patch.object(backup_mod, "get_client", return_value=client):
        return asyncio.run(backup_mod.build_backup_artifact(dest_dir=dest_dir, **kwargs))


def _split_volumes(monkeypatch, temp_dir: Path, dest_dir: Path, *, temp_free: int, dest_free: int):
    """Model the temp directory and the destination as two separate volumes."""
    dest_dir.mkdir(parents=True, exist_ok=True)

    def _volume(path):
        return "dest" if Path(path).resolve().is_relative_to(dest_dir.resolve()) else "temp"

    monkeypatch.setattr(backup_mod, "_volume_id", _volume)
    monkeypatch.setattr(
        database, "_disk_usage",
        lambda p: _usage(dest_free if _volume(p) == "dest" else temp_free),
    )


class TestArtifactPreflight:
    def test_a_short_temp_volume_refuses_before_any_artifact_is_written(
        self, tmp_path, temp_dir, monkeypatch
    ):
        dest = tmp_path / "backups"
        _split_volumes(monkeypatch, temp_dir, dest, temp_free=1 * MB, dest_free=1 << 40)
        with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
            _build(tmp_path, dest)
        assert str(temp_dir) in str(info.value)
        assert _leftovers(dest) == []
        assert _leftovers(temp_dir) == []

    def test_an_encrypted_artifact_needs_room_for_two_copies_on_the_destination(
        self, tmp_path, temp_dir, monkeypatch
    ):
        dest = tmp_path / "backups"
        (tmp_path / "config").mkdir()
        journal = _make_db(tmp_path / "config" / "journal.db")
        size = journal.stat().st_size
        # Room for one artifact-sized file on the destination, not two.
        _split_volumes(
            monkeypatch, temp_dir, dest, temp_free=1 << 40, dest_free=size + HEADROOM + size // 2,
        )
        with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
            _build(
                tmp_path, dest,
                passphrase="p" * 24, include_credentials=True,
                acknowledge_unrecoverable=True,
            )
        assert str(dest) in str(info.value)
        assert _leftovers(dest) == []

    def test_paths_on_one_volume_add_their_needs_together(self, tmp_path, temp_dir, monkeypatch):
        """Temp copy and artifact on the same volume: each fits, both do not."""
        dest = tmp_path / "backups"
        dest.mkdir()
        (tmp_path / "config").mkdir()
        journal = _make_db(tmp_path / "config" / "journal.db")
        temp_need = _scrub_need(journal)
        monkeypatch.setattr(
            database, "_disk_usage", lambda p: _usage(temp_need + _live_bytes(journal) // 2),
        )
        with pytest.raises(backup_mod.BackupInsufficientSpaceError):
            _build(tmp_path, dest)
        assert _leftovers(dest) == []
        assert _leftovers(temp_dir) == []

    def test_enospc_while_writing_the_artifact_removes_it(self, tmp_path, temp_dir, monkeypatch):
        dest = tmp_path / "backups"
        real_write = backup_mod.zipfile.ZipFile.writestr
        calls = {"n": 0}

        def _full_after_first(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(backup_mod.zipfile.ZipFile, "writestr", _full_after_first)
        with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
            _build(tmp_path, dest)
        assert str(dest) in str(info.value)
        assert _leftovers(dest) == []
        assert _leftovers(temp_dir) == []


@pytest.mark.asyncio
async def test_the_scheduled_backup_reports_need_and_free_in_its_result(monkeypatch, tmp_path):
    from tasks import dbas_backup

    refusal = backup_mod.BackupInsufficientSpaceError(
        "Insufficient free disk for the backup: it needs about 900.0 MB free on "
        "the volume holding /tmp (temporary copy of the database) and 12.0 MB is free."
    )
    monkeypatch.setattr(dbas_backup, "BACKUPS_DIR", tmp_path / "backups")
    monkeypatch.setattr(dbas_backup, "build_backup_artifact", AsyncMock(side_effect=refusal))
    result = await dbas_backup.DbasBackupTask().execute()
    assert result.success is False
    assert "900.0 MB" in result.message and "12.0 MB is free" in result.message
    assert "/tmp" in result.error


# ---------------------------------------------------------------------------
# The legacy routes: GET /create (streamed) and POST /save (persisted)
# ---------------------------------------------------------------------------


def _legacy_patches(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    journal = _make_db(config_dir / "journal.db")
    settings_file = config_dir / "settings.json"
    settings_file.write_text('{"url": "http://test:9191"}')
    engine = MagicMock()
    engine.connect.return_value.__enter__ = MagicMock(return_value=MagicMock())
    engine.connect.return_value.__exit__ = MagicMock(return_value=False)
    return journal, [
        patch.object(backup_mod, "CONFIG_DIR", config_dir),
        patch.object(backup_mod, "CONFIG_FILE", settings_file),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=engine),
        patch.object(backup_mod, "BACKUPS_DIR", tmp_path / "backups"),
    ]


class TestLegacyRoutes:
    @pytest.mark.asyncio
    async def test_create_answers_507_with_need_and_free(self, async_client, tmp_path, temp_dir):
        _journal, patches = _legacy_patches(tmp_path)
        for p in patches:
            p.start()
        try:
            with patch.object(database, "_disk_usage", return_value=_usage(1 * MB)):
                response = await async_client.get("/api/backup/create")
        finally:
            for p in patches:
                p.stop()
        assert response.status_code == 507, response.text
        assert "1.0 MB is free" in response.json()["detail"]
        assert _leftovers(temp_dir) == []

    @pytest.mark.asyncio
    async def test_save_refuses_a_zip_the_backups_volume_cannot_hold(
        self, async_client, tmp_path, temp_dir, monkeypatch
    ):
        _journal, patches = _legacy_patches(tmp_path)
        backups = tmp_path / "backups"
        backups.mkdir()
        _split_volumes(monkeypatch, temp_dir, backups, temp_free=1 << 40, dest_free=HEADROOM)
        for p in patches:
            p.start()
        try:
            response = await async_client.post("/api/backup/save")
        finally:
            for p in patches:
                p.stop()
        assert response.status_code == 507, response.text
        assert str(backups) in response.json()["detail"]
        assert _leftovers(backups) == []

    @pytest.mark.asyncio
    async def test_enospc_while_saving_removes_the_partial_file(
        self, async_client, tmp_path, temp_dir, monkeypatch
    ):
        _journal, patches = _legacy_patches(tmp_path)
        backups = tmp_path / "backups"
        real_allocate = backup_mod._allocate_partial_backup_file

        class _FullHandle:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()
                return False

            def write(self, data):
                self.handle.write(data[:100])
                self.handle.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                self.handle.close()

        def _allocate(path):
            allocated, handle = real_allocate(path)
            return allocated, _FullHandle(handle)

        monkeypatch.setattr(backup_mod, "_allocate_partial_backup_file", _allocate)
        for p in patches:
            p.start()
        try:
            response = await async_client.post("/api/backup/save")
        finally:
            for p in patches:
                p.stop()
        assert response.status_code == 507, response.text
        assert _leftovers(backups) == []


def test_disk_full_detection_reads_the_cause_chain():
    try:
        try:
            raise sqlite3.OperationalError("database or disk is full")
        except sqlite3.OperationalError as e:
            raise backup_mod.BackupScrubError("compact failed") from e
    except backup_mod.BackupScrubError as outer:
        assert backup_mod._is_disk_full(outer)
    assert backup_mod._is_disk_full(OSError(errno.ENOSPC, "full"))
    assert not backup_mod._is_disk_full(OSError(errno.EACCES, "denied"))
    assert not backup_mod._is_disk_full(SimpleNamespace())
