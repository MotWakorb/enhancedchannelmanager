"""bead enhancedchannelmanager-lqfds.8: refuse a pre-baseline database by name.

A database last used by an ECM release older than v0.16.0 has no
``alembic_version`` table. ``_bootstrap_alembic`` stamps such a database at the
baseline revision, which assumes every baseline column is already there. No
migration adds a baseline column and ``create_all`` does not add columns to an
existing table, so a database that predates one of them failed the schema
check with advice to run ``alembic upgrade head``: a no-op at head.

PO decision 2026-12-15: upgrading straight from a release that old is not
supported. ``init_db`` refuses before it stamps anything, says the upgrade path
is unsupported, and names v0.16.0 as the release to upgrade through.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import database

STEPPING_STONE = "v0.16.0"


def _engine(db_file: Path):
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _upgrade(db_file: Path, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(database.ALEMBIC_INI_PATH))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    command.upgrade(cfg, revision)


def _execute(db_file: Path, *statements: str) -> None:
    engine = _engine(db_file)
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
    finally:
        engine.dispose()


def _tables(db_file: Path) -> set[str]:
    engine = _engine(db_file)
    try:
        with engine.connect() as conn:
            return {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }
    finally:
        engine.dispose()


def _pre_baseline_database(db_file: Path) -> None:
    """Baseline 0001 tables, no ``alembic_version``, one baseline column gone.

    ``unique_client_connections.username`` is one of the columns a pre-v0.16
    database could lack: its legacy helper was removed in lqfds.6.
    """
    _upgrade(db_file, "0001")
    _execute(
        db_file,
        "DROP TABLE alembic_version",
        "ALTER TABLE unique_client_connections DROP COLUMN username",
    )


@pytest.fixture
def journal(tmp_path, monkeypatch):
    db_file = tmp_path / "journal.db"
    monkeypatch.setattr(database, "JOURNAL_DB_FILE", db_file)
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    run_migrations = MagicMock(wraps=database._run_migrations)
    monkeypatch.setattr(database, "_run_migrations", run_migrations)
    try:
        yield db_file, run_migrations
    finally:
        if database._engine is not None:
            database._engine.dispose()


def _boot_error(db_file: Path) -> str:
    with pytest.raises(RuntimeError) as caught:
        database.init_db()
    return str(caught.value)


class TestPreBaselineDatabaseIsRefused:
    def test_refuses_with_the_release_to_upgrade_through(self, journal):
        db_file, run_migrations = journal
        _pre_baseline_database(db_file)

        with pytest.raises(database.UnsupportedUpgradePath) as caught:
            database.init_db()
        message = str(caught.value)

        assert "unsupported upgrade path" in message
        assert f"older than {STEPPING_STONE}" in message
        assert f"start ECM {STEPPING_STONE} once" in message
        assert "unique_client_connections.username" in message
        # The advice that did nothing at head is gone from this case.
        assert "run `alembic upgrade head`" not in message
        run_migrations.assert_not_called()

    def test_refuses_before_changing_the_database(self, journal):
        db_file, _ = journal
        _pre_baseline_database(db_file)
        before = _tables(db_file)

        with pytest.raises(database.UnsupportedUpgradePath):
            database.init_db()

        # Not stamped, nothing created: the operator can still run v0.16.0 on it.
        assert "alembic_version" not in _tables(db_file)
        assert _tables(db_file) == before

    def test_a_complete_pre_alembic_database_still_upgrades(self, journal):
        db_file, run_migrations = journal
        _upgrade(db_file, "0001")
        _execute(db_file, "DROP TABLE alembic_version")

        database.init_db()

        assert "alembic_version" in _tables(db_file)
        run_migrations.assert_called_once()


class TestDriftMessageOnAStampedDatabase:
    def test_post_baseline_drift_keeps_its_message(self, journal):
        """A modern database missing a migration's column: unchanged advice."""
        db_file, _ = journal
        _upgrade(db_file, "head")
        _execute(db_file, "ALTER TABLE session_telemetry DROP COLUMN stream_id")

        message = _boot_error(db_file)

        assert "schema drift detected" in message
        assert "session_telemetry.stream_id" in message
        assert "run `alembic upgrade head`" in message
        assert STEPPING_STONE not in message

    def test_baseline_drift_names_both_possibilities(self, journal):
        """Stamped already (by a release that stamped it before this check
        existed) and missing a baseline column: it is either a pre-v0.16
        database or a damaged modern one, and the message says both.
        """
        db_file, _ = journal
        _upgrade(db_file, "head")
        _execute(db_file, "ALTER TABLE unique_client_connections DROP COLUMN username")

        message = _boot_error(db_file)

        assert "schema drift detected" in message
        assert "unique_client_connections.username" in message
        assert "run `alembic upgrade head`" in message
        assert f"older than {STEPPING_STONE}" in message
        assert f"start ECM {STEPPING_STONE} once" in message
        assert "not supported" in message
