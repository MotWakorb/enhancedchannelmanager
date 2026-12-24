"""A standard backup carries the M3U baseline markers and drops the snapshots
(bead enhancedchannelmanager-eq3sx).

A restore puts back a database with no snapshots. Without the markers every
provider's next capture looked brand new and was logged as added, which
flooded M3U Changes. With them, each provider's next capture is a lost
baseline and is stored quietly.
"""
import sqlite3
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import export_models  # noqa: F401 - registers CloudStorageTarget / SyncTarget
from m3u_change_detector import M3UChangeDetector
from models import Base, M3UAccountBaseline, M3USnapshot
from routers import backup as backup_mod

FIRST_CAPTURED = datetime(2026, 3, 1, 12, 0, 0)


def _live_db_with_a_captured_provider(tmp_path):
    live = tmp_path / "journal.db"
    engine = create_engine("sqlite:///%s" % live)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        session.add(M3UAccountBaseline(
            m3u_account_id=4, first_captured_at=FIRST_CAPTURED,
            account_name="Alpha TV",
        ))
        session.add(M3USnapshot(
            m3u_account_id=4, snapshot_time=FIRST_CAPTURED,
            groups_data='[{"name": "Sports", "stream_count": 1}]',
            total_streams=1,
        ))
        session.commit()
    finally:
        session.close()
        engine.dispose()
    return live


def _restore_standard_backup(tmp_path, live):
    scrubbed = backup_mod._scrub_journal_db_to_temp(live)
    try:
        restored = tmp_path / "restored.db"
        restored.write_bytes(scrubbed.read_bytes())
    finally:
        backup_mod._unlink_sqlite_files(scrubbed)
    engine = create_engine("sqlite:///%s" % restored)
    Base.metadata.create_all(engine)  # what init_db() does on every restore
    engine.dispose()
    return restored


def test_the_standard_backup_permits_the_markers_and_drops_the_snapshots():
    assert "m3u_account_baselines" in backup_mod._STANDARD_ARTIFACT_TABLES
    assert "m3u_account_baselines" not in backup_mod._STANDARD_ARTIFACT_EXCLUDED
    assert "m3u_snapshots" in backup_mod._STANDARD_ARTIFACT_EXCLUDED


def test_a_standard_backup_round_trip_keeps_the_markers(tmp_path):
    restored = _restore_standard_backup(
        tmp_path, _live_db_with_a_captured_provider(tmp_path))

    conn = sqlite3.connect(str(restored))
    try:
        markers = conn.execute(
            "SELECT m3u_account_id, account_name FROM m3u_account_baselines"
        ).fetchall()
        snapshots = conn.execute("SELECT COUNT(*) FROM m3u_snapshots").fetchone()[0]
    finally:
        conn.close()
    assert markers == [(4, "Alpha TV")]
    assert snapshots == 0


def test_a_restored_install_stores_its_next_listing_quietly(tmp_path):
    restored = _restore_standard_backup(
        tmp_path, _live_db_with_a_captured_provider(tmp_path))

    engine = create_engine("sqlite:///%s" % restored)
    session = sessionmaker(bind=engine)()
    try:
        change_set = M3UChangeDetector(session).detect_changes(
            m3u_account_id=4,
            current_groups=[
                {"name": "Sports", "stream_count": 2, "enabled": True},
                {"name": "Movies", "stream_count": 3, "enabled": True},
            ],
            current_total_streams=5,
            stream_names_by_group={"Sports": ["S1", "S2"], "Movies": ["M1", "M2", "M3"]},
            account_name="Alpha TV",
        )
        session.commit()

        assert change_set.baseline_reestablished is True
        assert change_set.groups_added == []
        assert change_set.streams_added == []
        assert session.query(M3USnapshot).filter_by(m3u_account_id=4).count() == 1
    finally:
        session.close()
        engine.dispose()
