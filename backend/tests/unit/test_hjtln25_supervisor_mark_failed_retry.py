"""The background-run supervisor retries marking its run failed
(bead enhancedchannelmanager-hjtln.25, path 3).

``_supervise_background_pipeline`` marks the pre-created row ``failed`` when
the run raises or is cancelled. That write can itself fail, typically with
SQLite's "database is locked" while another writer holds the database. It
was tried once; if it raised, the row stayed ``running`` (and so could not be
rolled back, bead hjtln.22) until the next restart, and the exception was
left on a task nobody awaited.

It is now tried up to ``_MARK_FAILED_ATTEMPTS`` times with a short backoff,
then logged at WARNING with the execution id. The first attempt runs before
any await, so a second cancellation cannot skip it.
"""
import asyncio
import logging

import pytest
from sqlalchemy.exc import OperationalError

from routers import channel_pipeline as router
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import db  # noqa: F401 - fixture

LOCKED = OperationalError("UPDATE", {}, Exception("database is locked"))


@pytest.fixture
def marks(monkeypatch):
    """Record each mark attempt; fail the first ``failures`` of them."""
    state = {"calls": [], "failures": 0}

    def fake_mark(execution_id, error, **kwargs):
        state["calls"].append((execution_id, type(error).__name__))
        if len(state["calls"]) <= state["failures"]:
            raise LOCKED

    monkeypatch.setattr(router, "_mark_execution_failed", fake_mark)
    monkeypatch.setattr(router, "_MARK_FAILED_RETRY_DELAYS", (0, 0, 0), raising=False)
    return state


async def _raises():
    raise RuntimeError("pipeline blew up")


@pytest.mark.asyncio
async def test_a_locked_database_is_retried_until_the_mark_lands(marks):
    marks["failures"] = 2

    task = router._supervise_background_pipeline(_raises(), execution_id=41, label="run")
    await task

    assert marks["calls"] == [(41, "RuntimeError")] * 3


@pytest.mark.asyncio
async def test_the_retries_are_bounded_and_end_in_a_warning(marks, caplog):
    marks["failures"] = 99

    with caplog.at_level(logging.WARNING, logger=router.logger.name):
        task = router._supervise_background_pipeline(_raises(), execution_id=42, label="run")
        await task  # the supervisor itself does not raise

    assert len(marks["calls"]) == router._MARK_FAILED_ATTEMPTS
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("42" in r.getMessage() and "running" in r.getMessage() for r in warnings)


@pytest.mark.asyncio
async def test_a_cancelled_run_is_retried_and_still_re_raises(marks):
    marks["failures"] = 1
    started = asyncio.Event()

    async def blocks():
        started.set()
        await asyncio.Event().wait()

    task = router._supervise_background_pipeline(blocks(), execution_id=43, label="run")
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert marks["calls"] == [(43, "RuntimeError")] * 2


def _row(db, status):
    from datetime import datetime

    from models import ChannelPipelineExecution

    session = db()
    try:
        row = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status=status,
            started_at=datetime.utcnow(),
        )
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def _stored(db, execution_id):
    from models import ChannelPipelineExecution

    session = db()
    try:
        row = session.get(ChannelPipelineExecution, execution_id)
        return row.status, row.error_message
    finally:
        session.close()


class TestOnlyAnUnfinishedRowIsMarked:
    """DI25-1: the real ``_mark_execution_failed`` behind the retry touches a
    row only while it is still 'running'. A run whose finalization committed
    'completed' and then raised (e.g. its rule-stats write hit "database is
    locked") must keep 'completed'."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed", "completed_with_errors", "capped", "rolled_back"])
    async def test_a_finished_row_keeps_its_status(self, db, status):
        execution_id = _row(db, status)

        assert await router._mark_execution_failed_with_retry(
            execution_id, RuntimeError("database is locked"),
        ) is True

        assert _stored(db, execution_id) == (status, None)

    @pytest.mark.asyncio
    async def test_a_running_row_is_marked_failed(self, db):
        execution_id = _row(db, "running")

        await router._mark_execution_failed_with_retry(execution_id, RuntimeError("boom"))

        status, message = _stored(db, execution_id)
        assert status == "failed"
        assert "boom" in message


@pytest.mark.asyncio
async def test_a_mark_that_lands_first_time_is_tried_once(marks):
    task = router._supervise_background_pipeline(_raises(), execution_id=44, label="run")
    await task

    assert marks["calls"] == [(44, "RuntimeError")]
