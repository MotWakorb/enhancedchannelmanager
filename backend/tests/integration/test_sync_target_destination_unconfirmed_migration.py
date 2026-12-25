"""Migration 0069 adds ``sync_targets.destination_unconfirmed`` (bead lpx5d).

Pinned here: the chain, the False backfill of existing rows, a no-op when
create_all() already built the column, and a downgrade that drops only it.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database

COLUMN = "destination_unconfirmed"


def _config(url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _columns(engine) -> set[str]:
    return {col["name"] for col in inspect(engine).get_columns("sync_targets")}


def test_revision_0069_chains_after_0068_and_is_in_the_head_lineage():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0069").down_revision == "0068"
    [head] = script.get_heads()
    assert "0069" in {rev.revision for rev in script.iterate_revisions(head, "base")}


@pytest.mark.integration
def test_existing_rows_backfill_to_false_and_downgrade_drops_only_the_column(tmp_path):
    url = f"sqlite:///{tmp_path / 'sync.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0068")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO sync_targets (name, base_url, credentials, enabled, "
                "credential_version, insecure, created_at, updated_at) VALUES "
                "('b', 'https://b.example.com', '{}', 1, 1, 0, "
                "'2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            ))
        before = _columns(engine)
        assert COLUMN not in before

        command.upgrade(cfg, "0069")
        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT {COLUMN} FROM sync_targets WHERE name = 'b'")
            ).scalar_one() == 0

        command.downgrade(cfg, "0068")
        assert _columns(engine) == before
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM sync_targets")).scalar_one() == 1
    finally:
        engine.dispose()


@pytest.mark.integration
def test_upgrade_is_a_no_op_when_create_all_built_the_column(tmp_path):
    from export_models import SyncTarget

    url = f"sqlite:///{tmp_path / 'create_all.db'}"
    engine = create_engine(url)
    try:
        SyncTarget.__table__.create(engine)
        assert COLUMN in _columns(engine)
        cfg = _config(url)
        command.stamp(cfg, "0068")
        command.upgrade(cfg, "0069")
        assert COLUMN in _columns(engine)
    finally:
        engine.dispose()
