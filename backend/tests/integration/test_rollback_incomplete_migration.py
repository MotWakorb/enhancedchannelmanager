"""Bead hjtln.19: migration 0065 adds the incomplete-rollback record to
``auto_creation_executions``.

``rollback_incomplete`` is NOT NULL with a false server default, so every
existing run reads "not incomplete"; ``rollback_not_reverted`` is nullable
JSON text.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database
from models import ChannelPipelineExecution

TABLE = "auto_creation_executions"


def _columns(engine):
    return {column["name"]: column for column in inspect(engine).get_columns(TABLE)}


def test_rollback_incomplete_revision_chains_after_0064():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0065").down_revision == "0064"
    [head] = script.get_heads()
    assert "0065" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_rollback_incomplete_migration_upgrade_downgrade_and_bootstrap(tmp_path):
    url = f"sqlite:///{tmp_path / 'rollback_incomplete.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0064")
    engine = create_engine(url)
    assert "rollback_incomplete" not in _columns(engine)
    assert "rollback_not_reverted" not in _columns(engine)
    with engine.begin() as connection:
        connection.execute(text(
            f"INSERT INTO {TABLE} (mode, triggered_by, started_at, status, "
            "streams_evaluated, streams_matched, channels_created, channels_updated, "
            "groups_created, streams_merged, channels_touched, streams_skipped, "
            "streams_excluded, is_event_sync, created_at, created_entities) VALUES "
            "('execute', 'api', CURRENT_TIMESTAMP, 'completed', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, "
            "CURRENT_TIMESTAMP, '[{\"type\": \"channel\", \"id\": 9}]')"
        ))
        execution_id = connection.execute(text(f"SELECT id FROM {TABLE}")).scalar_one()
        connection.execute(text(
            "INSERT INTO auto_creation_snapshots "
            "(execution_id, snapshot_time, channel_count, channels_data, created_at) "
            "VALUES (:eid, CURRENT_TIMESTAMP, 1, '{\"channels\": []}', CURRENT_TIMESTAMP)"
        ), {"eid": execution_id})

    command.upgrade(config, "head")

    assert database._schema_matches_head(engine) is True
    columns = _columns(engine)
    assert columns["rollback_incomplete"]["nullable"] is False
    assert columns["rollback_not_reverted"]["nullable"] is True
    with engine.connect() as connection:
        row = connection.execute(text(
            f"SELECT rollback_incomplete, rollback_not_reverted, created_entities FROM {TABLE}"
        )).one()
    # The existing run reads "not incomplete" and keeps its saved entities.
    assert row[0] == 0
    assert row[1] is None
    assert row[2] == '[{"type": "channel", "id": 9}]'

    command.downgrade(config, "0064")
    assert "rollback_incomplete" not in _columns(engine)
    assert "rollback_not_reverted" not in _columns(engine)
    with engine.connect() as connection:
        assert connection.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar_one() == 1
        # The downgrade must not rebuild the table: under foreign_keys=ON that
        # cascades into the run's snapshot and erases it.
        assert connection.execute(text(
            "SELECT COUNT(*) FROM auto_creation_snapshots"
        )).scalar_one() == 1
    command.upgrade(config, "0065")
    assert {"rollback_incomplete", "rollback_not_reverted"} <= set(_columns(engine))
    engine.dispose()

    # A database whose table create_all() already built at the current shape:
    # the revision is a no-op instead of failing on a duplicate column.
    bootstrap_url = f"sqlite:///{tmp_path / 'bootstrap.db'}"
    bootstrap = create_engine(bootstrap_url)
    ChannelPipelineExecution.__table__.create(bootstrap)
    assert "rollback_incomplete" in _columns(bootstrap)
    config.set_main_option("sqlalchemy.url", bootstrap_url)
    command.stamp(config, "0064")
    command.upgrade(config, "0065")
    assert {"rollback_incomplete", "rollback_not_reverted"} <= set(_columns(bootstrap))
    bootstrap.dispose()
