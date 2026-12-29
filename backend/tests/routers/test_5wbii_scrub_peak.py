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
  to the ZIP, and the result must pass ``PRAGMA integrity_check`` and hold no
  table outside the allowlist.
* The free-space check now matches what is written: before the copy, its size
  on the temp volume; after the drops, the copy's remaining live pages on
  SQLite's temp volume for the VACUUM's temporary database, read from the
  copy itself. Both keep the fixed headroom free.
* ``secure_delete`` zeroes the dropped rows before the VACUUM runs, and SQLite's
  temp directory is found the way SQLite finds it (``SQLITE_TMPDIR``,
  ``TMPDIR``, then the first usable of ``/var/tmp``, ``/usr/tmp``, ``/tmp``,
  ``.``), so the VACUUM check measures the volume the VACUUM really writes to.
* Fail closed: a copy whose journal mode cannot be switched or restored, that
  fails ``integrity_check``, that still holds a non-permitted table, or whose
  VACUUM is interrupted or runs out of space is removed, and the backup fails. No path returns an unscrubbed or partly
  written copy.

Free space is simulated through ``database._disk_usage``; no test fills a disk.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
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
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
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
    def test_the_up_front_need_is_the_live_pages_not_the_file(self, tmp_path, temp_dir):
        """Bead fa44h: the copy holds permitted tables only, so the freelist never counts."""
        src = _make_db(tmp_path / "journal.db", pruned_rows=600)
        needs = backup_mod._journal_copy_needs(src, include_credentials=False)
        live = backup_mod._sqlite_live_bytes(src)
        assert live < src.stat().st_size
        assert [(Path(p), n) for p, n, _ in needs] == [(temp_dir, live)]

    def test_the_migration_copy_needs_the_whole_file(self, tmp_path, temp_dir):
        src = _make_db(tmp_path / "journal.db", pruned_rows=600)
        needs = backup_mod._journal_copy_needs(src, include_credentials=True)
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

    def test_the_copy_holds_only_the_kept_pages_so_the_vacuum_fits_beside_it(
        self, tmp_path, temp_dir, monkeypatch
    ):
        """Bead fa44h: with exactly the up-front need free, the copy (kept
        tables only) and the VACUUM's kept pages fit together on that volume.
        Before fa44h the copy was the whole file and this budget refused the
        VACUUM."""
        src = _make_db(tmp_path / "journal.db")
        budget = backup_mod._sqlite_live_bytes(src) + HEADROOM
        _virtual_volume(monkeypatch, temp_dir, budget)
        out = backup_mod._scrub_journal_db_to_temp(src)
        try:
            assert out.stat().st_size < src.stat().st_size // 4
        finally:
            backup_mod._unlink_sqlite_files(out)

    def test_refused_after_the_copy_when_the_vacuum_would_not_fit(
        self, tmp_path, temp_dir, monkeypatch
    ):
        """The VACUUM's own check still refuses when the volume is short of the kept pages."""
        src = _make_db(tmp_path / "journal.db")
        need = backup_mod._sqlite_live_bytes(src)
        calls: list[int] = []

        def _usage_after_copy(path):
            calls.append(1)
            # Room for the up-front check, then nothing beyond the headroom.
            return _usage(need + HEADROOM if len(calls) == 1 else HEADROOM)

        monkeypatch.setattr(database, "_disk_usage", _usage_after_copy)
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
            _answer("pragmaintegrity_check", "SELECT '*** in database main *** Page 7: btreeInitPage() returns error code 11'"),
        ],
        ids=["switch-off-refused", "restore-refused", "integrity-check-fails"],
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

    def test_a_drop_that_fails_with_journalling_off_raises(
        self, tmp_path, temp_dir, monkeypatch
    ):
        """The drop pass is the second line of defence since fa44h (the copy
        holds permitted tables only), so it is pinned on a whole-file copy."""
        src = _make_db(tmp_path / "journal.db")
        copy = _whole_file_copy(src, tmp_path)
        _hook_connect(
            monkeypatch,
            _raise_at('droptable"history_junk"', sqlite3.OperationalError("disk I/O error")),
        )
        with pytest.raises(backup_mod.BackupScrubError):
            backup_mod._scrub_journal_db_in_place(copy)

    def test_a_failing_copy_leaves_nothing(self, tmp_path, temp_dir, monkeypatch):
        src = _make_db(tmp_path / "journal.db")

        def _fail_the_copy(sql, path):
            if _norm(sql).startswith("insertintomain."):
                raise sqlite3.OperationalError("disk I/O error")
            return None

        _hook_connect(monkeypatch, _fail_the_copy)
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


# ---------------------------------------------------------------------------
# secure_delete and the allowlist, checked on the copy itself
# ---------------------------------------------------------------------------


def test_dropped_rows_are_zeroed_before_the_vacuum_runs(tmp_path, temp_dir, monkeypatch):
    """secure_delete, not only the VACUUM, removes the dropped rows' bytes.

    The scan runs on the copy's raw bytes just before the VACUUM, so this fails
    when ``PRAGMA secure_delete = ON`` is removed even though the VACUUM would
    still rebuild the file without them.
    """
    src = _make_db(tmp_path / "journal.db")
    assert MARKER in src.read_bytes()
    # A whole-file copy: since fa44h the backup's own copy never holds the
    # dropped rows, so the drop pass is pinned where it still has work.
    copy = _whole_file_copy(src, tmp_path)
    scans: list[bool] = []

    def _scan(sql, path):
        if _norm(sql) == "vacuum":
            scans.append(MARKER in path.read_bytes())
        return None

    _hook_connect(monkeypatch, _scan)
    backup_mod._scrub_journal_db_in_place(copy)
    assert scans == [False], scans


def test_a_drop_that_silently_does_nothing_fails_the_scrub(tmp_path, temp_dir, monkeypatch):
    """A non-permitted table still present after the VACUUM must never ship."""
    src = _make_db(tmp_path / "journal.db")
    copy = _whole_file_copy(src, tmp_path)
    _hook_connect(monkeypatch, _answer('droptable"history_junk"', "SELECT 1"))
    with pytest.raises(backup_mod.BackupScrubError) as info:
        backup_mod._scrub_journal_db_in_place(copy)
    assert not isinstance(info.value, backup_mod.BackupInsufficientSpaceError)


def _whole_file_copy(src: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "whole-copy.db"
    shutil.copyfile(src, copy)
    return copy


# ---------------------------------------------------------------------------
# sqlite_temp_dir follows SQLite's own search (os_unix.c unixTempFileDir)
# ---------------------------------------------------------------------------


def _usable(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


class TestSqliteTempDir:
    @pytest.fixture(autouse=True)
    def _no_env(self, monkeypatch):
        monkeypatch.delenv("SQLITE_TMPDIR", raising=False)
        monkeypatch.delenv("TMPDIR", raising=False)

    def test_the_fallbacks_are_sqlites_own_list_in_its_order(self):
        assert database._SQLITE_FALLBACK_TEMP_DIRS == ("/var/tmp", "/usr/tmp", "/tmp", ".")

    def test_sqlite_tmpdir_wins_when_usable(self, tmp_path, monkeypatch):
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir()
        b.mkdir()
        monkeypatch.setenv("SQLITE_TMPDIR", str(a))
        monkeypatch.setenv("TMPDIR", str(b))
        assert database.sqlite_temp_dir() == a

    @pytest.mark.parametrize("problem", ["missing", "a-file", "read-only"])
    def test_an_unusable_sqlite_tmpdir_falls_through_to_tmpdir(self, tmp_path, monkeypatch, problem):
        bad, good = tmp_path / "bad", tmp_path / "good"
        good.mkdir()
        if problem == "a-file":
            bad.write_text("x")
        elif problem == "read-only":
            if os.geteuid() == 0:
                pytest.skip("root can write a mode-0555 directory")
            bad.mkdir()
            bad.chmod(0o555)
        monkeypatch.setenv("SQLITE_TMPDIR", str(bad))
        monkeypatch.setenv("TMPDIR", str(good))
        try:
            assert database.sqlite_temp_dir() == good
        finally:
            if bad.is_dir():
                bad.chmod(0o755)

    def test_with_neither_variable_the_first_usable_fallback_is_used(self, tmp_path, monkeypatch):
        missing, present, later = tmp_path / "missing", tmp_path / "present", tmp_path / "later"
        present.mkdir()
        later.mkdir()
        monkeypatch.setattr(
            database, "_SQLITE_FALLBACK_TEMP_DIRS", (str(missing), str(present), str(later)),
        )
        assert database.sqlite_temp_dir() == present

    def test_an_unusable_tmpdir_falls_through_to_the_fallbacks(self, tmp_path, monkeypatch):
        fallback = tmp_path / "fallback"
        fallback.mkdir()
        monkeypatch.setenv("TMPDIR", str(tmp_path / "missing"))
        monkeypatch.setattr(database, "_SQLITE_FALLBACK_TEMP_DIRS", (str(fallback),))
        assert database.sqlite_temp_dir() == fallback

    def test_nothing_usable_answers_the_current_directory(self, tmp_path, monkeypatch):
        monkeypatch.setattr(database, "_SQLITE_FALLBACK_TEMP_DIRS", (str(tmp_path / "missing"),))
        assert database.sqlite_temp_dir() == Path(".")

    def test_the_python_temp_dir_does_not_steer_it(self, tmp_path, monkeypatch):
        """tempfile.gettempdir() is not SQLite's search; /tmp before /var/tmp is the bug."""
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        expected = next(
            (Path(d) for d in database._SQLITE_FALLBACK_TEMP_DIRS if _usable(Path(d))), Path("."),
        )
        assert database.sqlite_temp_dir() == expected


_WHERE_SQLITE_WRITES = textwrap.dedent('''
    # Reports, as JSON, the directory of every file that was opened during a
    # VACUUM and was already unlinked: SQLite's temp database. It is found by
    # behaviour, not by name: SQLite 3.53 names it etilqs_*, 3.54 opens it
    # with O_TMPFILE, which /proc shows as "<dir>/#<inode> (deleted)".
    import errno, json, os, sqlite3, sys, threading
    db = sys.argv[1]
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE t(b BLOB)")
    c.execute("WITH RECURSIVE x(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM x WHERE i<8000) "
              "INSERT INTO t SELECT randomblob(4000) FROM x")
    c.commit()
    errors, targets, polls = {}, set(), [0]
    def snapshot():
        found = set()
        try:
            fds = os.listdir("/proc/self/fd")
        except OSError as e:
            key = "listdir:" + errno.errorcode.get(e.errno, str(e.errno))
            errors[key] = errors.get(key, 0) + 1
            return found
        for fd in fds:
            try:
                found.add(os.readlink("/proc/self/fd/" + fd))
            except OSError as e:
                # ENOENT is the fd closed between listdir and readlink, among
                # them the listing's own; any other errno is reported.
                key = "readlink:" + errno.errorcode.get(e.errno, str(e.errno))
                errors[key] = errors.get(key, 0) + 1
        return found
    before = snapshot()
    stop = threading.Event()
    def watch():
        while not stop.is_set():
            polls[0] += 1
            targets.update(snapshot())
    t = threading.Thread(target=watch)
    t.start()
    c.execute("VACUUM")
    stop.set()
    t.join()
    temp = sorted(
        x for x in targets - before
        if x.endswith(" (deleted)") and not x.startswith(db)
    )
    print(json.dumps({
        "sqlite": sqlite3.sqlite_version,
        "temp_files": temp,
        "temp_dirs": sorted({os.path.dirname(x) for x in temp}),
        "targets": sorted(targets),
        "errors": errors,
        "polls": polls[0],
    }))
''')


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc to see SQLite's unlinked temp file")
@pytest.mark.parametrize("env_case", ["no-variables", "sqlite-tmpdir-missing"])
def test_sqlite_temp_dir_is_where_sqlite_really_writes_its_vacuum(tmp_path, monkeypatch, env_case):
    """The real library, in a fresh process (SQLite reads the variables once, at start)."""
    env = {k: v for k, v in os.environ.items() if k not in ("SQLITE_TMPDIR", "TMPDIR")}
    monkeypatch.delenv("SQLITE_TMPDIR", raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    if env_case == "sqlite-tmpdir-missing":
        ok = tmp_path / "ok"
        ok.mkdir()
        env["SQLITE_TMPDIR"] = str(tmp_path / "missing")
        env["TMPDIR"] = str(ok)
        monkeypatch.setenv("SQLITE_TMPDIR", env["SQLITE_TMPDIR"])
        monkeypatch.setenv("TMPDIR", env["TMPDIR"])
    result = subprocess.run(
        [sys.executable, "-I", "-c", _WHERE_SQLITE_WRITES, str(tmp_path / "probe.db")],
        env=env, capture_output=True, text=True, timeout=120, check=True,
    )
    report = json.loads(result.stdout)
    unreadable = {k: n for k, n in report["errors"].items() if not k.endswith(":ENOENT")}
    if unreadable:
        # The one condition that blinds the instrument: this process cannot
        # read its own /proc/self/fd links. Named, never inferred from silence.
        pytest.skip("cannot read /proc/self/fd links: %s" % unreadable)
    assert report["temp_dirs"], "the probe saw no SQLite temp file: %s" % json.dumps(report)
    assert {Path(d).resolve() for d in report["temp_dirs"]} == {
        database.sqlite_temp_dir().resolve()
    }, json.dumps(report)
