"""auto_hidden_channels: channels ECM hid because every stream failed its probe

Bead enhancedchannelmanager-vw2e3 (GH #1269). After a complete probe run ECM
can hide a channel whose streams all fail (Dispatcharr ``hidden_from_output``)
and show it again when one recovers. One row per channel ECM hid, so ECM never
shows a channel the operator hid by hand, and records when the operator shows
one of its channels again (``state = 'operator_shown'``).

A new table with no backfill, so when ``create_all()`` already built it the
smart-bootstrap may stamp past this revision safely; upgrade also skips a
table that is already there. Downgrade drops only this table.

Revision ID: 0072
Revises: 0071
Create Date: 2027-01-01 12:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0072"
down_revision: Union[str, Sequence[str], None] = "0071"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

TABLE = "auto_hidden_channels"


def _tables(connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


def upgrade() -> None:
    if TABLE in _tables(op.get_bind()):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("channel_uuid", sa.String(64), nullable=True),
        sa.Column("channel_name", sa.String(255), nullable=False),
        sa.Column("channel_number", sa.Float(), nullable=True),
        sa.Column("channel_group_id", sa.Integer(), nullable=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("hidden_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("operator_shown_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("channel_id"),
    )
    op.create_index("idx_auto_hidden_channels_state", TABLE, ["state"])


def downgrade() -> None:
    if TABLE in _tables(op.get_bind()):
        op.drop_table(TABLE)
