"""A run whose ``run_pipeline`` raises does not stay 'running'
(bead enhancedchannelmanager-hjtln.25, path 2).

When no caller supplies an ``execution_id``, ``run_pipeline`` creates the
execution row itself, part-way through, and finalizes it only on success.
The scheduled "all rules" run (``_run_broad_schedule``) and the post-refresh
run (``_run_post_refresh_pipeline``) never supply one, so they cannot know
the row's id, and when the pipeline raised, nothing marked it. Because a
running run cannot be rolled back (bead hjtln.22), the run could not be
reverted until the next restart.

The engine now marks a row it created itself ``failed`` when the run raises
or is cancelled after creating it, then re-raises. A row the caller supplied
stays the caller's to finalize: the router supervisor and the selected
schedule both do that, and the selected schedule needs the row still
``running`` to record its per-rule outcomes.

These tests use the real engine and the real task paths against the test
database. Only the pipeline passes are faked.
"""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution
from tasks.channel_pipeline import ChannelPipelineTask
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import db  # noqa: F401 - fixture


def _rule():
    rule = MagicMock()
    rule.id = 1
    rule.name = "Sports"
    rule.is_event_sync.return_value = False
    return rule


def _engine(failure):
    """An engine whose stream-processing pass raises ``failure``."""
    engine = ChannelPipelineEngine(MagicMock())
    engine._load_existing_data = AsyncMock()
    engine._load_rules = AsyncMock(return_value=[_rule()])
    engine._detect_disabled_normalization_group_warnings = AsyncMock(return_value=[])
    engine._fetch_streams = AsyncMock(return_value=[])
    engine._apply_global_filters = AsyncMock(return_value=([], []))
    engine._capture_snapshot = AsyncMock()
    engine._process_streams = AsyncMock(side_effect=failure)
    return engine


def _finished_results():
    """What a clean stream-processing pass returns: nothing to do."""
    return {
        "streams_evaluated": 0, "streams_matched": 0, "channels_created": 0,
        "channels_updated": 0, "groups_created": 0, "streams_merged": 0,
        "streams_skipped": 0, "created_entities": [], "modified_entities": [],
        "execution_log": [], "failed_actions": [],
    }


def _runs(db):
    session = db()
    try:
        return session.query(ChannelPipelineExecution).order_by(
            ChannelPipelineExecution.id
        ).all()
    finally:
        session.close()


def _precreated(db):
    session = db()
    try:
        row = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="running",
            started_at=datetime.utcnow(),
        )
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


class TestTheEngine:

    @pytest.mark.asyncio
    async def test_a_raising_run_fails_the_row_it_created(self, db):
        engine = _engine(RuntimeError("Dispatcharr went away"))

        with pytest.raises(RuntimeError, match="Dispatcharr went away"):
            await engine.run_pipeline(triggered_by="scheduled_all")

        [run] = _runs(db)
        assert run.status == "failed"
        assert run.error_message.startswith("RuntimeError")
        assert run.completed_at is not None

    @pytest.mark.asyncio
    async def test_a_cancelled_run_fails_the_row_it_created(self, db):
        engine = _engine(asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await engine.run_pipeline(triggered_by="scheduled_all")

        [run] = _runs(db)
        assert run.status == "failed"
        assert "cancel" in run.error_message.lower()

    @pytest.mark.asyncio
    async def test_a_row_already_finalized_keeps_its_status_when_the_run_raises_after(self, db):
        """DI25-1: _save_execution commits 'completed', then _update_rule_stats
        hits "database is locked". The run did finish; the row must not turn
        'failed'."""
        from sqlalchemy.exc import OperationalError

        engine = _engine(None)
        engine._process_streams = AsyncMock(return_value=_finished_results())
        engine._update_rule_stats = AsyncMock(
            side_effect=OperationalError("UPDATE", {}, Exception("database is locked"))
        )

        with pytest.raises(OperationalError):
            await engine.run_pipeline(triggered_by="scheduled_all")

        [run] = _runs(db)
        assert run.status == "completed"
        assert run.error_message is None

    @pytest.mark.asyncio
    async def test_a_row_the_caller_supplied_is_left_to_the_caller(self, db):
        execution_id = _precreated(db)
        engine = _engine(RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await engine.run_pipeline(execution_id=execution_id, triggered_by="api")

        [run] = _runs(db)
        assert run.id == execution_id
        assert run.status == "running"

    @pytest.mark.asyncio
    async def test_a_dry_run_without_a_recorded_row_writes_nothing(self, db):
        engine = _engine(RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await engine.run_pipeline(dry_run=True, record_execution=False)

        assert _runs(db) == []

    @pytest.mark.asyncio
    async def test_a_failure_to_mark_does_not_hide_the_run_error(self, db, monkeypatch):
        engine = _engine(RuntimeError("the real failure"))

        def locked():
            raise RuntimeError("database is locked")

        engine._create_execution = AsyncMock(
            return_value=ChannelPipelineExecution(id=999, status="running")
        )
        monkeypatch.setattr("channel_pipeline_engine.get_session", locked)

        with pytest.raises(RuntimeError, match="the real failure"):
            await engine.run_pipeline(triggered_by="scheduled_all")


class TestTheTaskPaths:

    @pytest.fixture
    def task_env(self, db, monkeypatch):
        monkeypatch.setattr("tasks.channel_pipeline.get_client", lambda: None)
        monkeypatch.setattr(
            "services.notification_service.create_notification_internal", AsyncMock(),
        )

        def install(engine):
            monkeypatch.setattr(
                "channel_pipeline_engine.get_channel_pipeline_engine", lambda: engine,
            )

        return install

    @pytest.mark.asyncio
    async def test_the_broad_schedule(self, db, task_env):
        task_env(_engine(RuntimeError("Dispatcharr went away")))
        task = ChannelPipelineTask()
        task.set_run_trigger("scheduled")

        with pytest.raises(RuntimeError):
            await task._run_broad_schedule()

        [run] = _runs(db)
        assert run.triggered_by == "scheduled_all"
        assert run.status == "failed"

    @pytest.mark.asyncio
    async def test_the_post_refresh_run(self, db, task_env):
        task_env(_engine(RuntimeError("Dispatcharr went away")))
        task = ChannelPipelineTask()

        result = await task._run_post_refresh_pipeline([1], ["Sports"], datetime.utcnow())

        assert result.success is False
        [run] = _runs(db)
        assert run.triggered_by == "m3u_refresh"
        assert run.status == "failed"
