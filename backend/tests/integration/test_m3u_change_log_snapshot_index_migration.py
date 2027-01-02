"""Bead enhancedchannelmanager-qbd8j: migration 0067 indexes
``m3u_change_logs.snapshot_id``, the child key of the ON DELETE SET NULL
foreign key to ``m3u_snapshots``.

SQLite enforces that key (``PRAGMA foreign_keys=ON``), so each snapshot the
Database Cleanup task deletes made it look up the change-log rows pointing at
that snapshot. With no index on the child column every lookup scanned the
whole change log: deleting 600 snapshots with 50,000 change-log rows took
about 2 s, versus about 8 ms with the index.

Pinned here: the revision chains after 0066, is reversible and keeps rows,
replays on an existing database the smart-bootstrap would otherwise stamp
past (an index is invisible to its table/column check), is a no-op where
create_all() already built the index, and that the retention delete's query
plan reads the index for the foreign-key action instead of scanning the
change log, with and without ANALYZE statistics (ECM never runs ANALYZE).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, text

import database
from models import M3UChangeLog, M3USnapshot

TABLE = "m3u_change_logs"
INDEX = "idx_m3u_change_snapshot"
COLUMNS = ["snapshot_id"]


def _config(url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _indexes(engine) -> dict[str, list[str]]:
    return {
        row["name"]: list(row["column_names"])
        for row in inspect(engine).get_indexes(TABLE)
    }


def _seed(engine, snapshots: int = 40, logs_per_snapshot: int = 5) -> None:
    now = datetime.utcnow()
    with engine.begin() as conn:
        for i in range(snapshots):
            snapshot_id = conn.execute(
                M3USnapshot.__table__.insert().values(
                    m3u_account_id=1 + i % 4,
                    snapshot_time=now - timedelta(days=i),
                    total_streams=1,
                    created_at=now,
                )
            ).inserted_primary_key[0]
            conn.execute(
                M3UChangeLog.__table__.insert(),
                [
                    {
                        "m3u_account_id": 1 + i % 4,
                        "change_time": now,
                        "change_type": "streams_added",
                        "count": 1,
                        "enabled": False,
                        "snapshot_id": snapshot_id,
                    }
                    for _ in range(logs_per_snapshot)
                ],
            )


def test_revision_0067_chains_after_0066_and_is_in_the_head_lineage():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0067").down_revision == "0066"
    [head] = script.get_heads()
    assert "0067" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_model_declares_the_index():
    declared = {
        index.name: [column.name for column in index.columns]
        for index in M3UChangeLog.__table__.indexes
    }
    assert declared.get(INDEX) == COLUMNS


@pytest.mark.integration
def test_migration_0067_round_trips_and_keeps_rows(tmp_path):
    url = f"sqlite:///{tmp_path / 'snapshot_index.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0066")
    engine = create_engine(url)
    try:
        assert INDEX not in _indexes(engine)
        _seed(engine)

        command.upgrade(cfg, "0067")
        assert _indexes(engine)[INDEX] == COLUMNS
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 200

        command.downgrade(cfg, "0066")
        assert INDEX not in _indexes(engine)
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 200
        # Pre-existing indexes survive the downgrade.
        assert "idx_m3u_change_account_time" in _indexes(engine)

        command.upgrade(cfg, "0067")
        assert INDEX in _indexes(engine)
    finally:
        engine.dispose()


@pytest.mark.integration
def test_smart_bootstrap_replays_0067_instead_of_stamping_past_it(tmp_path):
    """At 0066 the live schema already covers every model table and column,
    so without the replay marker the fast path would stamp to head and the
    index would never be built."""
    url = f"sqlite:///{tmp_path / 'bootstrap_replay.db'}"
    command.upgrade(_config(url), "0066")
    engine = create_engine(url)
    try:
        # Tables later revisions add, as create_all() builds them, so the
        # live schema covers every model table and column.
        from models import M3UAccountBaseline
        M3UAccountBaseline.__table__.create(engine)
        # 0071 (ppx8o): the Dispatcharr backup records table.
        from models import DispatcharrBackupRecord
        DispatcharrBackupRecord.__table__.create(engine)
        # 0072 (vw2e3): the auto-hidden channels table.
        from models import AutoHiddenChannel
        AutoHiddenChannel.__table__.create(engine)
        # 0069 (lpx5d): the moved-destination flag on sync targets.
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE sync_targets ADD COLUMN destination_unconfirmed "
                "BOOLEAN NOT NULL DEFAULT 0"
            ))
        assert database._schema_matches_head(engine) is True
        database._bootstrap_alembic(engine)
        assert _indexes(engine)[INDEX] == COLUMNS
        with engine.connect() as conn:
            # Bootstrap replays every later replay-marked revision too, so the
            # database ends at the current head, not at 0067.
            from alembic.script import ScriptDirectory
            [head] = ScriptDirectory.from_config(_config(url)).get_heads()
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head
    finally:
        engine.dispose()


@pytest.mark.integration
def test_upgrade_is_a_no_op_when_create_all_built_the_index(tmp_path):
    url = f"sqlite:///{tmp_path / 'create_all.db'}"
    engine = create_engine(url)
    try:
        M3USnapshot.__table__.create(engine)
        M3UChangeLog.__table__.create(engine)
        assert INDEX in _indexes(engine)
        cfg = _config(url)
        command.stamp(cfg, "0066")
        command.upgrade(cfg, "0067")
        assert _indexes(engine)[INDEX] == COLUMNS
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.parametrize("analyzed", [True, False], ids=["analyzed", "no-stats"])
def test_snapshot_delete_uses_the_index_for_the_foreign_key_action(tmp_path, analyzed):
    """The plan of a snapshot DELETE includes the ON DELETE SET NULL lookup
    on the change log; it must search the index, never scan the table."""
    url = f"sqlite:///{tmp_path / 'plan.db'}"
    command.upgrade(_config(url), "head")
    engine = create_engine(url)
    try:
        _seed(engine)
        if analyzed:
            with engine.connect() as conn:
                conn.exec_driver_sql("ANALYZE")
                conn.commit()
        statement = delete(M3USnapshot).where(
            M3USnapshot.snapshot_time < datetime.utcnow() - timedelta(days=10)
        ).compile(engine, compile_kwargs={"literal_binds": True})
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            plan = [
                row[3]
                for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}")
            ]
        change_log_steps = [step for step in plan if TABLE in step]
        assert change_log_steps, plan
        assert not any(f"SCAN {TABLE}" in step for step in change_log_steps), plan
        assert any(INDEX in step for step in change_log_steps), plan
    finally:
        engine.dispose()
