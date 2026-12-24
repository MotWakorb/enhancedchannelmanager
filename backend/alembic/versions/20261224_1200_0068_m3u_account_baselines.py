"""m3u_account_baselines: which M3U accounts ECM has stored a change baseline for

Bead enhancedchannelmanager-eq3sx. With no previous snapshot the change
detector logged every group and stream as added. That is right for a provider
ECM has never captured, and wrong for one whose baseline was lost (before
0.18.2-0253 Database Cleanup could delete a provider's only snapshot): its
next change flooded M3U Changes and the digest. One row per account records
that ECM has stored a baseline for it; retention never prunes the table, so
the detector can tell a lost baseline from a new provider.

Backfill: every account with a snapshot, a change-log row, or a journal
``m3u`` / ``refresh`` row, dated by its earliest such row. A refresh row
always carries the account id; other ``m3u`` journal rows do not (their
``entity_id`` can be a channel group, a profile or the digest settings row),
so they are not used. ``account_name`` is the newest refresh row's name,
ignoring the ``Unknown`` placeholder. An account whose snapshots, change rows
and refresh rows were all pruned leaves no evidence, so its next listing is
still logged as added, once.

Trade-off: refresh rows are kept as evidence because, on an install from
before 0.18.2-0253 whose snapshots and change logs were pruned together, they
are the only record that ECM captured the account. Two cases come out quiet
when they could have been logged as added. A provider ECM refreshed but never
captured before the upgrade has its first listing stored quietly. A rollback
then roll-forward replays this backfill, which re-creates markers deleted in
the meantime, so those accounts' next listings are stored quietly too. Both
are narrow, and the flood they prevent is not.

The table can exist before this revision runs (``create_all()``), and the
smart-bootstrap would then stamp past the backfill, so the ``destructive``
marker makes it replay. Upgrade is idempotent (``INSERT OR IGNORE`` keeps rows
already written). Downgrade drops only this table.

Revision ID: 0068
Revises: 0067
Create Date: 2026-12-24 12:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0068"
down_revision: Union[str, Sequence[str], None] = "0067"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# Replay instead of being stamped past when create_all() built the empty table.
destructive = True

TABLE = "m3u_account_baselines"

BACKFILL = sa.text(
    """
    INSERT OR IGNORE INTO m3u_account_baselines
        (m3u_account_id, first_captured_at, account_name)
    SELECT evidence.account_id,
           MIN(evidence.seen_at),
           (
               SELECT j.entity_name FROM journal_entries AS j
               WHERE j.category = 'm3u' AND j.action_type = 'refresh'
                 AND j.entity_id = evidence.account_id
                 AND j.entity_name NOT IN ('', 'Unknown')
               ORDER BY j.timestamp DESC, j.id DESC
               LIMIT 1
           )
    FROM (
        SELECT m3u_account_id AS account_id, snapshot_time AS seen_at FROM m3u_snapshots
        UNION ALL
        SELECT m3u_account_id, change_time FROM m3u_change_logs
        UNION ALL
        SELECT entity_id, timestamp FROM journal_entries
        WHERE category = 'm3u' AND action_type = 'refresh' AND entity_id IS NOT NULL
    ) AS evidence
    WHERE evidence.account_id > 0
    GROUP BY evidence.account_id
    """
)


def _tables(connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


def upgrade() -> None:
    connection = op.get_bind()
    tables = _tables(connection)
    if TABLE not in tables:
        op.create_table(
            TABLE,
            sa.Column("m3u_account_id", sa.Integer(), autoincrement=False, nullable=False),
            sa.Column("first_captured_at", sa.DateTime(), nullable=False),
            sa.Column("account_name", sa.String(255), nullable=True),
            sa.PrimaryKeyConstraint("m3u_account_id"),
            sa.CheckConstraint("m3u_account_id > 0", name="ck_m3u_account_baseline_account"),
        )
    if {"m3u_snapshots", "m3u_change_logs", "journal_entries"} <= tables:
        connection.execute(BACKFILL)


def downgrade() -> None:
    if TABLE in _tables(op.get_bind()):
        op.drop_table(TABLE)
