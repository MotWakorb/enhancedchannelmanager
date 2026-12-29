"""An Event Sync cleanup rollback resolves a change the run left uncertain
with its verified fresh-read inverse (bead enhancedchannelmanager-dhjgy).

A Channel Pipeline run whose Event Sync write lost its response leaves that
change ``uncertain``: nobody knows whether the write landed. Before this
bead the rollback stopped there for good (HTTP 400, "retrying stops at the
same change"), and the open uncertain row refused every later Event Sync
write on the channel.

The rollback's inverse removes, or puts back, one stream id on a fresh read
and confirms the result by reading the channel back, so it restores the
stream's pre-run state whether or not the run's write landed. The rollback
now applies it to the run's uncertain change too, and clears the uncertain
state only when the read confirms the pre-run state. When the fresh read
cannot be done, or the read-back does not match, the change stays uncertain
(and keeps blocking), and the execution lists it with the reason.

The run's uncertain change is never in the run's saved changes (the executor
records a change only when its write is confirmed), so the journal count the
rollback checks leaves it out.

Real SQLite file database, real engine and route; only Dispatcharr is faked.
"""
import json

import pytest

import channel_pipeline_engine as engine_module
from models import JournalEntry
from services import event_sync_cleanup as cleanup
from tests.services.test_event_sync_cleanup import attach
from tests.services.test_hjtln34_event_sync_cleanup_rollback_retry import (  # noqa: F401  (db is a fixture)
    EXECUTION, LEFT_BY_RUN, FlakyUpstream, _cleanup_run, _execution, _states, db,
)


class Dispatcharr(FlakyUpstream):
    """``read_fail`` channel reads raise; ``race`` writes are followed by
    another writer adding stream 99, so the read-back does not match."""

    def __init__(self):
        super().__init__()
        self.read_fail = 0
        self.race = 0

    async def get_channel(self, cid):
        if self.read_fail:
            self.read_fail -= 1
            raise ConnectionError("Dispatcharr unreachable")
        return await super().get_channel(cid)

    async def update_channel(self, cid, payload):
        result = await super().update_channel(cid, payload)
        if self.race:
            self.race -= 1
            self.channel["streams"] = [*self.channel["streams"], 99]
        return result


async def _uncertain_run(factory, *, landed: bool) -> Dispatcharr:
    """Run 2 detached stream 2 (confirmed) and attached stream 3, whose
    outcome it could not confirm: the write landed and its response was
    lost, or the write was refused before it applied."""
    upstream = Dispatcharr()
    if landed:
        await _cleanup_run(factory, upstream, uncertain_attach=True)
        assert upstream.channel["streams"] == [1, 3]
    else:
        await _cleanup_run(factory, upstream, uncertain_attach=True, refused=True)
        assert upstream.channel["streams"] == [1]
    return upstream


def _run_row_states(factory) -> list:
    """States of run 2's own rows, newest first."""
    session = factory()
    try:
        rows = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync", JournalEntry.batch_id == str(EXECUTION),
        ).order_by(JournalEntry.id.desc())
        return [json.loads(row.after_value)["state"] for row in rows]
    finally:
        session.close()


async def _channel_is_blocked(upstream) -> bool:
    """True when a later Event Sync write on channel 100 is refused because an
    open change there is unresolved. Not blocked, it attaches stream 2 (which
    every caller has off the channel), so call it only to prove a block."""
    assert 2 not in upstream.channel["streams"]
    try:
        await attach(upstream, "later", 2)
    except cleanup.PendingChangeError:
        return True
    return False


async def _later_cleanup_writes(upstream) -> None:
    """A later run's Event Sync attach on channel 100 goes through."""
    assert 3 not in upstream.channel["streams"]
    await attach(upstream, "later", 3)
    assert 3 in upstream.channel["streams"]


async def _rollback(upstream):
    return await engine_module.ChannelPipelineEngine(upstream).rollback_execution(
        EXECUTION, confirm=True,
    )


class TestTheRollbackResolvesTheUncertainChange:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("landed", [True, False], ids=["write_landed", "write_not_landed"])
    async def test_it_restores_the_pre_run_state_and_clears_the_block(self, db, landed):
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=landed)
        assert await _channel_is_blocked(upstream)

        result = await _rollback(upstream)

        assert result["success"] is True, result
        assert upstream.channel["streams"] == [1, 2]
        assert set(_states(factory).values()) == {"reverted"}
        execution = _execution(factory)
        assert execution.status == "rolled_back"
        assert execution.rollback_incomplete is False
        # The uncertain intent no longer refuses later cleanup on the channel.
        await _later_cleanup_writes(upstream)

    @pytest.mark.asyncio
    async def test_a_write_that_did_not_land_is_confirmed_by_the_fresh_read(self, db):
        # Stream 3 is not on the channel: the pre-run state already holds,
        # so the inverse writes nothing for it.
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=False)
        writes = len(upstream.writes)

        result = await _rollback(upstream)

        assert result["success"] is True, result
        assert upstream.writes[writes:] == [{"streams": [1, 2]}]


class TestItStaysBlockedWhenItCannotBeConfirmed:

    @pytest.mark.asyncio
    async def test_a_failed_fresh_read_keeps_it_uncertain_and_lists_why(self, db):
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=True)
        writes = len(upstream.writes)
        upstream.read_fail = 1

        result = await _rollback(upstream)

        assert result["success"] is False
        assert result["retryable"] is True
        assert result["rollback_incomplete"] is True
        left = [{**LEFT_BY_RUN[0], "uncertain": True, "uncertainReason": "fresh_read_failed"},
                LEFT_BY_RUN[1]]
        assert result["streams_not_restored"] == left
        assert _execution(factory).get_rollback_not_reverted()["streams_not_restored"] == left
        assert len(upstream.writes) == writes
        assert _run_row_states(factory) == ["uncertain", "confirmed"]
        assert await _channel_is_blocked(upstream)

        retry = await _rollback(upstream)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 2]
        await _later_cleanup_writes(upstream)

    @pytest.mark.asyncio
    async def test_a_read_back_mismatch_keeps_it_uncertain_and_lists_why(self, db):
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=True)
        upstream.race = 1

        result = await _rollback(upstream)

        assert result["success"] is False
        assert result["retryable"] is True
        left = [{**LEFT_BY_RUN[0], "uncertain": True, "uncertainReason": "verification_mismatch"},
                LEFT_BY_RUN[1]]
        assert result["streams_not_restored"] == left
        assert _execution(factory).get_rollback_not_reverted()["streams_not_restored"] == left
        assert _run_row_states(factory) == ["uncertain", "confirmed"]
        assert await _channel_is_blocked(upstream)

        # The other writer's stream 99 stays; the retry resumes the inverse.
        retry = await _rollback(upstream)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 99, 2]
        await _later_cleanup_writes(upstream)

    @pytest.mark.asyncio
    async def test_a_changed_channel_identity_is_not_called_retryable(self, db, async_client):
        # Channel 100 was deleted and recreated: a retry would stop at the
        # same check, so the route answers 400 naming the change and why.
        from unittest.mock import patch
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=True)
        upstream.channel["uuid"] = "00000000-0000-4000-8000-000000000000"
        writes = len(upstream.writes)
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert "could not confirm (stream 3 on " in detail
        assert "no longer the channel the run changed" in detail
        assert "retrying stops at the same change" in detail
        execution = _execution(factory)
        assert execution.rollback_incomplete is True
        assert execution.get_rollback_not_reverted()["streams_not_restored"][0] == {
            **LEFT_BY_RUN[0], "uncertain": True, "uncertainReason": "identity_changed",
        }
        assert len(upstream.writes) == writes
        assert _run_row_states(factory) == ["uncertain", "confirmed"]

    @pytest.mark.asyncio
    async def test_a_failed_read_answers_200_with_the_list(self, db, async_client):
        from unittest.mock import patch
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=True)
        upstream.read_fail = 1
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["retryable"] is True
        assert body["streams_not_restored"][0]["uncertainReason"] == "fresh_read_failed"


class TestTheReplayCompensationDoesNotResolve:

    @pytest.mark.asyncio
    async def test_rollback_batch_without_resolve_still_stops(self, db):
        # The prepared-plan replay compensates right after its own write
        # failed, while that write may still land; it keeps the old stop.
        factory, _ = db
        upstream = await _uncertain_run(factory, landed=True)
        writes = len(upstream.writes)

        result = await cleanup.rollback_batch(upstream, str(EXECUTION))

        assert result["success"] is False
        assert result["error"] == "uncertain_cleanup_outcome"
        assert len(upstream.writes) == writes
