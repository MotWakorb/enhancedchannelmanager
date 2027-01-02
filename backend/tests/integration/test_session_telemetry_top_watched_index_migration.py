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

The channel-leading index also attracts the provider x channel heatmap
(``GET /api/stats/providers/channel-heatmap``): both of its passes filter by
channel_id and observed_at. A first cut of the index without bytes_delta and
provider_id made the planner pick it and then look up every row in the table,
doubling the heatmap's median in the perf benchmark. The trailing columns
make it covering for the heatmap too; that plan is pinned below, with and
without ANALYZE statistics (ECM never runs ANALYZE itself).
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
OBSERVED_INDEX = "idx_session_telemetry_channel_observed_poll_bytes_provider"
SESSION_INDEX = "idx_session_telemetry_channel_session"
EXPECTED = {
    OBSERVED_INDEX: [
        "channel_id", "observed_at", "poll_interval_ms", "bytes_delta", "provider_id",
    ],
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
        indexes = _indexes(engine)
        for name, columns in EXPECTED.items():
            assert indexes[name] == columns
        with engine.connect() as conn:
            # Bootstrap replays every later index-only revision too, so the
            # database ends at the current head, not at 0066.
            from alembic.script import ScriptDirectory
            [head] = ScriptDirectory.from_config(_config(url)).get_heads()
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head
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


def _heatmap_plans(engine) -> list[list[str]]:
    from tests.performance import test_perf_provider_stats as perf

    captured: list = []

    def _capture(conn, cursor, statement, params, context, executemany):
        if TABLE in statement:
            captured.append((statement, params))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        assert perf._run_provider_channel_heatmap(sessionmaker(bind=engine)), "seed must give rows"
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    plans = []
    with engine.connect() as conn:
        for statement, params in captured:
            plans.append([
                row[3]
                for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
            ])
    return plans


@pytest.mark.integration
@pytest.mark.parametrize("analyzed", [True, False], ids=["analyzed", "no-stats"])
def test_heatmap_never_reads_a_channel_index_that_is_not_covering(tmp_path, analyzed):
    url = f"sqlite:///{tmp_path / 'heatmap.db'}"
    command.upgrade(_config(url), "head")
    engine = create_engine(url)
    try:
        # Seed in the last 7 days so the heatmap's default window has rows.
        _seed(engine)
        if analyzed:
            with engine.connect() as conn:
                conn.exec_driver_sql("ANALYZE")
                conn.commit()
        plans = _heatmap_plans(engine)
        assert len(plans) == 2, plans
        steps = [step for plan in plans for step in plan if TABLE in step]
        for step in steps:
            if OBSERVED_INDEX in step or SESSION_INDEX in step:
                assert "COVERING INDEX" in step, plans
        # The cell pass is restricted to the top-N channels: whichever index the
        # planner picks for it must be covering (dev used the provider/channel
        # covering index; a channel-leading index that is not covering is the
        # regression this guards).
        pass2 = [step for step in plans[1] if TABLE in step]
        assert pass2 and all("COVERING INDEX" in step for step in pass2), plans
    finally:
        engine.dispose()
