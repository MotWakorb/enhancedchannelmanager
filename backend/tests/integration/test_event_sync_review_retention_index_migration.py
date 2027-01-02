from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
import pytest

import database
from models import ChannelNameMapping, ChannelNameAlias, M3UAccountBaseline, M3UChangeExclusion


TABLE = "event_sync_reviews"
INDEX = "idx_event_sync_reviews_status_seen_id"
EXISTING_INDEX = "idx_event_sync_reviews_status_created"


def _config(db_url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _indexes(engine) -> dict[str, list[str]]:
    return {
        row["name"]: list(row["column_names"])
        for row in inspect(engine).get_indexes(TABLE)
    }


@pytest.mark.integration
def test_migration_0052_adds_and_round_trips_retention_index(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'event_sync_retention_index.db'}"
    cfg = _config(db_url)
    command.upgrade(cfg, "0051")

    engine = create_engine(db_url)
    try:
        assert INDEX not in _indexes(engine)
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO auto_creation_rules "
                "(id, name, enabled, priority, conditions, actions, run_on_refresh, "
                "stop_on_first_match, probe_on_sort, quality_m3u_tie_break_enabled, "
                "skip_struck_streams, orphan_action, match_scope_target_group, "
                "allow_manual_channel_merge, fold_match_key, match_count, "
                "created_at, updated_at) VALUES "
                "(1, 'retention-index', 1, 0, '[]', '[]', 0, 1, 0, 1, 0, "
                "'delete', 1, 0, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            conn.execute(text(
                f"INSERT INTO {TABLE} "
                "(rule_id, provider_id, stream_name_hash, event_key, status, "
                "created_at, last_seen_at, evidence) VALUES "
                "(1, 7, :stream_hash, 'event|2026-09-02T00:00:00+00:00', "
                "'rejected', 1, 2, '{}')"
            ), {"stream_hash": "a" * 64})
            # Add newer model-visible shapes by hand so this test can continue
            # isolating 0052's index-only replay.
            conn.execute(text(
                "ALTER TABLE stream_stats ADD COLUMN is_low_bitrate BOOLEAN NOT NULL DEFAULT 0"
            ))
            for column_ddl in (
                "playback_samples TEXT",
                "playback_seconds INTEGER NOT NULL DEFAULT 0",
                "playback_discontinuities INTEGER NOT NULL DEFAULT 0",
                "playback_reconnects INTEGER NOT NULL DEFAULT 0",
                "playback_start_failures INTEGER NOT NULL DEFAULT 0",
                "last_playback_probed DATETIME",
                "is_unstable BOOLEAN",
                # 0064 (c1r3h, GH #1056): bitrate sample stall verdict.
                "is_stalled BOOLEAN NOT NULL DEFAULT 0",
            ):
                conn.execute(text(f"ALTER TABLE stream_stats ADD COLUMN {column_ddl}"))
            conn.execute(text(
                "ALTER TABLE stream_stats ADD COLUMN download_throughput_bps BIGINT"
            ))
            conn.execute(text(
                "ALTER TABLE stream_stats ADD COLUMN bitrate_media_seconds FLOAT"
            ))
            conn.execute(text(
                "ALTER TABLE auto_creation_rules ADD COLUMN required_provider_ids TEXT"
            ))
            # 0065 (hjtln.19): the incomplete-rollback record.
            conn.execute(text(
                "ALTER TABLE auto_creation_executions "
                "ADD COLUMN rollback_incomplete BOOLEAN NOT NULL DEFAULT 0"
            ))
            conn.execute(text(
                "ALTER TABLE auto_creation_executions ADD COLUMN rollback_not_reverted TEXT"
            ))
            # 0059 / 0060 (0m06f.7.1 / 0m06f.7.2): webhook delivery toggles.
            conn.execute(text(
                "ALTER TABLE scheduled_tasks ADD COLUMN send_to_webhook BOOLEAN NOT NULL DEFAULT 1"
            ))
            conn.execute(text(
                "ALTER TABLE m3u_digest_settings ADD COLUMN send_to_webhook BOOLEAN NOT NULL DEFAULT 0"
            ))
            # 0063 (w17a3, GH #1069): M3U digest include patterns.
            conn.execute(text(
                "ALTER TABLE m3u_digest_settings ADD COLUMN include_group_patterns TEXT"
            ))
            conn.execute(text(
                "ALTER TABLE m3u_digest_settings ADD COLUMN include_stream_patterns TEXT"
            ))
            conn.execute(text(
                "CREATE TABLE epg_event_probe_claims ("
                "trigger_key VARCHAR(1000) NOT NULL PRIMARY KEY, "
                "claimed_at DATETIME NOT NULL)"
            ))
        ChannelNameMapping.__table__.create(engine)
        ChannelNameAlias.__table__.create(engine)
        M3UChangeExclusion.__table__.create(engine)
        # 0068 (eq3sx): the M3U account baseline markers.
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
    finally:
        engine.dispose()

    engine = create_engine(db_url)
    try:
        indexes = _indexes(engine)
        assert indexes[INDEX] == ["status", "last_seen_at", "id"]
        assert indexes[EXISTING_INDEX] == ["status", "created_at"]
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 1
    finally:
        engine.dispose()

    command.downgrade(cfg, "0051")
    engine = create_engine(db_url)
    try:
        indexes = _indexes(engine)
        assert INDEX not in indexes
        assert indexes[EXISTING_INDEX] == ["status", "created_at"]
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 1
    finally:
        engine.dispose()

    command.upgrade(cfg, "0052")
    engine = create_engine(db_url)
    try:
        assert _indexes(engine)[INDEX] == ["status", "last_seen_at", "id"]
    finally:
        engine.dispose()
