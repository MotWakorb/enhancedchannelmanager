"""Persist the playback-stability classification derived from Playback Probe samples.

Contributed as 0058 in GH #1036; renumbered to chain after dev's 0060
(enhancedchannelmanager-0m06f.6.5).

Revision ID: 0062
Revises: 0061
"""
from alembic import op
import sqlalchemy as sa

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("stream_stats")}


def upgrade() -> None:
    if "is_unstable" not in _existing_columns():
        op.add_column("stream_stats", sa.Column("is_unstable", sa.Boolean(), nullable=True))


def downgrade() -> None:
    if "is_unstable" in _existing_columns():
        op.drop_column("stream_stats", "is_unstable")
