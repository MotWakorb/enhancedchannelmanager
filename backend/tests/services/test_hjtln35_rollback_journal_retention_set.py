"""The journal retention holds every row a rollback reads (bead
enhancedchannelmanager-hjtln.35).

The purges keep ``models.ROLLBACK_JOURNAL_ACTION_TYPES`` rows of a held run.
That set must cover both journal readers a rollback goes through: the
Channel Pipeline replay (``ChannelPipelineEngine._JOURNAL_REPLAY_ACTION_TYPES``)
and the Event Sync cleanup rollback (``event_sync_cleanup.rollback_batch``),
which reads the run's ``merge_stream`` and ``detach_stream`` rows. The second
test builds a real cleanup batch, ages it past retention, applies the purge
predicate and then rolls the batch back.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from channel_pipeline_engine import ChannelPipelineEngine
from models import ROLLBACK_JOURNAL_ACTION_TYPES, JournalEntry, journal_purgeable
from services import event_sync_cleanup as cleanup
from tests.services.test_event_sync_cleanup import (  # noqa: F401 - db is a fixture
    CONFIG, NEW, Upstream, attach, db,
)


def test_retention_holds_every_type_the_pipeline_replay_reads():
    assert set(ChannelPipelineEngine._JOURNAL_REPLAY_ACTION_TYPES) <= set(
        ROLLBACK_JOURNAL_ACTION_TYPES
    )


@pytest.mark.asyncio
async def test_a_held_cleanup_batch_still_rolls_back_after_the_purge(db):
    upstream = Upstream()
    await attach(upstream)  # batch "1", not held
    upstream.channel["name"] = NEW
    plan = await cleanup.plan_cleanup(upstream, 7, CONFIG)
    await cleanup.apply_change(upstream, plan["operations"][0], "2")  # detach_stream
    await attach(upstream, "2", 3)  # merge_stream
    assert upstream.channel["streams"] == [1, 3]
    with Session(db) as session:
        assert {row.action_type for row in session.query(JournalEntry).filter(
            JournalEntry.batch_id == "2")} == {"merge_stream", "detach_stream"}
        session.execute(update(JournalEntry).values(
            timestamp=datetime.utcnow() - timedelta(days=120)))
        session.execute(delete(JournalEntry).where(
            JournalEntry.timestamp < datetime.utcnow() - timedelta(days=90),
            journal_purgeable([2]),
        ))
        session.commit()
        survivors = {row.batch_id for row in session.query(JournalEntry)}
    # The run that is not held lost its rows; the held one kept all of them.
    assert survivors == {"2"}

    result = await cleanup.rollback_batch(upstream, "2", expected_count=2)

    assert result["success"] is True, result
    assert upstream.channel["streams"] == [1, 2]
