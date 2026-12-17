"""A boot of an at-head database runs no DDL (bead enhancedchannelmanager-lqfds.7).

``_run_migrations`` runs on every ``init_db``: every boot, every legacy restore
and first-run restore. It used to call a v0.12.0 helper that added
``auto_creation_rules.normalize_names`` back whenever it was absent, and then
the v0.16.0 helper dropped it again. Every start therefore rebuilt the table
twice for nothing.

The add could never carry data: a column it adds holds only its default 0, and
the v0.16.0 data copy reads ``normalize_names = 1``. Every database ``init_db``
still accepts already has ``normalization_group_ids`` (a baseline column the
schema check requires), so the copy branch only matters when the helper is
called on an older shape directly, which the last test below keeps honest.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

import database

_DDL = re.compile(r"^\s*(ALTER|CREATE|DROP)\b", re.IGNORECASE)


def _make_engine(db_file: Path):
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )


def _alembic_config(db_file: Path):
    from alembic.config import Config

    cfg = Config(str(database.ALEMBIC_INI_PATH))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    return cfg


def _columns(db_file: Path, table: str) -> list[str]:
    engine = _make_engine(db_file)
    try:
        with engine.connect() as conn:
            return [r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))]
    finally:
        engine.dispose()


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Return ``boot(db_file) -> list[str]``: run the real init_db, capture DDL."""

    def _boot(db_file: Path) -> list[str]:
        monkeypatch.setattr(database, "JOURNAL_DB_FILE", db_file)
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_SessionLocal", None)
        executed: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            executed.append(statement)

        event.listen(Engine, "before_cursor_execute", _capture)
        try:
            database.init_db()
        finally:
            event.remove(Engine, "before_cursor_execute", _capture)
            if database._engine is not None:
                database._engine.dispose()
            monkeypatch.setattr(database, "_engine", None)
            monkeypatch.setattr(database, "_SessionLocal", None)
        # The listener must have seen the boot, or an empty DDL list means nothing.
        assert any("auto_creation_rules" in s for s in executed), "listener saw no boot traffic"
        return [s for s in executed if _DDL.match(s)]

    return _boot


def _head_db(tmp_path) -> Path:
    from alembic import command

    db_file = tmp_path / "journal.db"
    command.upgrade(_alembic_config(db_file), "head")
    return db_file


def test_booting_an_at_head_database_runs_no_ddl(tmp_path, boot):
    db_file = _head_db(tmp_path)
    boot(db_file)  # first boot may settle one-shot markers
    ddl = boot(db_file)
    assert ddl == []
    assert "normalize_names" not in _columns(db_file, "auto_creation_rules")


def test_boot_is_idempotent(tmp_path, boot):
    db_file = _head_db(tmp_path)
    boot(db_file)
    second = boot(db_file)
    third = boot(db_file)
    assert second == [], "\n".join(second)
    assert third == []


def test_legacy_normalize_names_column_is_dropped_once_and_values_kept(tmp_path, boot):
    """A v0.16.0-era database still carrying the legacy column.

    v0.16.0 copied ``normalize_names`` into ``normalization_group_ids`` when it
    added that column; what is left is the stale boolean. The boot keeps the
    group ids, drops the legacy column once, and the next boot runs no DDL.
    """
    db_file = _head_db(tmp_path)
    engine = _make_engine(db_file)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE auto_creation_rules "
                "ADD COLUMN normalize_names BOOLEAN DEFAULT 0 NOT NULL"
            ))
            import models

            # Real groups: the boot strips ids that point at no group.
            for group_id in (3, 7):
                conn.execute(models.NormalizationRuleGroup.__table__.insert().values(
                    id=group_id, name=f"group {group_id}",
                ))
            conn.execute(models.ChannelPipelineRule.__table__.insert().values(
                name="legacy", conditions="[]", actions="[]", normalization_group_ids="[3, 7]",
            ))
            conn.execute(text("UPDATE auto_creation_rules SET normalize_names = 1"))
    finally:
        engine.dispose()

    first = boot(db_file)
    assert any("DROP COLUMN normalize_names" in s for s in first)
    assert not any("ADD COLUMN normalize_names" in s for s in first)
    assert "normalize_names" not in _columns(db_file, "auto_creation_rules")

    engine = _make_engine(db_file)
    try:
        with engine.connect() as conn:
            stored = conn.execute(text(
                "SELECT normalization_group_ids FROM auto_creation_rules WHERE name='legacy'"
            )).scalar()
    finally:
        engine.dispose()
    assert json.loads(stored) == [3, 7]

    assert boot(db_file) == []


def test_helper_still_copies_normalize_names_into_group_ids(tmp_path):
    """The v0.16.0 data copy, on the shape it was written for.

    ``init_db`` refuses this shape before ``_run_migrations`` (no
    ``normalization_group_ids``, lqfds.8), so this calls the helper directly:
    rules with ``normalize_names = 1`` get every enabled group, in priority
    order, and the legacy column is dropped. Running it again changes nothing.
    """
    db_file = tmp_path / "v015.db"
    engine = _make_engine(db_file)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE auto_creation_rules (id INTEGER PRIMARY KEY, name TEXT, "
                "normalize_names BOOLEAN DEFAULT 0 NOT NULL)"
            ))
            conn.execute(text(
                "CREATE TABLE normalization_rule_groups (id INTEGER PRIMARY KEY, "
                "enabled BOOLEAN, priority INTEGER)"
            ))
            conn.execute(text(
                "INSERT INTO normalization_rule_groups (id, enabled, priority) "
                "VALUES (5, 1, 2), (9, 1, 1), (11, 0, 0)"
            ))
            conn.execute(text(
                "INSERT INTO auto_creation_rules (id, name, normalize_names) "
                "VALUES (1, 'on', 1), (2, 'off', 0)"
            ))
        with engine.connect() as conn:
            database._migrate_normalize_names_to_normalization_group_ids(conn)
            database._migrate_normalize_names_to_normalization_group_ids(conn)
            rows = dict(conn.execute(text(
                "SELECT name, normalization_group_ids FROM auto_creation_rules"
            )).fetchall())
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(auto_creation_rules)"))]
    finally:
        engine.dispose()
    assert json.loads(rows["on"]) == [9, 5]
    assert rows["off"] is None
    assert "normalize_names" not in cols
