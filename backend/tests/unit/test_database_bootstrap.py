"""Tests for ``database._bootstrap_alembic`` (bd-fwpzw).

The bootstrap is the only path that runs at every container start, so its
correctness directly determines whether post-baseline migrations land on
upgrade. This suite covers four shapes of journal.db a user can present at
startup:

1. Pre-Alembic install — user tables exist, ``alembic_version`` table missing
   (the population that originally hit the bug). Bootstrap must stamp at the
   baseline revision (NOT head) and then run ``upgrade head`` so 0002, 0003,
   0004 land.

2. Stamped-at-head-but-schema-at-baseline — the affected-user state created
   by the original buggy bootstrap. ``upgrade head`` is a no-op for these
   users; the self-heal canary check has to detect the divergence and
   recover by re-stamping at baseline.

3. Fresh install — empty DB, bootstrap must produce the full head schema.

4. Already at head, healthy — bootstrap must be idempotent and not log the
   self-heal error path.

5. Pathological — canaries still missing after self-heal (mocked
   ``command.upgrade`` no-op) must raise rather than silently continue.

Each test uses a temp file-backed SQLite DB. Alembic operations need a real
file URI (``ScriptDirectory`` + multi-statement transactions are unhappy
against ``:memory:`` engines created independently).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import database


def _make_engine(db_file: Path):
    """Return a file-backed SQLite engine matching production settings."""
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )


def _alembic_config(db_file: Path):
    """Build an Alembic ``Config`` pointed at ``db_file``."""
    from alembic.config import Config

    cfg = Config(str(database.ALEMBIC_INI_PATH))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    return cfg


def _build_pre_alembic_install(db_file: Path) -> None:
    """Materialize a DB with the baseline schema but no ``alembic_version`` table.

    Strategy: run ``alembic upgrade 0001`` to land the baseline DDL — that IS
    the pre-Alembic schema by design — then drop the ``alembic_version``
    table so the bootstrap path sees it as an unstamped legacy install.
    """
    from alembic import command

    cfg = _alembic_config(db_file)
    command.upgrade(cfg, "0001")

    engine = _make_engine(db_file)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE alembic_version"))
    finally:
        engine.dispose()


def _build_stamped_at_head_missing_columns(db_file: Path) -> None:
    """Reproduce the affected-user state: stamped at head, schema at baseline.

    The original buggy bootstrap stamped ``alembic_version`` at head while
    leaving the physical schema at the baseline. ``upgrade head`` is then a
    no-op and post-baseline migrations never apply.
    """
    from alembic import command

    cfg = _alembic_config(db_file)
    command.upgrade(cfg, "0001")

    engine = _make_engine(db_file)
    head = database.get_alembic_head_revision()
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :rev"),
                {"rev": head},
            )
    finally:
        engine.dispose()


def _table_columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
    return {row[1] for row in rows}


def _table_indexes(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"PRAGMA index_list({table})")).fetchall()
    return {row[1] for row in rows}


def _alembic_version(engine) -> str:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
    return row[0] if row else ""


class TestBootstrapAlembic:
    """End-to-end coverage for the four DB shapes ``init_db`` may encounter."""

    def test_bootstrap_pre_alembic_install_runs_all_migrations(self, tmp_path):
        """Pre-Alembic install: stamp at baseline, then upgrade head applies 0002-0004."""
        db_file = tmp_path / "pre_alembic.db"
        _build_pre_alembic_install(db_file)

        engine = _make_engine(db_file)
        try:
            # Sanity: baseline column from 0002 must NOT yet be present.
            assert "match_scope_target_group" not in _table_columns(engine, "auto_creation_rules")

            database._bootstrap_alembic(engine)

            head = database.get_alembic_head_revision()
            assert _alembic_version(engine) == head, (
                "alembic_version must be stamped at head after bootstrap"
            )
            assert "match_scope_target_group" in _table_columns(engine, "auto_creation_rules"), (
                "Migration 0002 column missing — bootstrap stamped instead of upgrading"
            )
            assert "idx_journal_batch_id" in _table_indexes(engine, "journal_entries"), (
                "Migration 0004 index missing — bootstrap stopped before head"
            )
        finally:
            engine.dispose()

    def test_bootstrap_self_heal_when_stamped_at_head_but_column_missing(self, tmp_path):
        """Already-affected user: stamped-at-head with baseline schema must self-heal."""
        db_file = tmp_path / "stamped_head.db"
        _build_stamped_at_head_missing_columns(db_file)

        engine = _make_engine(db_file)
        try:
            # Precondition: version is at head, but the canary column is absent.
            assert _alembic_version(engine) == database.get_alembic_head_revision()
            assert "match_scope_target_group" not in _table_columns(engine, "auto_creation_rules")

            database._bootstrap_alembic(engine)

            assert "match_scope_target_group" in _table_columns(engine, "auto_creation_rules"), (
                "Self-heal did not recover the missing canary column"
            )
            assert "idx_journal_batch_id" in _table_indexes(engine, "journal_entries"), (
                "Self-heal did not recover the missing canary index"
            )
            assert _alembic_version(engine) == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_bootstrap_fresh_install_creates_full_schema(self, tmp_path):
        """Empty DB: bootstrap must produce the full head schema."""
        db_file = tmp_path / "fresh.db"
        engine = _make_engine(db_file)
        try:
            database._bootstrap_alembic(engine)

            head = database.get_alembic_head_revision()
            assert _alembic_version(engine) == head
            # Spot-check a baseline-era column plus both post-baseline canaries.
            assert "name" in _table_columns(engine, "auto_creation_rules")
            assert "match_scope_target_group" in _table_columns(engine, "auto_creation_rules")
            assert "idx_journal_batch_id" in _table_indexes(engine, "journal_entries")
        finally:
            engine.dispose()

    def test_bootstrap_already_at_head_is_idempotent(self, tmp_path):
        """A healthy at-head DB must round-trip through bootstrap unchanged."""
        from alembic import command

        db_file = tmp_path / "at_head.db"
        cfg = _alembic_config(db_file)
        command.upgrade(cfg, "head")

        engine = _make_engine(db_file)
        try:
            head = database.get_alembic_head_revision()
            assert _alembic_version(engine) == head

            database._bootstrap_alembic(engine)

            assert _alembic_version(engine) == head
            assert "match_scope_target_group" in _table_columns(engine, "auto_creation_rules")
            assert "idx_journal_batch_id" in _table_indexes(engine, "journal_entries")
        finally:
            engine.dispose()

    def test_bootstrap_self_heal_raises_if_canary_still_missing_after_recovery(self, tmp_path):
        """If self-heal cannot restore the canaries, bootstrap must raise.

        Simulate a pathological case where ``command.upgrade`` is wedged
        (e.g. mounted-read-only versions dir, broken migration). The canary
        check after the recovery attempt must fail loudly rather than let
        the app start with an inconsistent schema.
        """
        db_file = tmp_path / "broken.db"
        _build_stamped_at_head_missing_columns(db_file)

        engine = _make_engine(db_file)
        try:
            # Make ``command.upgrade`` a no-op so the self-heal recovery
            # cannot actually advance the schema.
            with patch("alembic.command.upgrade", return_value=None):
                with pytest.raises(RuntimeError, match="self-heal failed"):
                    database._bootstrap_alembic(engine)
        finally:
            engine.dispose()


class TestInitDbLoudFailOnBootstrap:
    """``init_db`` must not silently swallow alembic bootstrap failures (bd-zaaey).

    The original ``init_db`` wrapped ``_bootstrap_alembic`` in a bare
    ``try/except Exception`` and logged a "falling back to create_all()"
    message before continuing. That fallback path is the disease vector that
    let a user's container run for days with a half-applied schema and a
    flood of ``session_telemetry write failed: no column named stream_id``
    WARN logs: ``create_all()`` is a no-op for an existing table, so a
    partially-upgraded ``session_telemetry`` stayed broken forever.

    The contract these tests pin: any failure inside ``_bootstrap_alembic``
    propagates out of ``init_db`` so startup fails loud (the operator sees
    the boot failure, the symptom is not silently ongoing log noise).
    """

    def test_init_db_raises_when_bootstrap_alembic_raises(self, tmp_path, monkeypatch):
        """A raise inside ``_bootstrap_alembic`` must propagate, not be swallowed."""
        # Redirect the journal DB to a tmp path so we don't touch the real one.
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "journal.db")
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_SessionLocal", None)

        def boom(_engine):
            raise RuntimeError("simulated alembic upgrade failure")

        with patch.object(database, "_bootstrap_alembic", side_effect=boom):
            with pytest.raises(RuntimeError, match="simulated alembic upgrade failure"):
                database.init_db()


class TestWalCheckpointTruncate:
    """Coverage for ``database._wal_checkpoint_truncate`` (bd-ej995).

    The startup WAL checkpoint protects long-running installs from the
    GH #274 disease vector: a bloated ``journal.db-wal`` (reporter saw
    1.4 GB+) stretches the v0.16.0 ``normalize_names`` migration past
    Docker's health-check ``start_period``, the container is marked
    unhealthy, and ``ecm-mcp`` (which gates on ``service_healthy``)
    refuses to start. Truncating the WAL at startup — before bootstrap
    reads or migrations write — keeps the migration timeline running
    against a clean baseline.

    These tests exercise the helper on a real file-backed SQLite engine
    (not just mocks) so the truncate is genuinely observable on disk —
    that's the contract operators care about. Mock-only coverage would
    have proven the SQL was issued without proving SQLite actually
    truncated the WAL file.
    """

    def _build_engine_with_dirty_wal(self, tmp_path):
        """Materialise a SQLite DB with an uncheckpointed WAL.

        Strategy: use raw ``sqlite3`` to enable WAL, write rows, and close
        the connection WITHOUT a checkpoint. We bypass SQLAlchemy + the
        application's PRAGMA listener because the listener auto-enables
        WAL mode AND because SQLAlchemy's engine.dispose() can trigger
        an implicit checkpoint that would defeat the fixture.

        We also hold a second sqlite3 connection open with an active
        read transaction while issuing writes — SQLite's auto-checkpoint
        will NOT truncate the WAL while a reader is active, so the WAL
        is guaranteed to persist past the writes. (This mirrors the
        GH #274 disease vector: a long-lived reader has been pinning
        the WAL on production installs.)

        Returns the production-facing engine plus the WAL path and the
        size we observed pre-truncate.
        """
        import sqlite3

        db_file = tmp_path / "journal.db"
        wal_file = tmp_path / "journal.db-wal"

        # Reader connection: opened with a deferred BEGIN that we promote
        # to a real read transaction by issuing a SELECT. This holds the
        # read lock so the writer's auto-checkpoint cannot truncate.
        # Wrapped in an outer try so reader.close() runs even if the
        # writer block raises (the inner finally would otherwise close
        # writer-only and leak reader until GC).
        reader = sqlite3.connect(str(db_file))
        try:
            # Writer connection: enables WAL and writes the rows. We
            # explicitly disable auto-checkpoint so even if the reader is
            # released, the WAL stays dirty for our assertion.
            writer = sqlite3.connect(str(db_file))
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload TEXT)")
                writer.commit()

                # Promote the reader to an active read transaction now that
                # the table exists — this is what pins the WAL.
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM t").fetchall()

                # ~50 KB of writes — large enough to push pages into the WAL.
                writer.executemany(
                    "INSERT INTO t (id, payload) VALUES (?, ?)",
                    [(i, "x" * 200) for i in range(250)],
                )
                writer.commit()
            finally:
                # Close writer FIRST while reader is still pinning the
                # WAL — otherwise SQLite triggers an implicit checkpoint
                # on the last-connection-close and our "dirty WAL" goes
                # away before the sanity check. Reader closes in the
                # outer finally below.
                writer.close()

            # Sanity: the WAL file should exist and be non-empty BEFORE the
            # truncate. If this assertion fails, the test fixture is broken
            # (likely SQLite version differences) and we'd be testing nothing.
            assert wal_file.exists(), "fixture failed to produce a WAL file"
            wal_size_before = wal_file.stat().st_size
            assert wal_size_before > 0, (
                f"fixture WAL is empty ({wal_size_before} bytes) — checkpoint already ran"
            )

            # Release the reader now — the WAL is on disk and the production
            # engine that follows will own the connection that runs the
            # checkpoint helper.
            reader.execute("COMMIT")
        finally:
            # Always close the reader, even if the writer block raised
            # — prevents the leak the inner-finally-only version had.
            reader.close()

        # Production-facing engine: this is the one the helper runs
        # against, matching the production posture where init_db creates
        # a fresh engine. NullPool avoids the StaticPool implicit
        # checkpoint hazard noted above.
        from sqlalchemy.pool import NullPool
        production_engine = create_engine(
            f"sqlite:///{db_file}",
            connect_args={"check_same_thread": False},
            poolclass=NullPool,
        )
        return production_engine, wal_file, wal_size_before

    def test_truncate_reduces_dirty_wal_to_zero_bytes(self, tmp_path, monkeypatch):
        """The whole point of the helper: a dirty WAL becomes a zero-byte WAL."""
        # Redirect JOURNAL_DB_FILE so the helper's size-logging stat() hits
        # our tmp WAL, not the real one. The truncate itself runs through
        # the engine and is independent of this path.
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "journal.db")

        engine, wal_file, size_before = self._build_engine_with_dirty_wal(tmp_path)
        try:
            database._wal_checkpoint_truncate(engine)

            # Contract: after PRAGMA wal_checkpoint(TRUNCATE), the WAL
            # file shrinks to zero bytes. (The file itself may persist as
            # an empty placeholder — that's SQLite's normal behavior and
            # what we want; we're testing truncation, not deletion.)
            size_after = wal_file.stat().st_size if wal_file.exists() else 0
            assert size_after == 0, (
                f"WAL not truncated: before={size_before} after={size_after}"
            )
        finally:
            engine.dispose()

    def test_truncate_is_safe_when_no_wal_file_exists(self, tmp_path, monkeypatch):
        """Fresh installs have no WAL file yet — helper must not raise."""
        # Use a db file path that does not exist. SQLAlchemy will create
        # the DB on first connect; the WAL file will not exist until a
        # write happens in WAL mode. Calling the helper on this empty
        # state must succeed silently.
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "fresh.db")

        engine = create_engine(
            f"sqlite:///{tmp_path}/fresh.db",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        try:
            # Must not raise.
            database._wal_checkpoint_truncate(engine)
        finally:
            engine.dispose()

    def test_truncate_failure_is_non_fatal(self, tmp_path, monkeypatch, caplog):
        """A raise inside the engine.connect() block must be swallowed as WARN.

        The startup path must continue even if the optimization can't
        run (e.g. read-only filesystem, disk full). Matches the
        backup.py pattern of WARN-and-continue.
        """
        import logging
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "journal.db")

        broken_engine = type("BrokenEngine", (), {})()
        def _boom():
            raise RuntimeError("simulated WAL checkpoint failure")
        broken_engine.connect = _boom

        with caplog.at_level(logging.WARNING, logger=database.logger.name):
            # Must not raise.
            database._wal_checkpoint_truncate(broken_engine)

        # The failure must be loud enough that an operator can see it
        # in their logs — the WARN is the only signal that the
        # optimization didn't run.
        assert any(
            "WAL checkpoint failed" in record.message
            for record in caplog.records
        ), "expected a WARN log naming the WAL checkpoint failure"

    def test_busy_checkpoint_logs_warning_not_info(self, tmp_path, monkeypatch, caplog):
        """When PRAGMA returns ``busy=1`` the checkpoint was incomplete.

        The PRAGMA wal_checkpoint(TRUNCATE) call returns ``(busy, log,
        checkpointed)``. ``busy=1`` means SQLite could not acquire the
        exclusive WAL lock (some other connection is still holding a
        reader open) and the WAL was NOT fully truncated. That's the
        GH #274 disease vector — a pinned reader leaves the WAL bloated
        even though the PRAGMA "ran". The helper MUST surface that as
        WARN so the operator can investigate; an INFO log would let the
        same pathology that motivated bd-ej995 hide in the noise.
        """
        import logging
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "journal.db")

        # Mock the engine.connect() context manager and its execute(...)
        # so the PRAGMA returns (1, 0, 0) — busy. We use MagicMock for
        # the context-manager protocol; the .fetchone() call is what the
        # production code reads.
        from unittest.mock import MagicMock
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchone.return_value = (1, 0, 0)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with caplog.at_level(logging.INFO, logger=database.logger.name):
            database._wal_checkpoint_truncate(mock_engine)

        # The "incomplete" / "busy" signal must show up at WARNING level
        # — INFO would let the pinned-reader pathology hide.
        warn_records = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "incomplete" in r.message
        ]
        assert warn_records, (
            "expected a WARN log naming the incomplete WAL checkpoint; "
            f"got records: {[(r.levelname, r.message) for r in caplog.records]}"
        )
        # And explicitly: it must NOT have been logged as INFO.
        info_busy_records = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "WAL checkpoint" in r.message
        ]
        assert not info_busy_records, (
            "busy checkpoint must NOT log at INFO — that would hide the bloat: "
            f"got {[r.message for r in info_busy_records]}"
        )

    def test_init_db_invokes_wal_checkpoint_before_bootstrap(self, tmp_path, monkeypatch):
        """Ordering contract: WAL checkpoint runs BEFORE _bootstrap_alembic.

        If this ordering ever regresses, a bloated WAL would still be in
        place when migrations start running — defeating the entire fix.
        Captures the call order via a side-effect list so a future
        refactor cannot silently invert it.
        """
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", tmp_path / "journal.db")
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_SessionLocal", None)

        call_order: list[str] = []

        def fake_wal(_engine):
            call_order.append("wal_checkpoint")

        def fake_bootstrap(_engine):
            call_order.append("bootstrap_alembic")

        def fake_parity(_engine):
            call_order.append("parity_check")

        with patch.object(database, "_wal_checkpoint_truncate", side_effect=fake_wal), \
             patch.object(database, "_bootstrap_alembic", side_effect=fake_bootstrap), \
             patch.object(database, "_assert_schema_matches_models", side_effect=fake_parity), \
             patch.object(database, "_run_migrations"), \
             patch.object(database, "_create_demo_normalization_rules"), \
             patch.object(database, "_perform_maintenance"):
            database.init_db()

        # The WAL checkpoint must be the first of the three startup steps
        # — anything else means a bloated WAL is in play during bootstrap.
        assert call_order[:3] == [
            "wal_checkpoint",
            "bootstrap_alembic",
            "parity_check",
        ], f"startup ordering regressed: {call_order}"


class TestModelSchemaParityCheck:
    """Post-bootstrap parity check: every SQLAlchemy model column must exist
    in the live DB (bd-zaaey).

    The original ``_BOOTSTRAP_CANARIES`` list covered migrations 0002 and
    0004 only. A user whose ``alembic_version`` is stamped beyond the
    canaries but whose physical schema is missing later-migration columns
    (e.g. ``session_telemetry.stream_id`` from migration 0010) would pass
    the canary check and silently run with a broken schema. This durable
    parity check replaces the canary's hand-curated list with an
    automatically-derived diff between ``Base.metadata`` and the live DB —
    so any future migration's columns are covered without extending a
    canary list per release.

    Contract: ``_assert_schema_matches_models`` raises ``RuntimeError`` with
    a message naming the missing ``table.column`` if a model-declared
    column is absent from the live DB. Tables that exist in models but not
    in the DB are not the parity check's concern (``create_all`` covers
    that — see ``init_db``'s ordering); only missing **columns on existing
    tables** are flagged, because those are the columns that ``ALTER TABLE``
    migrations are supposed to add and that ``create_all`` cannot add.
    """

    def test_parity_check_passes_at_head(self, tmp_path):
        """A fully-migrated DB must pass the parity check without raising."""
        from alembic import command

        db_file = tmp_path / "at_head.db"
        cfg = _alembic_config(db_file)
        command.upgrade(cfg, "head")

        engine = _make_engine(db_file)
        try:
            # Must not raise.
            database._assert_schema_matches_models(engine)
        finally:
            engine.dispose()

    def test_parity_check_raises_on_missing_column(self, tmp_path):
        """A column dropped from the live DB (simulating an unapplied migration)
        must trigger the parity check to raise."""
        from alembic import command

        db_file = tmp_path / "missing_col.db"
        cfg = _alembic_config(db_file)
        command.upgrade(cfg, "head")

        engine = _make_engine(db_file)
        try:
            # Drop the ``stream_id`` column from ``session_telemetry`` to
            # simulate a user whose schema lags behind the model (e.g.
            # migration 0010 was skipped, the bd-zaaey symptom). SQLite has no
            # native ``DROP COLUMN`` in older versions; the rebuild dance is:
            # 1. DROP VIEW that references the table (else the RENAME fails
            #    with "error in view: no such table" — same constraint that
            #    forced migration 0010 to drop/recreate channel_watch_stats_v).
            # 2. CREATE TABLE replacement WITHOUT the dropped columns
            # 3. INSERT SELECT
            # 4. DROP original
            # 5. RENAME replacement → original
            with engine.begin() as conn:
                conn.execute(text("DROP VIEW IF EXISTS channel_watch_stats_v"))
                conn.execute(text(
                    "CREATE TABLE session_telemetry_rebuild ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "session_id TEXT NOT NULL, "
                    "observed_at INTEGER NOT NULL, "
                    "user_id INTEGER, "
                    "provider_id INTEGER, "
                    "channel_id VARCHAR(64) NOT NULL, "
                    "bytes_delta BIGINT NOT NULL, "
                    "buffer_event_count INTEGER NOT NULL DEFAULT 0, "
                    "poll_interval_ms INTEGER NOT NULL, "
                    "CONSTRAINT ck_session_telemetry_bytes_delta_non_negative CHECK (bytes_delta >= 0)"
                    ")"
                ))
                conn.execute(text(
                    "INSERT INTO session_telemetry_rebuild "
                    "(id, session_id, observed_at, user_id, provider_id, channel_id, "
                    " bytes_delta, buffer_event_count, poll_interval_ms) "
                    "SELECT id, session_id, observed_at, user_id, provider_id, channel_id, "
                    " bytes_delta, buffer_event_count, poll_interval_ms FROM session_telemetry"
                ))
                conn.execute(text("DROP TABLE session_telemetry"))
                conn.execute(text("ALTER TABLE session_telemetry_rebuild RENAME TO session_telemetry"))

            with pytest.raises(RuntimeError, match="schema drift") as exc_info:
                database._assert_schema_matches_models(engine)

            # Error message must name the offending column so the operator
            # can act without re-running pytest.
            assert "session_telemetry.stream_id" in str(exc_info.value), str(exc_info.value)
        finally:
            engine.dispose()


class TestSchemaChecksFoldTableNameCase:
    """SQLite table names are case-insensitive, so the schema checks must be too.

    A journal.db can name a table ``JOURNAL_ENTRIES``; SQLite resolves
    ``journal_entries`` to it, and ``create_all`` sees it as present. A check
    that compares names exactly reads the same table as absent and skips it
    (security review on bead enhancedchannelmanager-lqfds.1).
    """

    def _upper_case_journal_without_batch_index(self, engine):
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS idx_journal_batch_id"))
            conn.execute(text("ALTER TABLE journal_entries RENAME TO JOURNAL_ENTRIES_TMP"))
            conn.execute(text("ALTER TABLE JOURNAL_ENTRIES_TMP RENAME TO JOURNAL_ENTRIES"))

    def test_canary_on_an_upper_case_table_is_still_checked(self, tmp_path):
        from alembic import command

        db_file = tmp_path / "upper_journal.db"
        command.upgrade(_alembic_config(db_file), "head")
        engine = _make_engine(db_file)
        try:
            self._upper_case_journal_without_batch_index(engine)
            missing = database._missing_canaries(engine)
        finally:
            engine.dispose()

        assert [c["name"] for c in missing] == ["idx_journal_batch_id"]

    def test_parity_check_reads_columns_of_an_upper_case_table(self, tmp_path):
        from alembic import command

        db_file = tmp_path / "upper_parity.db"
        command.upgrade(_alembic_config(db_file), "head")
        engine = _make_engine(db_file)
        try:
            with engine.begin() as conn:
                conn.execute(text("DROP INDEX IF EXISTS idx_journal_batch_id"))
                conn.execute(text("ALTER TABLE journal_entries DROP COLUMN batch_id"))
                conn.execute(text("ALTER TABLE journal_entries RENAME TO JOURNAL_ENTRIES_TMP"))
                conn.execute(text("ALTER TABLE JOURNAL_ENTRIES_TMP RENAME TO JOURNAL_ENTRIES"))
            with pytest.raises(RuntimeError, match=r"journal_entries\.batch_id"):
                database._assert_schema_matches_models(engine)
        finally:
            engine.dispose()


KELVIN_SIGN = "K"

_NAME_COMPARISON = re.compile(
    r"\bname\s*(?:==|=|!=|<>|\bIN\b)\s*"
    r"(?:'[^']*'|\"[^\"]*\"|:\w+|\?|\{[^}]*\}|\([^)]*\))"
    r"(?!\s*COLLATE\s+NOCASE)",
    re.IGNORECASE,
)


def _exact_case_sqlite_master_probes(source: str) -> list[str]:
    """``sqlite_master`` queries in ``source`` that compare ``name`` exactly.

    Reads every string literal that mentions ``sqlite_master`` (adjacent
    literals are one constant in the AST; an f-string is joined from its
    literal parts, each placeholder read as ``{x}``) and returns each
    ``name =``, ``==``, ``!=``, ``<>`` or ``IN (...)`` comparison that is not
    followed by ``COLLATE NOCASE``. The right-hand side can be any quoted
    literal, a bound parameter (``:x`` or ``?``), an f-string placeholder or a
    parenthesised list. ``LIKE`` is not flagged: SQLite's LIKE already folds
    ASCII case.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            literal = "".join(
                part.value if isinstance(part, ast.Constant) else "{x}"
                for part in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            literal = node.value
        else:
            continue
        if "sqlite_master" in literal:
            found.extend(m.group(0) for m in _NAME_COMPARISON.finditer(literal))
    return found


def _rename_table(conn, old: str, new: str) -> None:
    """Rename through a temporary name: SQLite refuses a case-only rename."""
    conn.execute(text(f'ALTER TABLE "{old}" RENAME TO "{old}_case_tmp"'))
    conn.execute(text(f'ALTER TABLE "{old}_case_tmp" RENAME TO "{new}"'))


def _rename_column(conn, table: str, old: str, new: str) -> None:
    conn.execute(text(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "{old}_case_tmp"'))
    conn.execute(text(f'ALTER TABLE "{table}" RENAME COLUMN "{old}_case_tmp" TO "{new}"'))


class TestSchemaChecksFoldNameCaseLikeSqlite:
    """Every schema check folds names the way SQLite does: ASCII letters only.

    Bead enhancedchannelmanager-lqfds.3. SQLite resolves table, column and
    index names case-insensitively, so ``BATCH_ID`` is ``batch_id``. It folds
    only A-Z, though: a name spelled with the Kelvin sign (U+212A) is a
    different table to SQLite, while Python's ``str.lower`` turns it into a
    plain ``k``. The checks must agree with SQLite in both directions.
    """

    def _head_db(self, tmp_path, name: str):
        from alembic import command

        db_file = tmp_path / name
        command.upgrade(_alembic_config(db_file), "head")
        return _make_engine(db_file)

    # --- _assert_schema_matches_models: column names ----------------------

    def test_parity_check_accepts_an_upper_case_column(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_column_parity.db")
        try:
            with engine.begin() as conn:
                _rename_column(conn, "journal_entries", "batch_id", "BATCH_ID")
            database._assert_schema_matches_models(engine)
        finally:
            engine.dispose()

    def test_parity_check_does_not_take_a_kelvin_sign_table_for_the_model_table(
        self, tmp_path,
    ):
        """A ``tasK_schedules`` (Kelvin sign) table must not stand in for task_schedules.

        The real task_schedules is missing its timezone column. If the check folded with
        ``str.lower`` it would read the Kelvin-sign table's columns instead
        and miss the drift.
        """
        engine = self._head_db(tmp_path, "kelvin_parity.db")
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f'CREATE TABLE "tas{KELVIN_SIGN}_schedules" AS '
                    "SELECT * FROM task_schedules WHERE 0"
                ))
                conn.execute(text("ALTER TABLE task_schedules DROP COLUMN timezone"))
            with pytest.raises(RuntimeError, match=r"task_schedules\.timezone"):
                database._assert_schema_matches_models(engine)
        finally:
            engine.dispose()

    # --- _schema_matches_head: table and column names ---------------------

    def test_schema_matches_head_at_head(self, tmp_path):
        engine = self._head_db(tmp_path, "plain_head.db")
        try:
            assert database._schema_matches_head(engine) is True
        finally:
            engine.dispose()

    def test_schema_matches_head_accepts_an_upper_case_table(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_table_head.db")
        try:
            with engine.begin() as conn:
                _rename_table(conn, "journal_entries", "JOURNAL_ENTRIES")
            assert database._schema_matches_head(engine) is True
        finally:
            engine.dispose()

    def test_schema_matches_head_accepts_an_upper_case_column(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_column_head.db")
        try:
            with engine.begin() as conn:
                _rename_column(conn, "journal_entries", "batch_id", "BATCH_ID")
            assert database._schema_matches_head(engine) is True
        finally:
            engine.dispose()

    def test_schema_matches_head_still_sees_a_missing_column_on_an_upper_case_table(
        self, tmp_path,
    ):
        """Folding must not turn a real gap into a match (no wrong stamp-forward)."""
        engine = self._head_db(tmp_path, "upper_table_gap.db")
        try:
            with engine.begin() as conn:
                conn.execute(text("DROP INDEX IF EXISTS idx_journal_batch_id"))
                conn.execute(text("ALTER TABLE journal_entries DROP COLUMN batch_id"))
                _rename_table(conn, "journal_entries", "JOURNAL_ENTRIES")
            assert database._schema_matches_head(engine) is False
        finally:
            engine.dispose()

    def test_schema_matches_head_rejects_a_kelvin_sign_stand_in_table(self, tmp_path):
        """SQLite reads ``tasK_schedules`` (Kelvin sign) as a different table.

        With task_schedules itself gone, the live schema does not cover the
        model, so the stamp-forward shortcut must not fire.
        """
        engine = self._head_db(tmp_path, "kelvin_head.db")
        try:
            with engine.begin() as conn:
                _rename_table(conn, "task_schedules", f"tas{KELVIN_SIGN}_schedules")
            assert database._schema_matches_head(engine) is False
        finally:
            engine.dispose()

    # --- _missing_canaries: column and index names ------------------------

    def test_upper_case_canary_column_is_not_missing(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_canary_column.db")
        try:
            with engine.begin() as conn:
                _rename_column(
                    conn, "auto_creation_rules",
                    "match_scope_target_group", "MATCH_SCOPE_TARGET_GROUP",
                )
            assert database._missing_canaries(engine) == []
        finally:
            engine.dispose()

    def test_upper_case_canary_index_is_not_missing(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_canary_index.db")
        try:
            with engine.begin() as conn:
                conn.execute(text("DROP INDEX idx_journal_batch_id"))
                conn.execute(text(
                    "CREATE INDEX IDX_JOURNAL_BATCH_ID ON journal_entries (batch_id)"
                ))
            assert database._missing_canaries(engine) == []
        finally:
            engine.dispose()

    # --- _selected_outcomes_shape_error -----------------------------------

    def test_shape_check_reads_an_upper_case_table_and_column(self, tmp_path):
        engine = _make_engine(tmp_path / "upper_shape.db")
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "CREATE TABLE AUTO_CREATION_EXECUTIONS "
                    "(id INTEGER PRIMARY KEY, SELECTED_RULE_OUTCOMES INTEGER NOT NULL)"
                ))
            error = database._selected_outcomes_shape_error(engine)
        finally:
            engine.dispose()
        assert error is not None
        assert "expected nullable TEXT" in error

    # --- _bootstrap_alembic: the alembic_version probe --------------------

    def test_bootstrap_sees_an_upper_case_alembic_version_table(self, tmp_path, caplog):
        """ALEMBIC_VERSION is alembic_version: not a pre-Alembic install."""
        engine = self._head_db(tmp_path, "upper_alembic_version.db")
        head = database.get_alembic_head_revision()
        try:
            with engine.begin() as conn:
                _rename_table(conn, "alembic_version", "ALEMBIC_VERSION")
            with caplog.at_level("INFO", logger="database"):
                database._bootstrap_alembic(engine)
            assert "Pre-Alembic install detected" not in caplog.text
            assert _alembic_version(engine) == head
        finally:
            engine.dispose()

    # --- _heal_stamped_past_drops -----------------------------------------

    def test_heal_finds_an_upper_case_leftover_table(self, tmp_path):
        """A stamped-past LOOKUP_TABLES is lookup_tables and must be healed."""
        from alembic import command
        from alembic.script import ScriptDirectory

        db_file = tmp_path / "upper_heal.db"
        cfg = _alembic_config(db_file)
        command.upgrade(cfg, "0040")
        engine = _make_engine(db_file)
        try:
            with engine.begin() as conn:
                _rename_table(conn, "lookup_tables", "LOOKUP_TABLES")
            command.stamp(cfg, "0041")
            database._heal_stamped_past_drops(
                cfg, command, ScriptDirectory.from_config(cfg), engine, "0041",
            )
            with engine.connect() as conn:
                names = {
                    row[0].lower() for row in conn.execute(text(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ))
                }
            assert "lookup_tables" not in names
            assert _alembic_version(engine) == "0041"
        finally:
            engine.dispose()


class TestRunMigrationsFoldNameCaseLikeSqlite:
    """The ``_run_migrations`` helpers resolve names the way SQLite does.

    Bead enhancedchannelmanager-lqfds.6. ``_run_migrations`` runs on every
    ``init_db``: every boot, every legacy restore and first-run restore. Its
    helpers probed ``sqlite_master`` with ``name='x'`` (BINARY collation) and
    compared ``PRAGMA table_info`` names exactly, so a table or column whose
    name differs only in ASCII case read as absent. Depending on the helper
    that crashed the boot (an ``ADD COLUMN`` of a column that exists), or
    silently skipped a one-shot data pass (a journal credential scrub, the
    auto-creation disable), or dropped the purge exemption for runs whose
    rollback is incomplete.
    """

    def _head_db(self, tmp_path, name: str):
        from alembic import command

        db_file = tmp_path / name
        command.upgrade(_alembic_config(db_file), "head")
        return _make_engine(db_file)

    def test_upper_case_model_column_does_not_crash_the_migrations(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_stream_stats.db")
        try:
            with engine.begin() as conn:
                _rename_column(conn, "stream_stats", "video_bitrate", "VIDEO_BITRATE")
            database._run_migrations(engine)
            assert "VIDEO_BITRATE" in _table_columns(engine, "stream_stats")
            assert "video_bitrate" not in _table_columns(engine, "stream_stats")
        finally:
            engine.dispose()

    def test_upper_case_alert_methods_table_does_not_crash_the_migrations(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_alert_methods.db")
        try:
            with engine.begin() as conn:
                _rename_table(conn, "alert_methods", "ALERT_METHODS")
            database._run_migrations(engine)
        finally:
            engine.dispose()

    def test_every_table_and_column_upper_case_still_migrates(self, tmp_path):
        """Sweep: no helper may treat an ASCII-case variant as absent."""
        engine = self._head_db(tmp_path, "all_upper.db")
        try:
            with engine.begin() as conn:
                # Views pin column names and are not what this sweep is about.
                for (view,) in conn.execute(text(
                    "SELECT name FROM sqlite_master WHERE type='view'"
                )).fetchall():
                    conn.execute(text(f'DROP VIEW "{view}"'))
                tables = [
                    row[0] for row in conn.execute(text(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    ))
                ]
                for table in tables:
                    for column in [r[1] for r in conn.execute(text(f'PRAGMA table_info("{table}")'))]:
                        _rename_column(conn, table, column, column.upper())
                    _rename_table(conn, table, table.upper())
            database._run_migrations(engine)
        finally:
            engine.dispose()

    def test_journal_credential_scrub_runs_on_an_upper_case_table(self, tmp_path):
        secret = "lqfds6-fixture-not-a-real-password"
        engine = self._head_db(tmp_path, "upper_journal_scrub.db")
        try:
            with engine.begin() as conn:
                import models

                conn.execute(models.JournalEntry.__table__.insert().values(
                    category="m3u", action_type="update", entity_name="Provider A",
                    description="Updated account",
                    after_value='{"password": "%s"}' % secret,
                ))
                _rename_table(conn, "journal_entries", "JOURNAL_ENTRIES")
            with engine.connect() as conn:
                database._migrate_scrub_journal_credential_values(conn)
                stored = conn.execute(text("SELECT after_value FROM journal_entries")).scalar()
                marked = conn.execute(text(
                    "SELECT 1 FROM ecm_oneshot_migrations WHERE name=:n"
                ), {"n": database._SCRUB_JOURNAL_CREDENTIALS_MARKER}).fetchone()
            assert secret not in stored
            assert marked is not None
        finally:
            engine.dispose()

    def test_auto_creation_disable_runs_on_an_upper_case_table(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_scheduled_tasks.db")
        try:
            with engine.begin() as conn:
                import models

                conn.execute(models.ScheduledTask.__table__.insert().values(
                    task_id="auto_creation", task_name="Auto-Creation", enabled=True,
                ))
                _rename_table(conn, "scheduled_tasks", "SCHEDULED_TASKS")
            with engine.connect() as conn:
                database._migrate_disable_auto_creation_schedule(conn)
                enabled = conn.execute(text(
                    "SELECT enabled FROM scheduled_tasks WHERE task_id='auto_creation'"
                )).scalar()
            assert enabled == 0
        finally:
            engine.dispose()

    def test_rollback_incomplete_flag_is_read_from_an_upper_case_column(self, tmp_path):
        engine = self._head_db(tmp_path, "upper_rollback_flag.db")
        try:
            with engine.begin() as conn:
                _rename_column(
                    conn, "auto_creation_executions",
                    "rollback_incomplete", "ROLLBACK_INCOMPLETE",
                )
            with engine.connect() as conn:
                # The column is read, so the query runs (and finds no rows);
                # an exact-match miss returns [] without querying at all.
                with patch.object(conn, "execute", wraps=conn.execute) as spy:
                    assert database._rollback_incomplete_execution_ids(conn) == []
                assert any(
                    "rollback_incomplete" in str(call.args[0]).lower()
                    and "select" in str(call.args[0]).lower()
                    for call in spy.call_args_list
                )
        finally:
            engine.dispose()

    # --- Over-match guard: ASCII only, never Python's str.lower ------------

    def test_table_probe_does_not_take_a_kelvin_sign_table(self, tmp_path):
        """``scheduled_tas<U+212A>s`` is not scheduled_tasks to SQLite.

        The probe must report the table absent and defer (no marker). A
        ``str.lower`` fold would call it present and run an UPDATE against a
        table SQLite cannot find.
        """
        engine = self._head_db(tmp_path, "kelvin_probe.db")
        try:
            with engine.begin() as conn:
                _rename_table(conn, "scheduled_tasks", f"scheduled_tas{KELVIN_SIGN}s")
            with engine.connect() as conn:
                database._migrate_disable_auto_creation_schedule(conn)
                marked = conn.execute(text(
                    "SELECT 1 FROM ecm_oneshot_migrations "
                    "WHERE name='disable_auto_creation_schedule_i2xad'"
                )).fetchone()
            assert marked is None
        finally:
            engine.dispose()

    def test_column_names_do_not_fold_a_kelvin_sign_column(self, tmp_path):
        engine = _make_engine(tmp_path / "kelvin_column.db")
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f'CREATE TABLE t (id INTEGER, "PAR{KELVIN_SIGN}" INTEGER, MARK INTEGER)'
                ))
            with engine.connect() as conn:
                names = database._sqlite_column_names(conn, "t")
            assert "mark" in names
            assert "park" not in names
        finally:
            engine.dispose()

    def test_no_exact_case_sqlite_master_probe_is_left(self):
        """Every ``sqlite_master`` name probe in database.py folds ASCII case."""
        assert _exact_case_sqlite_master_probes(Path(database.__file__).read_text()) == []

    def test_the_probe_scan_catches_every_comparison_shape(self):
        """The scan above must see every shape a probe can take (lqfds.6 review).

        Names with digits (``m3u_snapshots``), ``IN (...)`` lists, ``!=``,
        any bound parameter and f-string placeholders, in one literal or
        split across adjacent literals.
        """
        planted = """
a = text("SELECT name FROM sqlite_master WHERE type='table' AND name='m3u_snapshots'")
b = text("SELECT name FROM sqlite_master WHERE type='table' "
         "AND name = 'm3u_digest_settings'")
c = text("SELECT name FROM sqlite_master WHERE name IN ('users', 'user_identities')")
d = text("SELECT name FROM sqlite_master WHERE type='table' AND name=:table")
e = text("SELECT name FROM sqlite_master WHERE type='table' AND name = ?")
f = text("SELECT name FROM sqlite_master WHERE type='table' AND name != 'alembic_version'")
g = text(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
"""
        assert len(_exact_case_sqlite_master_probes(planted)) == 7

        folded = """
a = text("SELECT name FROM sqlite_master WHERE type='table' AND name = 'm3u_snapshots' COLLATE NOCASE")
b = text("SELECT name FROM sqlite_master WHERE name IN ('a', 'b') COLLATE NOCASE")
c = text("SELECT name FROM sqlite_master WHERE type='table' AND name = :n COLLATE NOCASE")
d = text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
e = text("SELECT name FROM sqlite_master WHERE type='view'")
"""
        assert _exact_case_sqlite_master_probes(folded) == []

    def test_init_db_stops_at_schema_drift_before_run_migrations(
        self, tmp_path, monkeypatch,
    ):
        """Behavioural pin for the removal (lqfds.6 review).

        The source-order test below would still pass if the parity check were
        wrapped in ``if flag:`` or a swallowing ``try/except``. This one runs
        the real ``init_db`` on a database missing a model column: it must
        raise schema drift, and ``_run_migrations`` must never be called.
        """
        from unittest.mock import MagicMock

        from alembic import command

        db_file = tmp_path / "journal.db"
        command.upgrade(_alembic_config(db_file), "head")
        engine = _make_engine(db_file)
        try:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE task_schedules DROP COLUMN timezone"))
        finally:
            engine.dispose()

        monkeypatch.setattr(database, "JOURNAL_DB_FILE", db_file)
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_SessionLocal", None)
        run_migrations = MagicMock()
        monkeypatch.setattr(database, "_run_migrations", run_migrations)
        try:
            with pytest.raises(RuntimeError, match=r"schema drift detected.*task_schedules\.timezone"):
                database.init_db()
        finally:
            if database._engine is not None:
                database._engine.dispose()
        run_migrations.assert_not_called()

    def test_run_migrations_runs_only_after_create_all_and_the_parity_check(self):
        """Why the model-column ADD helpers could be removed (bead lqfds.6).

        ``init_db`` must stay the only caller, and must create missing model
        tables and assert every model column BEFORE ``_run_migrations``.
        Reordering these would bring back the need for those helpers.
        """
        import inspect as pyinspect

        backend = Path(database.__file__).parent
        callers = [
            str(path.relative_to(backend))
            for path in backend.rglob("*.py")
            if "tests" not in path.relative_to(backend).parts
            and re.search(r"(?<!def )\b_run_migrations\(", path.read_text())
        ]
        assert callers == ["database.py"]

        init_source = pyinspect.getsource(database.init_db)
        create_all = init_source.index("Base.metadata.create_all(")
        parity = init_source.index("_assert_schema_matches_models(_engine)")
        migrations = init_source.index("_run_migrations(_engine)")
        assert create_all < parity < migrations
        assert len(re.findall(r"(?<!def )\b_run_migrations\(", Path(database.__file__).read_text())) == 1
