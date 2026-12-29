"""The scrubbed journal.db copy is built from the permitted tables only (enhancedchannelmanager-fa44h).

The scrub used to copy the whole live file to the temp volume and then drop
every table outside ``_STANDARD_ARTIFACT_TABLES``. So for a while the copy
held every row of every table, and the temp volume had to hold the full file.
``_copy_permitted_tables`` now writes only the permitted tables. These tests
check the copy as it stands BEFORE the scrub runs (the scrub is intercepted),
so the drop pass cannot hide a table that was copied and dropped later.
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pytest

from routers import backup as backup_mod

MARKER = b"fa44h-not-permitted-marker"
# alert_methods is read column by column by the scrub, so the synthetic
# tables here use other permitted names.
PERMITTED = sorted(set(backup_mod._STANDARD_ARTIFACT_TABLES) - {"alert_methods"})


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def _make_db(path: Path, *, journal_mode: str = "WAL", checkpoint: bool = True) -> Path:
    first, second = PERMITTED[0], PERMITTED[1]
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=%s" % journal_mode)
        conn.execute("PRAGMA user_version = 70")
        conn.execute("PRAGMA application_id = 4242")
        conn.execute(
            'CREATE TABLE "%s" (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT, '
            "twice TEXT GENERATED ALWAYS AS (body || body) VIRTUAL)" % first
        )
        conn.execute('CREATE INDEX "ix_%s_body" ON "%s" (body)' % (first, first))
        conn.execute('CREATE TABLE "%s" (k TEXT PRIMARY KEY, v TEXT)' % second)
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, secret BLOB)")
        conn.execute("CREATE INDEX ix_users_secret ON users (secret)")
        conn.execute(
            "CREATE TRIGGER tr_users AFTER INSERT ON users BEGIN "
            "UPDATE users SET secret = secret WHERE id = NEW.id; END"
        )
        conn.execute(
            'CREATE TRIGGER "tr_%s" AFTER INSERT ON "%s" BEGIN SELECT 1; END' % (first, first)
        )
        conn.execute('CREATE VIEW kept_view AS SELECT id, body FROM "%s"' % first)
        conn.executemany(
            'INSERT INTO "%s" (body) VALUES (?)' % first, [("row-%d" % i,) for i in range(30)]
        )
        conn.execute('DELETE FROM "%s" WHERE id > 25' % first)  # seq 30 > max rowid 25
        conn.executemany('INSERT INTO "%s" (k, v) VALUES (?, ?)' % second, [("a", "1"), ("b", "2")])
        conn.executemany(
            "INSERT INTO users (secret) VALUES (? || randomblob(64))", [(MARKER,)] * 200
        )
        conn.commit()
        if journal_mode.upper() == "WAL" and checkpoint:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def _copy_before_scrub(monkeypatch, src: Path, keep: Path) -> dict:
    """Run the backup's copy and keep the copy exactly as the scrub would receive it."""
    seen: dict = {}

    def _capture(tmp_copy, excluded_rows=None):
        seen["excluded"] = excluded_rows
        seen["raw"] = Path(tmp_copy).read_bytes()
        conn = sqlite3.connect(str(tmp_copy))
        try:
            conn.execute("VACUUM INTO ?", (str(keep),))
        finally:
            conn.close()

    monkeypatch.setattr(backup_mod, "_scrub_journal_db_in_place", _capture)
    out = backup_mod._scrub_journal_db_to_temp(src)
    seen["out"] = out
    return seen


def _schema(path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(
            "SELECT type, name, tbl_name FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


def test_nothing_outside_the_permitted_tables_is_copied(tmp_path, temp_dir, monkeypatch):
    src = _make_db(tmp_path / "journal.db")
    assert MARKER in src.read_bytes()
    seen = _copy_before_scrub(monkeypatch, src, tmp_path / "kept.db")
    try:
        assert MARKER not in seen["raw"], "a non-permitted table's rows reached the copy"
        tables = {name for kind, name, _ in _schema(tmp_path / "kept.db") if kind == "table"}
        assert tables - {"sqlite_sequence"} <= set(backup_mod._STANDARD_ARTIFACT_TABLES)
        for kind, name, table in _schema(tmp_path / "kept.db"):
            assert kind == "view" or table in backup_mod._STANDARD_ARTIFACT_TABLES \
                or table == "sqlite_sequence", (kind, name, table)
        # Reported for the security log line, counted but not copied.
        assert seen["excluded"] == {"users": 200}
    finally:
        backup_mod._unlink_sqlite_files(seen["out"])


@pytest.mark.parametrize("mode", ["WAL", "DELETE"])
def test_the_permitted_tables_arrive_whole(tmp_path, temp_dir, monkeypatch, mode):
    src = _make_db(tmp_path / "journal.db", journal_mode=mode)
    first, second = PERMITTED[0], PERMITTED[1]
    seen = _copy_before_scrub(monkeypatch, src, tmp_path / "kept.db")
    try:
        kept = sqlite3.connect(str(tmp_path / "kept.db"))
        live = sqlite3.connect(str(src))
        try:
            for table in (first, second):
                query = 'SELECT * FROM "%s" ORDER BY 1' % table
                assert kept.execute(query).fetchall() == live.execute(query).fetchall()
            assert kept.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", (first,)
            ).fetchone() == (30,)
            assert kept.execute("PRAGMA user_version").fetchone() == (70,)
            assert kept.execute("PRAGMA application_id").fetchone() == (4242,)
            assert kept.execute("SELECT COUNT(*) FROM kept_view").fetchone() == (25,)
            names = {name for _, name, _ in _schema(tmp_path / "kept.db")}
            assert {"ix_%s_body" % first, "tr_%s" % first, "kept_view"} <= names
            assert not {"users", "ix_users_secret", "tr_users"} & names
        finally:
            kept.close()
            live.close()
    finally:
        backup_mod._unlink_sqlite_files(seen["out"])


def test_rows_still_in_the_live_wal_are_copied(tmp_path, temp_dir, monkeypatch):
    """A consistent snapshot through SQLite, not a copy of the main file alone."""
    src = _make_db(tmp_path / "journal.db", checkpoint=False)
    holder = sqlite3.connect(str(src))  # keeps the WAL from being checkpointed away
    try:
        holder.execute("PRAGMA wal_autocheckpoint = 0")
        holder.execute('INSERT INTO "%s" (k, v) VALUES (\'wal-only\', \'x\')' % PERMITTED[1])
        holder.commit()
        assert Path(str(src) + "-wal").stat().st_size > 0
        seen = _copy_before_scrub(monkeypatch, src, tmp_path / "kept.db")
        try:
            kept = sqlite3.connect(str(tmp_path / "kept.db"))
            try:
                assert kept.execute(
                    'SELECT v FROM "%s" WHERE k = \'wal-only\'' % PERMITTED[1]
                ).fetchone() == ("x",)
            finally:
                kept.close()
        finally:
            backup_mod._unlink_sqlite_files(seen["out"])
    finally:
        holder.close()


def test_the_live_database_is_not_changed(tmp_path, temp_dir, monkeypatch):
    src = _make_db(tmp_path / "journal.db", journal_mode="DELETE")
    before = src.read_bytes()
    out = backup_mod._scrub_journal_db_to_temp(src)
    backup_mod._unlink_sqlite_files(out)
    assert src.read_bytes() == before


def test_the_full_scrub_still_logs_what_was_left_out(tmp_path, temp_dir, caplog):
    src = _make_db(tmp_path / "journal.db")
    with caplog.at_level("WARNING", logger=backup_mod.logger.name):
        out = backup_mod._scrub_journal_db_to_temp(src)
    try:
        conn = sqlite3.connect(str(out))
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        finally:
            conn.close()
        assert MARKER not in out.read_bytes()
    finally:
        backup_mod._unlink_sqlite_files(out)
    lines = [r.getMessage() for r in caplog.records if "non-permitted table" in r.getMessage()]
    assert len(lines) == 1 and "users=200 rows" in lines[0], lines


def test_the_migration_copy_stays_byte_for_byte(tmp_path, temp_dir):
    src = _make_db(tmp_path / "journal.db", journal_mode="DELETE")
    out = backup_mod._scrub_journal_db_to_temp(src, include_credentials=True)
    try:
        assert out.read_bytes() == src.read_bytes()
    finally:
        backup_mod._unlink_sqlite_files(out)
