"""Migration 0070 adds ``m3u_account_baselines.server_changed_at`` (bead
rcp3k).

Pinned here: the chain, existing rows backfilled to NULL (no check pending),
a no-op when create_all() already built the column, and a downgrade that
drops only it and keeps every row.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database

TABLE = "m3u_account_baselines"
COLUMN = "server_changed_at"


def _config(url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _columns(engine) -> set[str]:
    return {col["name"] for col in inspect(engine).get_columns(TABLE)}


def test_revision_0070_chains_after_0069_and_is_in_the_head_lineage():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0070").down_revision == "0069"
    [head] = script.get_heads()
    assert "0070" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_revision_0070_is_not_destructive():
    """Purely additive: the smart-bootstrap may stamp past it."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert database._revision_is_destructive(script.get_revision("0070")) is False


@pytest.mark.integration
def test_existing_rows_get_null_and_downgrade_drops_only_the_column(tmp_path):
    url = f"sqlite:///{tmp_path / 'baselines.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0069")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                f"INSERT INTO {TABLE} (m3u_account_id, first_captured_at, account_name) "
                "VALUES (4, '2026-12-01 00:00:00', 'Alpha TV')"
            ))
        before = _columns(engine)
        assert COLUMN not in before

        command.upgrade(cfg, "0070")
        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT {COLUMN}, account_name FROM {TABLE} WHERE m3u_account_id = 4")
            ).one() == (None, "Alpha TV")

        command.downgrade(cfg, "0069")
        assert _columns(engine) == before
        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT account_name FROM {TABLE} WHERE m3u_account_id = 4")
            ).scalar_one() == "Alpha TV"

        command.upgrade(cfg, "0070")
        assert COLUMN in _columns(engine)
    finally:
        engine.dispose()


@pytest.mark.integration
def test_upgrade_is_a_no_op_when_create_all_built_the_column(tmp_path):
    from models import M3UAccountBaseline

    url = f"sqlite:///{tmp_path / 'create_all.db'}"
    engine = create_engine(url)
    try:
        M3UAccountBaseline.__table__.create(engine)
        assert COLUMN in _columns(engine)
        cfg = _config(url)
        command.stamp(cfg, "0069")
        command.upgrade(cfg, "0070")
        assert COLUMN in _columns(engine)
    finally:
        engine.dispose()
