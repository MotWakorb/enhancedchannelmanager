"""m3u_change_logs.snapshot_id index for the snapshot retention delete

Bead enhancedchannelmanager-qbd8j. ``m3u_change_logs.snapshot_id`` references
``m3u_snapshots.id`` with ON DELETE SET NULL, and SQLite enforces it
(``PRAGMA foreign_keys=ON``). With no index on the child column, every
snapshot the Database Cleanup task deletes made SQLite scan the whole change
log to find rows to null. Measured on synthetic data: deleting 600 snapshots
with 50,000 change-log rows took about 2.0 s, and with this index about
8 ms. The cost grew with deleted snapshots x change-log rows, so a first prune
after lowering the retention window could hold the write lock for minutes.
No query answer changes.

Index-only, so the smart-bootstrap table/column check cannot see it: the
``destructive`` marker makes existing databases at 0066 replay this revision
instead of being stamped past it (same as revisions 0052 and 0066). Upgrade
and downgrade are idempotent. Building the index reads the change log once;
downgrade drops only this index.

Revision ID: 0067
Revises: 0066
Create Date: 2026-12-23 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import inspect


revision: str = "0067"
down_revision: Union[str, Sequence[str], None] = "0066"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# Force smart-bootstrap to execute this otherwise-invisible index-only change.
destructive = True

TABLE = "m3u_change_logs"
INDEX = "idx_m3u_change_snapshot"
COLUMNS = ["snapshot_id"]


def _index_names(connection) -> set[str]:
    inspector = inspect(connection)
    if not inspector.has_table(TABLE):
        return set()
    return {row["name"] for row in inspector.get_indexes(TABLE)}


def upgrade() -> None:
    connection = op.get_bind()
    if not inspect(connection).has_table(TABLE):
        return
    if INDEX not in _index_names(connection):
        op.create_index(INDEX, TABLE, COLUMNS, unique=False)


def downgrade() -> None:
    if INDEX in _index_names(op.get_bind()):
        op.drop_index(INDEX, table_name=TABLE)
