"""Persist the bitrate sample's stall verdict (GH #1056, bead enhancedchannelmanager-c1r3h).

``stream_stats.is_stalled`` is true when the probe's bitrate sample stalled:
a player started at the first byte would have run out of media during it.
NOT NULL with a false server default, so existing rows read "not stalled"
until their next probe, and Smart Sort orders them exactly as before.

Revision ID: 0064
Revises: 0063
"""
from alembic import op
import sqlalchemy as sa

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("stream_stats")}


def upgrade() -> None:
    if "is_stalled" not in _existing_columns():
        op.add_column(
            "stream_stats",
            sa.Column("is_stalled", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    if "is_stalled" in _existing_columns():
        with op.batch_alter_table("stream_stats") as batch_op:
            batch_op.drop_column("is_stalled")
