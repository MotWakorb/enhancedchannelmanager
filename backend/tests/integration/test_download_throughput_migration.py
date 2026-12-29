"""Revision 0058: stream_stats.download_throughput_bps and bitrate_media_seconds (GH-1029 / 0m06f.6.4)."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database
from models import StreamStats

INSERT_ROW = (
    "INSERT INTO stream_stats (stream_id, probe_status, created_at, consecutive_failures, "
    "is_black_screen, is_low_fps, is_low_bitrate, video_bitrate, bitrate) "
    "VALUES (1, 'success', CURRENT_TIMESTAMP, 0, 0, 0, 0, 14980000, 8280000)"
)

NEW_COLUMNS = {"download_throughput_bps", "bitrate_media_seconds"}


def _columns(engine) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns("stream_stats")}


def test_upgrade_downgrade_keeps_rows_and_existing_measurements(tmp_path):
    url = f"sqlite:///{tmp_path / 'throughput.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0057")
    engine = create_engine(url)
    assert not NEW_COLUMNS & _columns(engine)
    with engine.begin() as connection:
        connection.execute(text(INSERT_ROW))

    command.upgrade(config, "0058")
    assert NEW_COLUMNS <= _columns(engine)
    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT video_bitrate, bitrate, download_throughput_bps, bitrate_media_seconds "
            "FROM stream_stats WHERE stream_id=1"
        )).one()
    # Nothing is rewritten or backfilled: old values change only on re-probe,
    # and an old row reads as "not measured in media time".
    assert tuple(row) == (14980000, 8280000, None, None)

    command.upgrade(config, "head")
    assert database._schema_matches_head(engine) is True

    command.downgrade(config, "0057")
    assert not NEW_COLUMNS & _columns(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT video_bitrate FROM stream_stats WHERE stream_id=1")).scalar_one() == 14980000

    command.upgrade(config, "0058")
    assert NEW_COLUMNS <= _columns(engine)
    engine.dispose()


def test_upgrade_is_a_no_op_when_create_all_already_added_the_columns(tmp_path):
    url = f"sqlite:///{tmp_path / 'bootstrap.db'}"
    engine = create_engine(url)
    StreamStats.__table__.create(engine)
    with engine.begin() as connection:
        connection.execute(text(INSERT_ROW))
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.stamp(config, "0057")
    command.upgrade(config, "0058")
    assert NEW_COLUMNS <= _columns(engine)
    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT download_throughput_bps, bitrate_media_seconds FROM stream_stats"
        )).one()
        assert tuple(row) == (None, None)
    engine.dispose()
