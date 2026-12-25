"""sync_targets: destination_unconfirmed, set when a target's base URL moves

Revision ID: 0069
Revises: 0068
Create Date: 2026-12-25 12:00:00.000000

Bead ``enhancedchannelmanager-lpx5d``. Every apply sends this instance's
harvested provider credentials to the sync target. A new target pushes nothing
until an admin confirms an Apply, but a target moved to another base URL kept
pushing to the new host on its next apply. ``PUT /api/sync-targets/{id}`` now
sets this flag on a move, the sync task refuses every apply while it is set,
and a confirmed manual Apply clears it.

``destination_unconfirmed`` BOOLEAN NOT NULL server_default ``'0'`` is added.
NOT NULL on a possibly-populated table needs the server_default on SQLite, and
``False`` is the right backfill: an existing row's destination is the one its
operator already applies to. A purely additive column, so when
``create_all()`` already built it the smart-bootstrap may stamp past this
revision safely; upgrade also skips a column that is already there.
Downgrade drops only this column.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect, text


# revision identifiers, used by Alembic.
revision: str = "0069"
down_revision: Union[str, Sequence[str], None] = "0068"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


_SYNC_TABLE = "sync_targets"
_COLUMN = "destination_unconfirmed"


def _column_names(connection) -> set[str]:
    inspector = inspect(connection)
    if not inspector.has_table(_SYNC_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_SYNC_TABLE)}


def upgrade() -> None:
    existing = _column_names(op.get_bind())
    if not existing or _COLUMN in existing:
        # Table absent (create_all() builds the full ORM shape on a fresh DB)
        # or column already built by create_all(): nothing to add.
        return
    with op.batch_alter_table(_SYNC_TABLE) as batch:
        batch.add_column(
            sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=text("0"))
        )


def downgrade() -> None:
    if _COLUMN not in _column_names(op.get_bind()):
        return
    with op.batch_alter_table(_SYNC_TABLE) as batch:
        batch.drop_column(_COLUMN)
