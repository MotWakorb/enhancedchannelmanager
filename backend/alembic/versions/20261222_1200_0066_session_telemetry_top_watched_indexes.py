"""session_telemetry covering indexes for Top Watched Channels

Bead enhancedchannelmanager-90qu1. ``BandwidthTracker.get_top_watched_channels``
aggregates every retained ``session_telemetry`` row (the Stats tab shows Top
Watched Channels with no time period and polls it every 30 s). It groups the
rows twice: by (channel_id, observed_at) summing poll_interval_ms, and by
channel_id counting distinct session_id. With no index on channel_id, SQLite
scanned the table for each and sorted both in temporary B-trees. These two
indexes cover each grouping in group order. The query and its answer are
unchanged.

The channel-leading index also carries bytes_delta and provider_id. The
provider x channel heatmap filters by channel_id and observed_at as well, so
SQLite picks this index for it; without those two columns every heatmap row
cost a table lookup (its benchmark median doubled). With them both heatmap
passes are covered too.

Index-only, so the smart-bootstrap table/column check cannot see it: the
``destructive`` marker makes existing databases at 0065 replay this revision
instead of being stamped past it (same as revision 0052). Upgrade and
downgrade are idempotent. Building the indexes reads the table once
(about 0.3 s for 250k rows); downgrade drops only these two indexes.

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-22 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import inspect


revision: str = "0066"
down_revision: Union[str, Sequence[str], None] = "0065"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# Force smart-bootstrap to execute this otherwise-invisible index-only change.
destructive = True

TABLE = "session_telemetry"
INDEXES = {
    "idx_session_telemetry_channel_observed_poll_bytes_provider": [
        "channel_id", "observed_at", "poll_interval_ms", "bytes_delta", "provider_id",
    ],
    "idx_session_telemetry_channel_session": ["channel_id", "session_id"],
}


def _index_names(connection) -> set[str]:
    inspector = inspect(connection)
    if not inspector.has_table(TABLE):
        return set()
    return {row["name"] for row in inspector.get_indexes(TABLE)}


def upgrade() -> None:
    connection = op.get_bind()
    if not inspect(connection).has_table(TABLE):
        return
    existing = _index_names(connection)
    for name, columns in INDEXES.items():
        if name not in existing:
            op.create_index(name, TABLE, columns, unique=False)


def downgrade() -> None:
    existing = _index_names(op.get_bind())
    for name in reversed(list(INDEXES)):
        if name in existing:
            op.drop_index(name, table_name=TABLE)
