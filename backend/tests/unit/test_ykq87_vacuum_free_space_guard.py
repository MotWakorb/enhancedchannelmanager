"""VACUUM can never fill the disk (bead ykq87, GH #1254).

In WAL mode a VACUUM writes a full copy of the database into the WAL, so it
needs about the database's size free on the volume holding it. Startup used to
run one unconditionally, before the large tables were pruned, with no
free-space check. When it failed with "database or disk is full" it left the
WAL at almost the database's size, so /config stayed 100% full and every later
write and WAL checkpoint failed.

These tests pin the replacement:

* startup does not VACUUM at all; the Database Cleanup task, which prunes
  first, is the only scheduled VACUUM;
* every VACUUM goes through ``database.vacuum_if_space_allows``, which skips
  with a warning when the volume lacks room and, when a VACUUM fails anyway,
  truncates the WAL it left behind.

Free space is simulated through the injectable ``database._disk_usage``; no
test fills a real disk. The disk-full test uses a per-process file-size limit
in a subprocess, so the real SQLite VACUUM really fails mid-write and really
leaves a WAL behind.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database

BACKEND_DIR = Path(__file__).resolve().parents[2]
GIB = 1024 ** 3


def _usage(free: int):
    """A ``shutil.disk_usage`` result with ``free`` bytes available."""
    return shutil._ntuple_diskusage(100 * GIB, 100 * GIB - free, free)


def _wal_engine(db_file: Path):
    """A file-backed engine; the app's connect hook puts it in WAL mode."""
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _seed(engine, rows: int = 400, delete_every: int = 2) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS blob_rows (id INTEGER PRIMARY KEY, body BLOB)"))
        for _ in range(rows):
            conn.execute(text("INSERT INTO blob_rows (body) VALUES (randomblob(4000))"))
        conn.execute(text(f"DELETE FROM blob_rows WHERE id % {delete_every} = 0"))
    with engine.connect() as conn:
        conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))


class _VacuumSpy:
    """Records every VACUUM statement any engine executes while installed."""

    def __init__(self):
        self.count = 0

    def __call__(self, conn, cursor, statement, parameters, context, executemany):
        if statement.strip().upper().startswith("VACUUM"):
            self.count += 1

    def __enter__(self):
        event.listen(Engine, "before_cursor_execute", self)
        return self

    def __exit__(self, *exc):
        event.remove(Engine, "before_cursor_execute", self)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


class TestStartupDoesNotVacuum:
    def test_startup_maintenance_runs_no_vacuum(self, tmp_path):
        """The startup purge still runs; the VACUUM after it does not."""
        engine = _wal_engine(tmp_path / "journal.db")
        database.Base.metadata.create_all(engine)
        with _VacuumSpy() as spy:
            database._perform_maintenance(engine)
        assert spy.count == 0, "startup maintenance must not VACUUM (GH #1254)"
        engine.dispose()

    def test_startup_opens_the_database_with_no_free_space(self, tmp_path, monkeypatch):
        """A full volume cannot stop or be made worse by startup.

        The real ``init_db`` runs against a tmp journal.db while the volume
        reports zero bytes free: it opens the database, runs no VACUUM, and
        leaves a usable session factory behind.
        """
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        monkeypatch.setattr(database, "CONFIG_DIR", config_dir)
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", config_dir / "journal.db")
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_SessionLocal", None)
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(0))
        try:
            with _VacuumSpy() as spy:
                database.init_db()
            assert spy.count == 0
            with database.get_engine().connect() as conn:
                assert conn.execute(text("SELECT 1")).scalar() == 1
        finally:
            database.close_db()


# ---------------------------------------------------------------------------
# The guarded VACUUM
# ---------------------------------------------------------------------------


class TestVacuumIfSpaceAllows:
    def test_skips_with_a_warning_when_free_space_is_below_need(self, tmp_path, monkeypatch, caplog):
        engine = _wal_engine(tmp_path / "journal.db")
        _seed(engine)
        size_before = (tmp_path / "journal.db").stat().st_size
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(1024))

        with _VacuumSpy() as spy, caplog.at_level(logging.WARNING, logger="database"):
            ran = database.vacuum_if_space_allows(engine)

        assert ran is False
        assert spy.count == 0
        assert (tmp_path / "journal.db").stat().st_size == size_before
        warning = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert "VACUUM skipped" in warning and "free" in warning
        # The database is untouched and still usable.
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM blob_rows")).scalar() == 200
        engine.dispose()

    def test_runs_when_free_space_is_enough(self, tmp_path, monkeypatch):
        engine = _wal_engine(tmp_path / "journal.db")
        _seed(engine)
        size_before = (tmp_path / "journal.db").stat().st_size
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(50 * GIB))

        with _VacuumSpy() as spy:
            ran = database.vacuum_if_space_allows(engine)
        with engine.connect() as conn:
            conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))

        assert ran is True
        assert spy.count == 1
        assert (tmp_path / "journal.db").stat().st_size < size_before
        engine.dispose()

    def test_checks_the_volume_holding_the_database(self, tmp_path, monkeypatch):
        """Free space is read from the database's directory, never /tmp."""
        engine = _wal_engine(tmp_path / "journal.db")
        _seed(engine, rows=20)
        seen = []

        def fake_usage(path):
            seen.append(Path(path))
            return _usage(50 * GIB)

        monkeypatch.setattr(database, "_disk_usage", fake_usage)
        database.vacuum_if_space_allows(engine)
        assert seen and seen[0] == tmp_path
        engine.dispose()

    def test_need_is_live_pages_plus_headroom_and_doubles_on_a_shared_temp_volume(self, tmp_path, monkeypatch):
        """VACUUM writes the compacted copy to SQLite's temp directory and then
        the same pages into the WAL. Both land on the database's volume when the
        temp directory shares it."""
        engine = _wal_engine(tmp_path / "journal.db")
        _seed(engine)
        with engine.connect() as conn:
            page_size = conn.execute(text("PRAGMA page_size")).scalar()
            live = (
                conn.execute(text("PRAGMA page_count")).scalar()
                - conn.execute(text("PRAGMA freelist_count")).scalar()
            ) * page_size
            monkeypatch.setattr(database, "_temp_dir_shares_volume", lambda _db_dir: False)
            separate = database.vacuum_space_needed(conn, tmp_path / "journal.db")
            monkeypatch.setattr(database, "_temp_dir_shares_volume", lambda _db_dir: True)
            shared = database.vacuum_space_needed(conn, tmp_path / "journal.db")
        headroom = database.VACUUM_FREE_SPACE_HEADROOM_BYTES
        assert separate == live + headroom
        assert shared == 2 * live + headroom
        engine.dispose()

    def test_a_failed_vacuum_is_logged_and_the_wal_is_truncated(self, tmp_path, monkeypatch, caplog):
        """Whatever VACUUM raises, the helper logs it, truncates the WAL, and
        re-raises so the caller records the failure."""
        engine = _wal_engine(tmp_path / "journal.db")
        _seed(engine, rows=20)
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(50 * GIB))
        statements = []

        def fail_vacuum(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.strip().upper())
            if statement.strip().upper() == "VACUUM":
                import sqlite3
                raise sqlite3.OperationalError("database or disk is full")

        event.listen(engine, "before_cursor_execute", fail_vacuum)
        try:
            with caplog.at_level(logging.ERROR, logger="database"):
                with pytest.raises(Exception, match="disk is full"):
                    database.vacuum_if_space_allows(engine)
        finally:
            event.remove(engine, "before_cursor_execute", fail_vacuum)

        assert statements.index("VACUUM") < statements.index("PRAGMA WAL_CHECKPOINT(TRUNCATE)")
        errors = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert "VACUUM failed" in errors and "disk is full" in errors
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM blob_rows")).scalar() == 10
        engine.dispose()

    def test_a_real_disk_full_vacuum_leaves_no_wal_behind(self, tmp_path):
        """A real VACUUM, really cut short by a write limit, on a real WAL file.

        RLIMIT_FSIZE caps every file this subprocess writes, so the VACUUM's
        WAL copy hits the cap partway through and SQLite fails the statement,
        exactly as a full volume would, with the partial WAL on disk. Without
        the recovery the WAL stays at the cap; with it, it is truncated to zero
        and every row is still there.
        """
        script = textwrap.dedent(
            """
            import os, resource, shutil, signal, sys
            sys.path.insert(0, sys.argv[1])
            import database
            from sqlalchemy import create_engine, text
            from sqlalchemy.pool import StaticPool

            db = os.path.join(sys.argv[2], "journal.db")
            engine = create_engine(
                f"sqlite:///{db}",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)"))
                for _ in range(600):
                    conn.execute(text("INSERT INTO t (body) VALUES (randomblob(3000))"))
                conn.execute(text("DELETE FROM t WHERE id % 5 = 0"))
            with engine.connect() as conn:
                conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            database._disk_usage = lambda _p: shutil._ntuple_diskusage(10**13, 0, 10**13)
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (os.path.getsize(db) // 3, resource.RLIM_INFINITY))
            try:
                database.vacuum_if_space_allows(engine)
                print("OUTCOME ran")
            except Exception as e:
                print("OUTCOME raised", type(e).__name__)
            wal = db + "-wal"
            print("WAL", os.path.getsize(wal) if os.path.exists(wal) else 0)
            with engine.connect() as conn:
                print("ROWS", conn.execute(text("SELECT count(*) FROM t")).scalar())
            """
        )
        env = {**os.environ, "CONFIG_DIR": str(tmp_path / "config")}
        (tmp_path / "config").mkdir()
        proc = subprocess.run(
            [sys.executable, "-c", script, str(BACKEND_DIR), str(tmp_path)],
            capture_output=True, text=True, timeout=120, env=env, cwd=str(tmp_path),
        )
        assert proc.returncode == 0, proc.stderr
        lines = dict(line.split(" ", 1) for line in proc.stdout.splitlines() if " " in line)
        # The real SQLite failure, not an import or attribute error.
        assert lines.get("OUTCOME") == "raised OperationalError", proc.stdout + proc.stderr
        assert int(lines["WAL"]) == 0, f"WAL left behind after a failed VACUUM: {proc.stdout}"
        assert int(lines["ROWS"]) == 480


# ---------------------------------------------------------------------------
# The Database Cleanup task
# ---------------------------------------------------------------------------


def _cleanup_settings():
    return SimpleNamespace(
        m3u_snapshot_days=90,
        m3u_change_log_days=90,
        unique_client_connection_days=90,
        auto_creation_snapshot_days=30,
        auto_creation_snapshot_max=50,
    )


async def _run_cleanup(engine):
    from tasks.cleanup import CleanupTask

    session = sessionmaker(bind=engine)()
    task = CleanupTask()
    task.vacuum_db = True
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=_cleanup_settings()):
        return await task.execute()


class TestCleanupTaskVacuum:
    @pytest.mark.asyncio
    async def test_cleanup_skips_vacuum_and_keeps_its_prunes_when_space_is_short(self, tmp_path, monkeypatch):
        from models import M3USnapshot

        engine = _wal_engine(tmp_path / "journal.db")
        database.Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        session.add(M3USnapshot(
            m3u_account_id=1,
            snapshot_time=datetime.utcnow() - timedelta(days=200),
            groups_data="{}", total_streams=0,
        ))
        # A newer snapshot of the same account, so the old one is not the
        # account's newest and is prunable (bead qbd8j keeps the newest).
        session.add(M3USnapshot(
            m3u_account_id=1,
            snapshot_time=datetime.utcnow() - timedelta(days=1),
            groups_data="{}", total_streams=0,
        ))
        session.commit()
        session.close()
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(0))

        with _VacuumSpy() as spy:
            result = await _run_cleanup(engine)

        assert spy.count == 0
        assert result.details["deleted"]["vacuum"] == "skipped: not enough free space"
        assert result.details["deleted"]["m3u_snapshots"] == 1
        engine.dispose()

    @pytest.mark.asyncio
    async def test_cleanup_vacuums_when_space_is_enough(self, tmp_path, monkeypatch):
        engine = _wal_engine(tmp_path / "journal.db")
        database.Base.metadata.create_all(engine)
        monkeypatch.setattr(database, "_disk_usage", lambda _path: _usage(50 * GIB))

        with _VacuumSpy() as spy:
            result = await _run_cleanup(engine)

        assert spy.count == 1
        assert result.details["deleted"]["vacuum"] == "completed"
        engine.dispose()
