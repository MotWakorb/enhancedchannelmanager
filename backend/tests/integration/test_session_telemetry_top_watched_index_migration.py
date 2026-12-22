"""Bead enhancedchannelmanager-90qu1: migration 0066 adds two covering indexes
on ``session_telemetry`` for the Top Watched Channels aggregate.

``BandwidthTracker.get_top_watched_channels`` aggregates every retained
telemetry row (the Stats tab shows it with no time period, polled every 30 s).
Without these indexes SQLite scanned the whole table twice and sorted both
groupings in temporary B-trees (median 283 ms at 250k synthetic rows). With
them, both groupings read a covering index already in group order.

Pinned here: the revision chains after 0065, is reversible, replays on an
existing database the smart-bootstrap would otherwise stamp past (an index is
invisible to its table/column check), is a no-op where create_all() already
built the indexes, leaves the query's answer unchanged, and that the query
plan actually uses both indexes.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
import pytest

import bandwidth_tracker
import database
from models import SessionTelemetry
from tests.fixtures.session_telemetry_volume import VolumeShape, seed_session_telemetry

TABLE = "session_telemetry"
OBSERVED_INDEX = "idx_session_telemetry_channel_observed_poll"
SESSION_INDEX = "idx_session_telemetry_channel_session"
EXPECTED = {
    OBSERVED_INDEX: ["channel_id", "observed_at", "poll_interval_ms"],
    SESSION_INDEX: ["channel_id", "session_id"],
}


def _config(url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _indexes(engine) -> dict[str, list[str]]:
    return {
        row["name"]: list(row["column_names"])
        for row in inspect(engine).get_indexes(TABLE)
    }


def _top_watched(engine) -> dict:
    factory = sessionmaker(bind=engine)
    with patch.object(bandwidth_tracker, "get_session", factory):
        return {
            sort: [
                bandwidth_tracker.BandwidthTracker.get_top_watched_channels(
                    limit=limit, sort_by=sort
                )
                for limit in (10, 600)
            ]
            for sort in ("views", "time")
        }


def _seed(engine, rows: int = 3000) -> None:
    with engine.connect() as conn:
        seed_session_telemetry(
            conn, VolumeShape(row_count=rows, batch_size=1000, user_count=10, channel_count=60)
        )


def test_revision_0066_chains_after_0065_and_is_the_only_head():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0066").down_revision == "0065"
    [head] = script.get_heads()
    assert "0066" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_models_declare_the_indexes():
    declared = {
        index.name: [column.name for column in index.columns]
        for index in SessionTelemetry.__table__.indexes
    }
    for name, columns in EXPECTED.items():
        assert declared.get(name) == columns


@pytest.mark.integration
def test_migration_0066_round_trips_and_keeps_rows_and_answer(tmp_path):
    url = f"sqlite:///{tmp_path / 'top_watched_index.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0065")
    engine = create_engine(url)
    try:
        assert not set(EXPECTED) & set(_indexes(engine))
        _seed(engine)
        before = _top_watched(engine)
        assert before["views"][0], "the seed must produce top-watched rows"

        command.upgrade(cfg, "head")
        indexes = _indexes(engine)
        for name, columns in EXPECTED.items():
            assert indexes[name] == columns
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 3000
        # Same answer, same order, both sort modes and limits.
        assert _top_watched(engine) == before

        command.downgrade(cfg, "0065")
        assert not set(EXPECTED) & set(_indexes(engine))
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 3000
        # Pre-existing indexes survive the downgrade.
        assert "idx_session_telemetry_observed_at" in _indexes(engine)

        command.upgrade(cfg, "0066")
        assert set(EXPECTED) <= set(_indexes(engine))
    finally:
        engine.dispose()


@pytest.mark.integration
def test_smart_bootstrap_replays_0066_instead_of_stamping_past_it(tmp_path):
    """At 0065 the live schema already covers every model table and column,
    so without the replay marker the fast path would stamp to head and the
    indexes would never be built."""
    url = f"sqlite:///{tmp_path / 'bootstrap_replay.db'}"
    command.upgrade(_config(url), "0065")
    engine = create_engine(url)
    try:
        assert database._schema_matches_head(engine) is True
        database._bootstrap_alembic(engine)
        indexes = _indexes(engine)
        for name, columns in EXPECTED.items():
            assert indexes[name] == columns
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0066"
    finally:
        engine.dispose()


@pytest.mark.integration
def test_upgrade_is_a_no_op_when_create_all_built_the_indexes(tmp_path):
    url = f"sqlite:///{tmp_path / 'create_all.db'}"
    engine = create_engine(url)
    try:
        SessionTelemetry.__table__.create(engine)
        assert set(EXPECTED) <= set(_indexes(engine))
        cfg = _config(url)
        command.stamp(cfg, "0065")
        command.upgrade(cfg, "0066")
        assert set(EXPECTED) <= set(_indexes(engine))
    finally:
        engine.dispose()


@pytest.mark.integration
def test_top_watched_query_plan_reads_both_covering_indexes(tmp_path):
    url = f"sqlite:///{tmp_path / 'plan.db'}"
    command.upgrade(_config(url), "head")
    engine = create_engine(url)
    try:
        _seed(engine)
        with engine.connect() as conn:
            conn.exec_driver_sql("ANALYZE")
            conn.commit()

        captured: list = []

        def _capture(conn, cursor, statement, params, context, executemany):
            if TABLE in statement and not captured:
                captured.append((statement, params))

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            _top_watched(engine)
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        statement, params = captured[0]
        with engine.connect() as conn:
            plan = [
                row[3]
                for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
            ]
        table_scans = [step for step in plan if f"SCAN {TABLE}" in step]
        assert any(OBSERVED_INDEX in step for step in table_scans), plan
        assert any(SESSION_INDEX in step for step in table_scans), plan
        assert all("COVERING INDEX" in step for step in table_scans), plan
    finally:
        engine.dispose()
