"""GH-1056: migration 0064 adds ``stream_stats.is_stalled``."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database
from models import StreamStats


def _columns(engine):
    return {column["name"]: column for column in inspect(engine).get_columns("stream_stats")}


def test_stalled_revision_chains_after_0063():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0064").down_revision == "0063"
    # One linear head that descends from 0064 (later revisions build on it).
    [head] = script.get_heads()
    assert "0064" in {rev.revision for rev in script.iterate_revisions(head, "base")}


def test_stalled_migration_upgrade_downgrade_and_bootstrap(tmp_path):
    url = f"sqlite:///{tmp_path / 'stalled.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0063")
    engine = create_engine(url)
    assert "is_stalled" not in _columns(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO stream_stats (stream_id, probe_status, created_at, consecutive_failures, "
            "is_black_screen, is_low_fps, is_low_bitrate) VALUES (1, 'success', CURRENT_TIMESTAMP, 0, 0, 0, 0)"
        ))
    command.upgrade(config, "head")
    assert database._schema_matches_head(engine) is True
    assert _columns(engine)["is_stalled"]["nullable"] is False
    with engine.connect() as connection:
        assert connection.execute(text("SELECT is_stalled FROM stream_stats WHERE stream_id=1")).scalar_one() == 0
    command.downgrade(config, "0063")
    assert "is_stalled" not in _columns(engine)
    command.upgrade(config, "0064")
    engine.dispose()

    bootstrap_url = f"sqlite:///{tmp_path / 'bootstrap.db'}"
    bootstrap = create_engine(bootstrap_url)
    StreamStats.__table__.create(bootstrap)
    assert "is_stalled" in _columns(bootstrap)
    config.set_main_option("sqlalchemy.url", bootstrap_url)
    command.stamp(config, "0063")
    command.upgrade(config, "0064")
    assert "is_stalled" in _columns(bootstrap)
    bootstrap.dispose()


def test_to_dict_defaults_to_false():
    assert StreamStats(stream_id=1).to_dict()["is_stalled"] is False
    assert StreamStats(stream_id=1, is_stalled=True).to_dict()["is_stalled"] is True
