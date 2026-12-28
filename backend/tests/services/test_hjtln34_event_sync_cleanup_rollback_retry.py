"""An Event Sync cleanup rollback that fails can be retried, says what it
left, and keeps what its retry needs (bead enhancedchannelmanager-hjtln.34).

A Channel Pipeline run whose Event Sync rule detaches stale streams is
rolled back surgically from its ``event_sync`` journal rows
(``services.event_sync_cleanup.rollback_batch``). Before this bead:

* a failed attempt reported only an error code, never the streams it left;
* the attempt marked the change it was inverting ``uncertain`` before its
  write, so any failure from there on (a refused write, a lost response, a
  failed bookkeeping write) made every later retry answer
  ``uncertain_cleanup_outcome`` without trying;
* the run was never flagged ``rollback_incomplete`` (bead hjtln.19), so the
  retention passes deleted its saved entities after
  ``auto_creation_blob_days`` and the retry, which counts the journal rows
  against them (``expected_count``), refused.

Now a retry resumes an inverse the rollback itself started: the inverse is
idempotent (it removes, or puts back, one stream id on a fresh read) and is
verified by a read-back, so it no longer matters whether the earlier write
landed. A change the RUN left uncertain still stops the rollback before any
write, but is listed and holds the run open rather than ageing out. Every
failed attempt lists what is left and flags the run, which keeps its saved
entities, journal rows and the rollback's own inverse rows past retention.

Real SQLite file database, real engine, real CleanupTask and startup
maintenance; only Dispatcharr is faked (the stateful ``Upstream`` of the
60r8c cleanup tests).
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session, sessionmaker

import channel_pipeline_engine as engine_module
import database
from models import ChannelPipelineExecution, ChannelPipelineRule, JournalEntry
from services import event_sync_cleanup as cleanup
from tasks.cleanup import CleanupTask
from tests.services.test_event_sync_cleanup import CONFIG, NEW, Upstream, attach

EXECUTION = 2
OLD = 120  # days: past auto_creation_blob_days (30) and journal_days (90)

#: What the run did, newest first: attached stream 3, detached stream 2.
LEFT_BY_RUN = [
    {"channelId": 100, "channelName": NEW, "streamId": 3, "reason": "remove_failed"},
    {"channelId": 100, "channelName": NEW, "streamId": 2, "reason": "restore_failed"},
]


class FlakyUpstream(Upstream):
    """``refuse`` writes raise before applying; ``lose`` writes apply and
    then raise, as when the response is lost."""

    def __init__(self):
        super().__init__()
        self.refuse = 0
        self.lose = 0

    async def update_channel(self, cid, payload):
        if self.refuse:
            self.refuse -= 1
            raise ConnectionError("upstream refused the write")
        if self.lose:
            self.lose -= 1
            self.fail = True
            try:
                return await super().update_channel(cid, payload)
            finally:
                self.fail = False
        return await super().update_channel(cid, payload)


@pytest.fixture
def db(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'hjtln34.db'}"
    engine = create_engine(url)
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(cleanup, "get_database_url", lambda: url)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(engine_module, "get_session", factory)
    with Session(engine) as session:
        session.add(ChannelPipelineRule(
            id=7, name="Events", conditions="[]", actions="[]",
            event_sync_config=json.dumps(CONFIG), created_at=datetime(2026, 9, 5),
        ))
        session.commit()
    monkeypatch.setattr(cleanup, "load_review_decisions", lambda *args: None)
    monkeypatch.setattr(cleanup, "load_exclusion_keys", lambda *args: frozenset())
    monkeypatch.setattr(cleanup.event_sync_staleness, "previous_day_names", lambda *args: {})
    yield factory, engine
    engine.dispose()


async def _cleanup_run(factory, upstream, *, uncertain_attach=False, refused=False) -> None:
    """Run 2 detaches stale stream 2 and attaches stream 3 to channel 100.

    With ``uncertain_attach`` the attach's response is lost (or, with
    ``refused``, the write raised before it applied), so the run itself left
    that change ``uncertain``. The executor records a change in the run's
    saved changes only when its write is confirmed, so that attach is not
    among them (bead dhjgy).
    """
    await attach(upstream)  # an earlier run attached stream 2
    upstream.channel["name"] = NEW
    plan = await cleanup.plan_cleanup(upstream, 7, CONFIG)
    await cleanup.apply_change(upstream, plan["operations"][0], str(EXECUTION))
    if uncertain_attach:
        if refused:
            upstream.refuse = 1
        else:
            upstream.lose = 1
        with pytest.raises(cleanup.UncertainMutationError):
            await attach(upstream, str(EXECUTION), 3)
    else:
        await attach(upstream, str(EXECUTION), 3)
    assert upstream.channel["streams"] == ([1] if refused else [1, 3])
    session = factory()
    execution = ChannelPipelineExecution(
        id=EXECUTION, mode="execute", triggered_by="api", status="completed",
        started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
    )
    execution.set_modified_entities([
        {"type": "channel", "id": 100, "previous": {"streams": [1, 2]}},
        *([] if uncertain_attach else [{"type": "channel", "id": 100, "previous": {"streams": [1]}}]),
    ])
    execution.set_event_sync_summary([{"cleanup": {"decisions": []}}])
    session.add(execution)
    session.commit()
    session.close()


def _execution(factory) -> ChannelPipelineExecution:
    session = factory()
    try:
        return session.get(ChannelPipelineExecution, EXECUTION)
    finally:
        session.close()


def _states(factory) -> dict:
    """{journal id: state} of run 2's rows and of its rollback's inverses."""
    session = factory()
    try:
        rows = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync",
            (JournalEntry.batch_id == str(EXECUTION))
            | JournalEntry.batch_id.like(f"undo:{EXECUTION}:%"),
        )
        return {row.id: json.loads(row.after_value)["state"] for row in rows}
    finally:
        session.close()


class TestTheRetryIsNotBlockedByItsOwnInverse:

    @pytest.mark.asyncio
    async def test_a_refused_inverse_write_is_listed_and_retried(self, db):
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)

        upstream.refuse = 1
        first = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)

        assert first["success"] is False
        assert first["error"] == "cleanup_rollback_failed"
        assert first["streams_not_restored"] == LEFT_BY_RUN
        assert upstream.channel["streams"] == [1, 3]

        retry = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 2]
        assert set(_states(factory).values()) == {"reverted"}

    @pytest.mark.asyncio
    async def test_a_lost_inverse_response_resolves_on_the_retry(self, db):
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)

        upstream.lose = 1
        first = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)

        assert first["success"] is False
        assert upstream.channel["streams"] == [1]  # the inverse landed
        writes = len(upstream.writes)

        retry = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 2]
        # Stream 3 was already off the channel: only stream 2 was written.
        assert upstream.writes[writes:] == [{"streams": [1, 2]}]
        assert set(_states(factory).values()) == {"reverted"}

    @pytest.mark.asyncio
    async def test_an_unrecorded_uncertain_mark_does_not_block_the_retry(self, db, monkeypatch):
        # The inverse's intent was written, then marking the run's change
        # uncertain failed: the retry found its own pending intent on the
        # channel and refused every write.
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)
        real_outcome = cleanup._outcome
        calls = []

        def fail_first_uncertain_mark(entry_id, state):
            calls.append(state)
            if state == "uncertain" and calls.count("uncertain") == 1:
                raise RuntimeError("database is locked")
            return real_outcome(entry_id, state)

        monkeypatch.setattr(cleanup, "_outcome", fail_first_uncertain_mark)
        first = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)
        assert first["success"] is False
        assert first["streams_not_restored"] == LEFT_BY_RUN

        retry = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=2)

        assert retry["success"] is True, retry
        assert upstream.channel["streams"] == [1, 2]


class TestAChangeTheRunLeftUncertain:

    @pytest.mark.asyncio
    async def test_it_stops_the_rollback_before_any_write_and_is_listed(self, db):
        # Without resolve_uncertain (the replay compensation's call); the
        # engine's rollback resolves it instead (bead dhjgy).
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream, uncertain_attach=True)
        writes = len(upstream.writes)

        result = await cleanup.rollback_batch(upstream, str(EXECUTION), expected_count=1)

        assert result["success"] is False
        assert result["error"] == "uncertain_cleanup_outcome"
        assert result["streams_not_restored"] == [
            {**LEFT_BY_RUN[0], "uncertain": True}, LEFT_BY_RUN[1],
        ]
        assert len(upstream.writes) == writes


class TestTheEngineFlagsTheRun:

    @pytest.mark.asyncio
    async def test_a_failed_attempt_flags_and_lists_and_a_retry_clears(self, db):
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)
        engine = engine_module.ChannelPipelineEngine(upstream)

        upstream.refuse = 1
        first = await engine.rollback_execution(EXECUTION, confirm=True)

        assert first["success"] is False
        assert first["retryable"] is True
        assert first["rollback_incomplete"] is True
        assert first["streams_not_restored"] == LEFT_BY_RUN
        execution = _execution(factory)
        assert execution.status == "completed"
        assert execution.rollback_incomplete is True
        assert execution.get_rollback_not_reverted()["streams_not_restored"] == LEFT_BY_RUN

        retry = await engine.rollback_execution(EXECUTION, confirm=True)

        assert retry["success"] is True, retry
        execution = _execution(factory)
        assert execution.status == "rolled_back"
        assert execution.rollback_incomplete is False
        assert upstream.channel["streams"] == [1, 2]

    @pytest.mark.asyncio
    async def test_a_run_left_uncertain_is_flagged_but_not_called_retryable(self, db):
        # The rollback resolves a run-left uncertain change (bead dhjgy)
        # unless a retry would stop at it again: here channel 100 was
        # recreated, so it is no longer the channel the run changed.
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream, uncertain_attach=True)
        upstream.channel["uuid"] = "00000000-0000-4000-8000-000000000000"

        result = await engine_module.ChannelPipelineEngine(upstream).rollback_execution(
            EXECUTION, confirm=True,
        )

        assert result["success"] is False
        assert result["retryable"] is False
        assert result["rollback_incomplete"] is True
        assert result["cleanup_error"] == "uncertain_cleanup_unresolved"
        assert "could not confirm" in result["error"]
        execution = _execution(factory)
        assert execution.status == "completed"
        assert execution.rollback_incomplete is True
        assert execution.get_rollback_not_reverted()["streams_not_restored"] == [
            {**LEFT_BY_RUN[0], "uncertain": True, "uncertainReason": "identity_changed"},
            LEFT_BY_RUN[1],
        ]


async def _cleanup_task(factory):
    task = CleanupTask()
    task.vacuum_db = False
    settings = SimpleNamespace(auto_creation_snapshot_days=30, auto_creation_snapshot_max=50)
    with patch("tasks.cleanup.get_session", return_value=factory()), \
         patch("config.get_settings", return_value=settings):
        return await task.execute()


class TestTheRetrySurvivesRetention:

    @pytest.mark.asyncio
    async def test_the_retry_finishes_after_every_purge_ran(self, db):
        # The first attempt fails after its inverse's write landed, so the
        # run's change is marked uncertain and the inverse's own intent row
        # (batch "undo:2:<id>") is the only record of what it tried.
        factory, engine = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)
        rollback = engine_module.ChannelPipelineEngine(upstream)
        upstream.lose = 1
        first = await rollback.rollback_execution(EXECUTION, confirm=True)
        assert first["rollback_incomplete"] is True

        old = datetime.utcnow() - timedelta(days=OLD)
        session = factory()
        session.execute(update(JournalEntry).values(timestamp=old))
        session.execute(
            update(ChannelPipelineExecution)
            .where(ChannelPipelineExecution.id == EXECUTION)
            .values(started_at=old, completed_at=old)
        )
        session.commit()
        session.close()

        await _cleanup_task(factory)
        database._perform_maintenance(engine)

        assert len(_execution(factory).get_modified_entities()) == 2
        retry = await rollback.rollback_execution(EXECUTION, confirm=True)

        assert retry["success"] is True, retry
        assert _execution(factory).status == "rolled_back"
        assert upstream.channel["streams"] == [1, 2]


class TestTheRoutes:

    @pytest.mark.asyncio
    async def test_a_failed_attempt_answers_200_with_its_list(self, db, async_client):
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream)
        upstream.refuse = 1
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 200, response.text
        assert response.json()["retryable"] is True
        assert response.json()["streams_not_restored"] == LEFT_BY_RUN

    @pytest.mark.asyncio
    async def test_a_rollback_stopped_at_an_uncertain_change_says_which(self, db, async_client):
        # The list stays on the execution (the execution list shows it); the
        # answer names the change it stopped at.
        factory, _ = db
        upstream = FlakyUpstream()
        await _cleanup_run(factory, upstream, uncertain_attach=True)
        upstream.channel["uuid"] = "00000000-0000-4000-8000-000000000000"
        engine = engine_module.ChannelPipelineEngine(upstream)

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            response = await async_client.post(
                f"/api/channel-pipeline/executions/{EXECUTION}/rollback?confirm=true",
            )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert "could not confirm (stream 3 on " in detail
        assert _execution(factory).rollback_incomplete is True
