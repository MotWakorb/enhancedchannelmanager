"""m3u_account_baselines: server_changed_at, set when the Dispatcharr URL changes

Bead ``enhancedchannelmanager-rcp3k``. Saving a new Dispatcharr URL deleted
every M3U snapshot, change-log row and baseline marker, so each provider's
next refresh logged its whole listing as added. Those rows are now kept, and
the URL change sets this column on every marker. The account's next capture
compares Dispatcharr's account name with the recorded one before it diffs,
then clears the column.

``server_changed_at`` DATETIME NULL is added. NULL is the right backfill: no
URL change is pending for an existing row. A purely additive column, so when
``create_all()`` already built it the smart-bootstrap may stamp past this
revision safely; upgrade also skips a column that is already there. The table
has no inbound foreign keys and SQLite adds and drops a plain nullable column
natively, so no table rebuild runs either way. Downgrade drops only this
column; the rows stay.

Revision ID: 0070
Revises: 0069
Create Date: 2026-12-25 13:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0070"
down_revision: Union[str, Sequence[str], None] = "0069"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


TABLE = "m3u_account_baselines"
COLUMN = "server_changed_at"


def _column_names(connection) -> set[str]:
    inspector = sa.inspect(connection)
    if not inspector.has_table(TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(TABLE)}


def upgrade() -> None:
    existing = _column_names(op.get_bind())
    if not existing or COLUMN in existing:
        # Table absent (create_all() builds the full ORM shape on a fresh DB)
        # or column already built by create_all(): nothing to add.
        return
    op.add_column(TABLE, sa.Column(COLUMN, sa.DateTime(), nullable=True))


def downgrade() -> None:
    if COLUMN not in _column_names(op.get_bind()):
        return
    op.drop_column(TABLE, COLUMN)
