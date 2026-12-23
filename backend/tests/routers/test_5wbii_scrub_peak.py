"""The backup scrub's temp-volume peak, and the free-space check sized to it (bead 5wbii).

WHAT WAS WRONG
--------------

Every standard backup copies ``journal.db`` into the temp directory, drops the
tables a standard artifact does not carry (``secure_delete`` on), and VACUUMs
the copy. The copy kept the live database's WAL journal mode, so each DROP
rewrote the dropped table's freed pages into a WAL beside the copy, and the
VACUUM wrote the kept pages through it again. The free-space check sized for
that: the copy plus the live pages twice, up to three times the database. The
#1254 reporter's 6.28 GB database needed about 19 GB free, and hosts with
two or three times the database free were refused.

WHAT THIS PINS
--------------

* The copy is a private throwaway, so the scrub runs it with
  ``journal_mode=OFF``: the drops zero pages in place and the VACUUM writes
  its result straight back, so no WAL or rollback journal grows beside it. The
  copy's journal mode is put back (WAL for a WAL database) before it is handed
  to the ZIP, and the result must pass ``PRAGMA quick_check``.
* The free-space check now matches what is written: before the copy, its size
  on the temp volume; after the drops, the copy's remaining live pages on
  SQLite's temp volume for the VACUUM's temporary database, read from the
  copy itself. Both keep the fixed headroom free.
* Fail closed: a copy whose journal mode cannot be switched or restored, that
  fails ``quick_check``, or whose VACUUM is interrupted or runs out of space
  is removed, and the backup fails. No path returns an unscrubbed or partly
  written copy.

Free space is simulated through ``database._disk_usage``; no test fills a disk.
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

import database
from routers import backup as backup_mod

HEADROOM = backup_mod._DISK_HEADROOM_BYTES
MARKER = b"5wbii-dropped-row-marker"


def _usage(free: int):
    return shutil._ntuple_diskusage(1 << 40, (1 << 40) - max(free, 0), max(free, 0))


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    monkeypatch.delenv("SQLITE_TMPDIR", raising=False)
    return path


def _make_db(path: Path, *, journal_mode: str = "WAL", kept_rows: int = 40,
             dropped_rows: int = 1500, pruned_rows: int = 0) -> Path:
    """A real journal.db: one permitted table, one table the scrub drops.

    The dropped table is several MB, so a WAL beside the copy would be too.
    ``pruned_rows`` leaves a freelist the way a pruned, un-VACUUMed DB does.
    """
    permitted = sorted(backup_mod._STANDARD_ARTIFACT_TABLES)[0]
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=%s" % journal_mode)
        conn.execute('CREATE TABLE "%s" (id INTEGER PRIMARY KEY, body TEXT)' % permitted)
        conn.execute("CREATE TABLE history_junk (id INTEGER PRIMARY KEY, body BLOB)")
        conn.executemany(
            'INSERT INTO "%s" (body) VALUES (?)' % permitted,
            [("x" * 2000,)] * kept_rows,
        )
        conn.executemany(
            "INSERT INTO history_junk (body) VALUES (? || randomblob(4000))",
            [(MARKER,)] * (pruned_rows + dropped_rows),
        )
        if pruned_rows:
            conn.execute("DELETE FROM history_junk WHERE id <= ?", (pruned_rows,))
        conn.commit()
        if journal_mode.upper() == "WAL":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def _kept_bytes(src: Path, scratch: Path) -> int:
    """Live bytes of ``src`` once the non-permitted tables are gone.

    Computed independently of the code under test: a copy, the same drops,
    then page_count minus freelist_count.
    """
    copy = scratch / "kept-probe.db"
    shutil.copyfile(src, copy)
    conn = sqlite3.connect(str(copy))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for t in tables:
            if t not in backup_mod._STANDARD_ARTIFACT_TABLES and not t.startswith("sqlite_"):
                conn.execute('DROP TABLE "%s"' % t)
        conn.commit()
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        live = (conn.execute("PRAGMA page_count").fetchone()[0]
                - conn.execute("PRAGMA freelist_count").fetchone()[0]) * page_size
    finally:
        conn.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(copy) + suffix).unlink(missing_ok=True)
    return live


def _dir_bytes(directory: Path) -> int:
    return sum(p.stat().st_size for p in directory.iterdir() if p.is_file())


def _virtual_volume(monkeypatch, directory: Path, budget: int) -> None:
    """A volume of ``budget`` free bytes that the files in ``directory`` use up."""
    monkeypatch.setattr(
        database, "_disk_usage", lambda p: _usage(budget - _dir_bytes(directory)),
    )


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


class _Conn:
    """A real sqlite3 connection whose statements pass through ``hook(sql, path)``.

    ``hook`` may raise, or return replacement SQL (to simulate SQLite answering
    differently); returning ``None`` runs the statement as written.
    """

    def __init__(self, real, path, hook):
        self._real, self._path, self._hook = real, path, hook

    def _run(self, target, sql, *args):
        replacement = self._hook(sql, self._path)
        if replacement is not None:
            return target.execute(replacement)
        return target.execute(sql, *args)

    def cursor(self):
        return _Cursor(self._real.cursor(), self)

    def execute(self, sql, *args):
        return self._run(self._real, sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Cursor:
    def __init__(self, real, conn):
        self._real, self._conn = real, conn

    def execute(self, sql, *args):
        self._conn._run(self._real, sql, *args)
        return self

    def __iter__(self):
        return iter(self._real)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _hook_connect(monkeypatch, hook):
    real_connect = sqlite3.connect

    def _connect(path, *args, **kwargs):
        return _Conn(real_connect(path, *args, **kwargs), Path(path), hook)

    monkeypatch.setattr(backup_mod.sqlite3, "connect", _connect)


def _norm(sql: str) -> str:
    return "".join(sql.lower().split())


# ---------------------------------------------------------------------------
# The peak: no journal grows beside the copy
# ---------------------------------------------------------------------------


class TestNoJournalGrowsBesideTheCopy:
    def test_no_wal_or_rollback_journal_grows_while_the_copy_is_scrubbed(
        self, tmp_path, temp_dir, monkeypatch
    ):
        """The dropped table is several MB; before 5wbii its freed pages went to a WAL."""
        src = _make_db(tmp_path / "journal.db")
        seen: list[int] = []

        def _record(sql, path):
            if not _norm(sql).startswith("pragmajournal_mode="):
                for suffix in ("-wal", "-journal"):
                    side = Path(str(path) + suffix)
                    seen.append(side.stat().st_size if side.exists() else 0)
            return None

        _hook_connect(monkeypatch, _record)
        out = backup_mod._scrub_journal_db_to_temp(src)
        try:
            assert seen, "the hook saw the scrub's statements"
            # One WAL header plus a page or two from restoring WAL mode at the
            # end is all that may appear; the drops and VACUUM write none.
            assert max(seen) <= 64 * 1024, max(seen)
        finally:
            backup_mod._unlink_sqlite_files(out)

    @pytest.mark.parametrize("mode, header", [("WAL", (2, 2)), ("DELETE", (1, 1))])
    def test_the_copy_keeps_its_journal_mode(self, tmp_path, temp_dir, mode, header):
        src = _make_db(tmp_path / "journal.db", journal_mode=mode)
        out = backup_mod._scrub_journal_db_to_temp(src)
        try:
            raw = out.read_bytes()
            assert (raw[18], raw[19]) == header
            conn = sqlite3.connect(str(out))
            try:
                assert conn.execute("PRAGMA journal_mode").fetchone()[0] == mode.lower()
                assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
            finally:
                conn.close()
            assert MARKER not in raw, "dropped rows' bytes must not survive in the copy"
            assert _leftovers(temp_dir) == [out.name], _leftovers(temp_dir)
        finally:
            backup_mod._unlink_sqlite_files(out)


# ---------------------------------------------------------------------------
# The estimate: the copy first, the VACUUM's kept pages after the drops
# ---------------------------------------------------------------------------


class TestEstimateMatchesThePeak:
    def test_the_up_front_need_is_the_copy_alone(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db", pruned_rows=600)
        needs = backup_mod._journal_copy_needs(src, include_credentials=False)
        assert [(Path(p), n) for p, n, _ in needs] == [(temp_dir, src.stat().st_size)]

    @pytest.mark.parametrize("pruned_rows", [0, 1200], ids=["no-freelist", "freelist"])
    def test_succeeds_with_the_copy_plus_the_kept_pages_plus_headroom(
        self, tmp_path, temp_dir, monkeypatch, pruned_rows
    ):
        src = _make_db(tmp_path / "journal.db", pruned_rows=pruned_rows)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        budget = src.stat().st_size + _kept_bytes(src, scratch) + HEADROOM
        # Far below the old copy-plus-twice-the-live-pages estimate.
        assert budget < src.stat().st_size + 2 * backup_mod._sqlite_live_bytes(src) + HEADROOM
        _virtual_volume(monkeypatch, temp_dir, budget)
        out = backup_mod._scrub_journal_db_to_temp(src)
        backup_mod._unlink_sqlite_files(out)

    def test_refused_after_the_drops_when_the_vacuum_would_not_fit(
        self, tmp_path, temp_dir, monkeypatch
    ):
        src = _make_db(tmp_path / "journal.db")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        budget = src.stat().st_size + _kept_bytes(src, scratch) + HEADROOM - 1
        _virtual_volume(monkeypatch, temp_dir, budget)
        with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
            backup_mod._scrub_journal_db_to_temp(src)
        assert "VACUUM" in str(info.value), str(info.value)
        assert _leftovers(temp_dir) == []

    def test_the_vacuum_check_reads_sqlites_temp_volume(self, tmp_path, temp_dir, monkeypatch):
        """SQLITE_TMPDIR on another, full volume refuses; the copy's volume is not blamed."""
        src = _make_db(tmp_path / "journal.db")
        sqlite_tmp = tmp_path / "sqlite-tmp"
        sqlite_tmp.mkdir()
        monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_tmp))
        real_volume_id = backup_mod._volume_id
        monkeypatch.setattr(
            backup_mod, "_volume_id",
            lambda p: "other" if Path(p) == sqlite_tmp else real_volume_id(p),
        )
        monkeypatch.setattr(
            database, "_disk_usage",
            lambda p: _usage(HEADROOM if Path(p) == sqlite_tmp else 1 << 40),
        )
        with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
            backup_mod._scrub_journal_db_to_temp(src)
        assert str(sqlite_tmp) in str(info.value)
        assert _leftovers(temp_dir) == []


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------


def _answer(match: str, replacement: str):
    def _hook(sql, path):
        return replacement if _norm(sql) == match else None
    return _hook


def _raise_at(match: str, exc: BaseException):
    def _hook(sql, path):
        if _norm(sql) == match:
            raise exc
        return None
    return _hook


class TestFailsClosed:
    @pytest.mark.parametrize(
        "hook",
        [
            _answer("pragmajournal_mode=off", "SELECT 'wal'"),
            _answer("pragmajournal_mode=wal", "SELECT 'off'"),
            _answer("pragmaquick_check", "SELECT '*** in database main *** Page 7: btreeInitPage() returns error code 11'"),
        ],
        ids=["switch-off-refused", "restore-refused", "quick-check-fails"],
    )
    def test_a_copy_that_cannot_be_shown_sound_is_removed(
        self, tmp_path, temp_dir, monkeypatch, hook
    ):
        src = _make_db(tmp_path / "journal.db")
        _hook_connect(monkeypatch, hook)
        with pytest.raises(backup_mod.BackupScrubError) as info:
            backup_mod._scrub_journal_db_to_temp(src)
        assert not isinstance(info.value, backup_mod.BackupInsufficientSpaceError)
        assert _leftovers(temp_dir) == []

    @pytest.mark.parametrize(
        "exc, raised",
        [
            (KeyboardInterrupt(), KeyboardInterrupt),
            (sqlite3.OperationalError("database or disk is full"),
             backup_mod.BackupInsufficientSpaceError),
            (sqlite3.OperationalError("disk I/O error"), backup_mod.BackupScrubError),
        ],
        ids=["interrupted", "disk-full", "io-error"],
    )
    def test_a_vacuum_that_dies_with_journalling_off_leaves_nothing(
        self, tmp_path, temp_dir, monkeypatch, exc, raised
    ):
        src = _make_db(tmp_path / "journal.db")
        _hook_connect(monkeypatch, _raise_at("vacuum", exc))
        with pytest.raises(raised):
            backup_mod._scrub_journal_db_to_temp(src)
        assert _leftovers(temp_dir) == []

    def test_a_drop_that_fails_with_journalling_off_leaves_nothing(
        self, tmp_path, temp_dir, monkeypatch
    ):
        src = _make_db(tmp_path / "journal.db")
        _hook_connect(
            monkeypatch,
            _raise_at('droptable"history_junk"', sqlite3.OperationalError("disk I/O error")),
        )
        with pytest.raises(backup_mod.BackupScrubError):
            backup_mod._scrub_journal_db_to_temp(src)
        assert _leftovers(temp_dir) == []


def test_a_vacuum_refusal_inside_the_artifact_build_removes_the_partial_artifact(
    tmp_path, temp_dir, monkeypatch
):
    """The scrub runs while the ZIP is open, so its late refusal must clean that up too."""
    from tests.routers.test_nh5gb_backup_free_space import _build

    (tmp_path / "config").mkdir()
    journal = _make_db(tmp_path / "config" / "journal.db")
    dest = tmp_path / "backups"
    dest.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sqlite_tmp = tmp_path / "sqlite-tmp"
    sqlite_tmp.mkdir()
    monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_tmp))
    real_volume_id = backup_mod._volume_id
    monkeypatch.setattr(
        backup_mod, "_volume_id",
        lambda p: "other" if Path(p) == sqlite_tmp else real_volume_id(p),
    )
    short = _kept_bytes(journal, scratch) + HEADROOM - 1
    monkeypatch.setattr(
        database, "_disk_usage",
        lambda p: _usage(short if Path(p) == sqlite_tmp else 1 << 40),
    )
    with pytest.raises(backup_mod.BackupInsufficientSpaceError) as info:
        _build(tmp_path, dest)
    assert str(sqlite_tmp) in str(info.value)
    assert _leftovers(dest) == []
    assert _leftovers(temp_dir) == []
