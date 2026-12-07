"""Record an incomplete Channel Pipeline rollback on the execution (bead
enhancedchannelmanager-hjtln.19).

``auto_creation_executions.rollback_incomplete`` is true while the last
rollback or snapshot restore of a run left a change a retry can still revert.
NOT NULL with a false server default, so every existing run reads "not
incomplete". ``rollback_not_reverted`` is nullable JSON text holding what that
attempt left (its ``streams_not_restored``, ``entities_not_reverted`` and
``failed_channels`` lists).

Downgrade drops both columns natively (no table rebuild, so the snapshots and
conflicts that cascade from this table survive). That loses only the record of
an incomplete rollback; the run's status and saved entities are untouched, and
running the rollback again reports what is left. After a downgrade the older
code's retention purge no longer skips such a run.

Revision ID: 0065
Revises: 0064
"""
from alembic import op
import sqlalchemy as sa

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

TABLE = "auto_creation_executions"


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    existing = _existing_columns()
    if "rollback_incomplete" not in existing:
        op.add_column(
            TABLE,
            sa.Column(
                "rollback_incomplete", sa.Boolean(), nullable=False,
                server_default=sa.text("0"),
            ),
        )
    if "rollback_not_reverted" not in existing:
        op.add_column(TABLE, sa.Column("rollback_not_reverted", sa.Text(), nullable=True))


def downgrade() -> None:
    existing = _existing_columns()
    # SQLite 3.35+ native DROP COLUMN, never batch mode: rebuilding this
    # parent table under foreign_keys=ON fires the inbound ON DELETE CASCADE
    # of auto_creation_snapshots and auto_creation_conflicts and erases them
    # (the reason revision 0051 drops natively too).
    for name in ("rollback_not_reverted", "rollback_incomplete"):
        if name in existing:
            op.drop_column(TABLE, name)
