"""Migration 0068 adds ``m3u_account_baselines`` and backfills it (bead
enhancedchannelmanager-eq3sx).

One row per M3U account whose change baseline ECM has stored. The change
detector reads it to tell a provider whose baseline was lost from a provider
it has never captured. Retention never prunes it, which is what makes it
durable evidence where snapshots and change rows are not.

The backfill takes every account with a snapshot, a change-log row, or a
journal ``m3u`` / ``refresh`` row (each of those carries the account id).
Other ``m3u`` journal rows are not evidence: their ``entity_id`` is sometimes
a channel group, a profile or the digest settings row. The account name comes
from the newest refresh row.

Pinned here: the chain, the backfill and its exclusions, idempotent replay,
the smart-bootstrap replay where create_all() already built the table, and a
downgrade that drops only the new table.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import database

TABLE = "m3u_account_baselines"


def _config(url: str) -> Config:
    cfg = Config(str(Path(database.ALEMBIC_INI_PATH)))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _seed(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO m3u_snapshots (m3u_account_id, snapshot_time, total_streams, created_at) VALUES "
            "(3, '2026-10-01 00:00:00.000000', 1, '2026-10-01 00:00:00.000000'),"
            "(3, '2026-09-01 00:00:00.000000', 1, '2026-09-01 00:00:00.000000')"
        ))
        conn.execute(text(
            "INSERT INTO m3u_change_logs (m3u_account_id, change_time, change_type, count, enabled) VALUES "
            "(4, '2026-08-15 00:00:00.000000', 'group_added', 1, 0),"
            "(3, '2026-08-01 00:00:00.000000', 'group_added', 1, 0)"
        ))
        conn.execute(text(
            "INSERT INTO journal_entries "
            "(timestamp, category, action_type, entity_id, entity_name, description, user_initiated) VALUES "
            "('2026-11-01 00:00:00.000000', 'm3u', 'refresh', 5, 'Gamma Old', 'Refreshed', 1),"
            "('2026-12-01 00:00:00.000000', 'm3u', 'refresh', 5, 'Gamma', 'Refreshed', 1),"
            "('2026-12-02 00:00:00.000000', 'm3u', 'refresh', 3, 'Alpha', 'Refreshed', 1),"
            "('2026-12-03 00:00:00.000000', 'm3u', 'update', 9, 'M3U Digest Settings', 'Updated', 1),"
            "('2026-12-03 00:00:00.000000', 'm3u', 'delete', 10, 'Some Group', 'Deleted', 1),"
            "('2026-12-03 00:00:00.000000', 'channel', 'refresh', 11, 'A channel', 'Refreshed', 1),"
            "('2026-12-03 00:00:00.000000', 'm3u', 'upload', NULL, 'file.m3u', 'Uploaded', 1),"
            "('2026-12-04 00:00:00.000000', 'm3u', 'refresh', 12, 'Unknown', 'Refreshed', 1)"
        ))


def _rows(engine) -> dict[int, tuple[str, str | None]]:
    with engine.connect() as conn:
        return {
            row[0]: (str(row[1]), row[2])
            for row in conn.execute(text(
                f"SELECT m3u_account_id, first_captured_at, account_name FROM {TABLE}"
            ))
        }


def test_revision_0068_chains_after_0067_and_is_in_the_head_lineage():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(database.ALEMBIC_INI_PATH))))
    assert script.get_revision("0068").down_revision == "0067"
    [head] = script.get_heads()
    assert "0068" in {rev.revision for rev in script.iterate_revisions(head, "base")}


@pytest.mark.integration
def test_backfill_marks_every_account_ecm_has_evidence_of(tmp_path):
    url = f"sqlite:///{tmp_path / 'backfill.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0067")
    engine = create_engine(url)
    try:
        _seed(engine)
        command.upgrade(cfg, "0068")

        rows = _rows(engine)
        assert set(rows) == {3, 4, 5, 12}
        # The earliest evidence of each account, whichever table holds it.
        assert rows[3][0].startswith("2026-08-01")
        assert rows[4] == (rows[4][0], None)
        assert rows[4][0].startswith("2026-08-15")
        assert rows[5][0].startswith("2026-11-01")
        # The newest refresh row's name; a placeholder name is not a name.
        assert rows[3][1] == "Alpha"
        assert rows[5][1] == "Gamma"
        assert rows[12][1] is None
    finally:
        engine.dispose()


@pytest.mark.integration
def test_upgrade_replay_keeps_rows_and_fills_a_create_all_table(tmp_path):
    """create_all() can build the empty table before Alembic runs; the
    revision then backfills it, and running it again changes nothing."""
    url = f"sqlite:///{tmp_path / 'replay.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0067")
    engine = create_engine(url)
    try:
        _seed(engine)
        from models import M3UAccountBaseline

        M3UAccountBaseline.__table__.create(engine)
        # 0071 (ppx8o): the Dispatcharr backup records table.
        from models import DispatcharrBackupRecord
        DispatcharrBackupRecord.__table__.create(engine)
        # 0072 (vw2e3): the auto-hidden channels table.
        from models import AutoHiddenChannel
        AutoHiddenChannel.__table__.create(engine)
        command.upgrade(cfg, "0068")
        first = _rows(engine)
        assert set(first) == {3, 4, 5, 12}

        with engine.begin() as conn:
            conn.execute(text(f"UPDATE {TABLE} SET account_name = 'Renamed' WHERE m3u_account_id = 3"))
        command.stamp(cfg, "0067")
        command.upgrade(cfg, "0068")
        assert _rows(engine)[3][1] == "Renamed"
        assert set(_rows(engine)) == set(first)
    finally:
        engine.dispose()


@pytest.mark.integration
def test_downgrade_drops_only_the_new_table(tmp_path):
    url = f"sqlite:///{tmp_path / 'downgrade.db'}"
    cfg = _config(url)
    command.upgrade(cfg, "0067")
    engine = create_engine(url)
    try:
        _seed(engine)
        command.upgrade(cfg, "0068")
        command.downgrade(cfg, "0067")

        assert TABLE not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM m3u_snapshots")).scalar_one() == 2
            assert conn.execute(text("SELECT COUNT(*) FROM m3u_change_logs")).scalar_one() == 2

        command.upgrade(cfg, "0068")
        assert set(_rows(engine)) == {3, 4, 5, 12}
    finally:
        engine.dispose()


@pytest.mark.integration
def test_a_non_positive_account_id_is_refused(tmp_path):
    from sqlalchemy.exc import IntegrityError

    url = f"sqlite:///{tmp_path / 'check.db'}"
    command.upgrade(_config(url), "0068")
    engine = create_engine(url)
    try:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(
                f"INSERT INTO {TABLE} (m3u_account_id, first_captured_at) "
                "VALUES (0, '2026-12-24 00:00:00')"
            ))
    finally:
        engine.dispose()


@pytest.mark.integration
def test_smart_bootstrap_replays_0068_when_create_all_built_the_table(tmp_path):
    """With the table already built, the live schema covers the model, so
    without the replay marker the fast path would stamp past the backfill."""
    url = f"sqlite:///{tmp_path / 'bootstrap.db'}"
    command.upgrade(_config(url), "0067")
    engine = create_engine(url)
    try:
        _seed(engine)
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

        assert set(_rows(engine)) == {3, 4, 5, 12}
        with engine.connect() as conn:
            # Bootstrap ends at the current head, not at 0068.
            from alembic.script import ScriptDirectory
            [head] = ScriptDirectory.from_config(_config(url)).get_heads()
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head
    finally:
        engine.dispose()
