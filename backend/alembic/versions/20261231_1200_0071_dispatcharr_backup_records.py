"""dispatcharr_backup_records: the Dispatcharr-native backups ECM took

Bead enhancedchannelmanager-ppx8o. ECM asks Dispatcharr (0.15+) to take a
native backup before a DBAS restore and before a bulk channel edit touching 50
or more channels, and on the operator's request. Dispatcharr lists every
backup on its disk the same way, so this table is how ECM knows which ones it
made: retention prunes only automatic backups named here, never by a filename
pattern. One row per backup ECM requested; no archive content is stored.

A new table with no backfill, so when ``create_all()`` already built it the
smart-bootstrap may stamp past this revision safely; upgrade also skips a
table that is already there. Downgrade drops only this table.

Revision ID: 0071
Revises: 0070
Create Date: 2026-12-31 12:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0071"
down_revision: Union[str, Sequence[str], None] = "0070"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

TABLE = "dispatcharr_backup_records"


def _tables(connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


def upgrade() -> None:
    if TABLE in _tables(op.get_bind()):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("trigger", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("filename", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("destination", sa.String(32), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("pruned_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index("idx_dispatcharr_backup_records_filename", TABLE, ["filename"])
    op.create_index(
        "idx_dispatcharr_backup_records_kind_status", TABLE, ["kind", "status"]
    )


def downgrade() -> None:
    if TABLE in _tables(op.get_bind()):
        op.drop_table(TABLE)
