"""GH #1206 / bead hzhg3: a clean stop must not trip the run-on-refresh breaker.

Covers, against the real crash sentinel and a real (in-memory) database:

- Graceful shutdown with a Channel Pipeline run in flight records the run as
  ``interrupted`` and only then writes the clean-shutdown marker. The next
  startup leaves the breaker alone.
- A hard crash (no marker) still abandons the run and trips the breaker.
- A marker left over from an earlier clean shutdown cannot hide a later
  crash: a run that started after the marker is still a crash.
- A fresh trip raises exactly one notification that names the breaker, the
  reason, and how to reset it. An already-tripped breaker raises none.
- The recurring "skipped" notification names the breaker, the reason, the
  reset action and the paused rules by name.
"""
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

# Imported before any database.get_session patch (bead wf6dq.17).
import channel_pipeline_engine  # noqa: F401
import task_engine  # noqa: F401
import tasks.channel_pipeline  # noqa: F401

import clean_shutdown
from models import ChannelPipelineExecution, ChannelPipelineRule
from task_engine import (
    TaskEngine,
    _abandon_orphaned_auto_creation_executions,
    _interrupt_unfinished_pipeline_runs,
    _reconcile_orphaned_auto_creation_executions,
)

RESET_PATH = "/api/channel-pipeline/reset-circuit-breaker"


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, expire_on_commit=False)


@pytest.fixture
def marker(tmp_path):
    """Point the marker at a per-test path."""
    path = tmp_path / clean_shutdown.MARKER_FILENAME
    with patch("clean_shutdown.marker_path", return_value=path):
        yield path


def _settings(disabled=False):
    return MagicMock(auto_creation_run_on_refresh_disabled=disabled)


def _add_run(session, *, status="running", started_at=None, triggered_by="m3u_refresh"):
    execution = ChannelPipelineExecution(
        mode="execute", triggered_by=triggered_by,
        started_at=started_at or datetime.utcnow(), status=status,
    )
    session.add(execution)
    session.commit()
    return execution.id


def _status(session_factory, execution_id):
    session = session_factory()
    try:
        row = session.get(ChannelPipelineExecution, execution_id)
        return row.status, row.error_message, row.completed_at
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Marker file
# ---------------------------------------------------------------------------
class TestMarker:
    def test_round_trip_consumes_marker(self, marker):
        when = datetime(2026, 12, 10, 4, 0, 36)
        assert clean_shutdown.write_marker(when) is True
        assert marker.exists()
        assert clean_shutdown.consume_marker() == when
        assert not marker.exists()
        # Honoured by one startup only.
        assert clean_shutdown.consume_marker() is None

    def test_absent_marker_is_none(self, marker):
        assert clean_shutdown.consume_marker() is None

    def test_malformed_marker_is_ignored_and_removed(self, marker):
        marker.write_text("{not json", encoding="utf-8")
        assert clean_shutdown.consume_marker() is None
        assert not marker.exists()

    def test_write_failure_reports_false(self, tmp_path):
        missing_dir = tmp_path / "missing" / clean_shutdown.MARKER_FILENAME
        assert clean_shutdown.write_marker(datetime.utcnow(), path=missing_dir) is False


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------
class TestGracefulShutdown:
    @pytest.mark.asyncio
    async def test_clean_stop_with_run_in_flight_records_interrupted_and_marker(
        self, session_factory, marker,
    ):
        session = session_factory()
        running_id = _add_run(session)
        pending_id = _add_run(session, status="pending")
        done_id = _add_run(session, status="completed")
        session.close()

        engine = TaskEngine()
        engine._running = True
        with patch("task_engine.get_session", side_effect=session_factory):
            await engine.stop()

        status, message, completed_at = _status(session_factory, running_id)
        assert status == "interrupted"
        assert "shut down" in message
        assert completed_at is not None
        assert _status(session_factory, pending_id)[0] == "interrupted"
        assert _status(session_factory, done_id)[0] == "completed"
        assert marker.exists()

    @pytest.mark.asyncio
    async def test_runs_are_recorded_before_waiting_for_active_tasks(
        self, session_factory, marker,
    ):
        """Docker's 10 s stop timeout can kill ECM during the wait, so the run
        and the marker must already be on disk when the wait starts."""
        session = session_factory()
        running_id = _add_run(session)
        session.close()

        engine = TaskEngine()
        engine._running = True
        engine._active_tasks.add("auto_creation")
        seen = {}

        async def fake_sleep(_seconds):
            seen["status"] = _status(session_factory, running_id)[0]
            seen["marker"] = marker.exists()
            engine._active_tasks.clear()

        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("task_engine.asyncio.sleep", side_effect=fake_sleep):
            await engine.stop()

        assert seen == {"status": "interrupted", "marker": True}

    @pytest.mark.asyncio
    async def test_no_marker_when_runs_cannot_be_recorded(self, marker):
        engine = TaskEngine()
        engine._running = True
        broken = MagicMock(side_effect=RuntimeError("database is locked"))
        with patch("task_engine.get_session", broken):
            await engine.stop()
        assert not marker.exists()

    @pytest.mark.asyncio
    async def test_app_shutdown_records_runs_before_anything_that_can_block(self):
        """main.shutdown_event must call begin_engine_shutdown first: stopping
        the HTTPS child alone can block for 10 s, Docker's whole stop budget."""
        import main

        order = []

        def recorder(name):
            async def record():
                order.append(name)
            return record

        with patch("task_engine.begin_engine_shutdown", new=recorder("begin")), \
             patch("tls.https_server.stop_https_server", new=recorder("https")), \
             patch("task_engine.stop_engine", new=recorder("stop")), \
             patch("services.version_check.stop_version_check_loop"), \
             patch("tls.renewal.renewal_manager"), \
             patch("alert_methods.flush_pending_alerts", new=AsyncMock()), \
             patch("concurrency.shutdown_cpu_pool"), \
             patch("main.get_tracker", return_value=None), \
             patch("main.get_prober", return_value=None):
            await main.shutdown_event()

        assert order == ["begin", "https", "stop"]

    @pytest.mark.asyncio
    async def test_https_subprocess_shutdown_records_nothing(self, session_factory, marker):
        """The HTTPS child runs main:app with ECM_HTTPS_SUBPROCESS=1 and is
        stopped on its own (TLS restart, renewal). Its shutdown must not mark
        the main process's live runs interrupted or vouch for them."""
        from task_engine import begin_engine_shutdown

        session = session_factory()
        running_id = _add_run(session)
        session.close()

        with patch.dict(os.environ, {"ECM_HTTPS_SUBPROCESS": "1"}), \
             patch("task_engine.get_engine", return_value=TaskEngine()), \
             patch("task_engine.get_session", side_effect=session_factory):
            await begin_engine_shutdown()

        assert _status(session_factory, running_id)[0] == "running"
        assert not marker.exists()

    @pytest.mark.asyncio
    async def test_active_task_wait_is_bounded(self, session_factory, marker):
        """A task that never finishes must not hold the shutdown hook past
        the active-task grace (the rest of the hook still has to run inside
        Docker's stop window)."""
        from clean_shutdown import ACTIVE_TASK_GRACE_SECONDS

        engine = TaskEngine()
        engine._running = True
        engine._active_tasks.add("m3u_refresh")
        clock = {"now": datetime(2026, 12, 10, 4, 0, 0)}

        async def fake_sleep(seconds):
            clock["now"] += timedelta(seconds=seconds)

        class FakeDatetime(datetime):
            @classmethod
            def utcnow(cls):
                return clock["now"]

        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("task_engine.asyncio.sleep", side_effect=fake_sleep), \
             patch("task_engine.datetime", FakeDatetime):
            start = clock["now"]
            await engine.stop()
        waited = (clock["now"] - start).total_seconds()
        assert waited <= ACTIVE_TASK_GRACE_SECONDS + 1

    def test_interrupt_returns_none_on_failure(self):
        session = MagicMock()
        session.query.side_effect = RuntimeError("boom")
        assert _interrupt_unfinished_pipeline_runs(session=session) is None


# ---------------------------------------------------------------------------
# Startup sentinel
# ---------------------------------------------------------------------------
class TestHTTPSStopIsBounded:
    @pytest.mark.asyncio
    async def test_unresponsive_https_child_is_killed_within_budget(self):
        import signal
        import subprocess

        from clean_shutdown import HTTPS_KILL_WAIT_SECONDS, HTTPS_STOP_WAIT_SECONDS
        from tls.https_server import HTTPSServerManager

        manager = HTTPSServerManager()
        process = MagicMock(pid=4242)
        process.poll.return_value = None
        waits = []

        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired("uvicorn", timeout)
            return 0

        process.wait.side_effect = wait
        manager._process = process
        with patch("tls.https_server.os.getpgid", return_value=4242), \
             patch("tls.https_server.os.killpg") as killpg:
            assert await manager.stop() is True

        assert waits == [HTTPS_STOP_WAIT_SECONDS, HTTPS_KILL_WAIT_SECONDS]
        assert [c.args[1] for c in killpg.call_args_list] == [signal.SIGTERM, signal.SIGKILL]


class TestStartupSentinel:
    @pytest.mark.asyncio
    async def test_restart_after_clean_stop_does_not_trip(self, session_factory, marker):
        session = session_factory()
        running_id = _add_run(session)
        session.close()

        stopping = TaskEngine()
        stopping._running = True
        with patch("task_engine.get_session", side_effect=session_factory):
            await stopping.stop()

        starting = TaskEngine()
        notify = AsyncMock()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save, \
             patch("services.notification_service.create_notification_internal", new=notify):
            await starting._reconcile_pipeline_runs_at_startup()

        save.assert_not_called()
        notify.assert_not_awaited()
        assert _status(session_factory, running_id)[0] == "interrupted"
        assert not marker.exists()

    def test_marker_covers_run_still_running_at_startup(self, test_session):
        """A run that rewrote its row after the shutdown sweep is still from the
        cleanly stopped process: interrupted, no trip."""
        started = datetime.utcnow() - timedelta(minutes=3)
        running_id = _add_run(test_session, started_at=started)

        with patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save:
            outcome = _reconcile_orphaned_auto_creation_executions(
                session=test_session, clean_shutdown_at=started + timedelta(minutes=1),
            )

        save.assert_not_called()
        assert outcome.interrupted == 1
        assert outcome.abandoned == 0
        assert outcome.tripped is False
        test_session.expire_all()
        row = test_session.get(ChannelPipelineExecution, running_id)
        assert row.status == "interrupted"
        assert "circuit breaker was not tripped" in row.error_message

    def test_hard_crash_without_marker_trips(self, test_session):
        running_id = _add_run(test_session)
        with patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save:
            outcome = _reconcile_orphaned_auto_creation_executions(
                session=test_session, clean_shutdown_at=None,
            )
        save.assert_called_once()
        assert outcome.abandoned == 1
        assert outcome.tripped is True
        test_session.expire_all()
        assert test_session.get(ChannelPipelineExecution, running_id).status == "abandoned"

    def test_stale_marker_then_crash_still_trips(self, test_session):
        """The marker came from a clean stop an hour before this run started;
        the run then died in a crash. The marker must not mask it."""
        stale_shutdown = datetime.utcnow() - timedelta(hours=1)
        running_id = _add_run(test_session, started_at=datetime.utcnow())
        with patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save:
            outcome = _reconcile_orphaned_auto_creation_executions(
                session=test_session, clean_shutdown_at=stale_shutdown,
            )
        save.assert_called_once()
        assert outcome.tripped is True
        test_session.expire_all()
        assert test_session.get(ChannelPipelineExecution, running_id).status == "abandoned"

    @pytest.mark.asyncio
    async def test_marker_consumed_so_next_crash_trips(self, session_factory, marker):
        """Clean stop, clean start, then a crash: the second boot sees no marker."""
        clean_shutdown.write_marker(datetime.utcnow() + timedelta(hours=1))
        first = TaskEngine()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings"), \
             patch("services.notification_service.create_notification_internal", new=AsyncMock()):
            await first._reconcile_pipeline_runs_at_startup()
        assert not marker.exists()

        session = session_factory()
        running_id = _add_run(session)
        session.close()

        second = TaskEngine()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save, \
             patch("services.notification_service.create_notification_internal", new=AsyncMock()):
            await second._reconcile_pipeline_runs_at_startup()
        save.assert_called_once()
        assert _status(session_factory, running_id)[0] == "abandoned"

    def test_legacy_wrapper_still_counts_reconciled_rows(self, test_session):
        _add_run(test_session)
        with patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings"):
            assert _abandon_orphaned_auto_creation_executions(session=test_session) == 1


# ---------------------------------------------------------------------------
# Trip notification
# ---------------------------------------------------------------------------
class TestTripNotification:
    @pytest.mark.asyncio
    async def test_trip_raises_one_notification_with_reset_guidance(
        self, session_factory, marker,
    ):
        session = session_factory()
        _add_run(session, started_at=datetime(2026, 12, 10, 3, 57, 6))
        rule = ChannelPipelineRule(
            name="Live Sports", enabled=True, run_on_refresh=True,
            conditions="[]", actions="[]",
        )
        session.add(rule)
        session.commit()
        session.close()

        engine = TaskEngine()
        notify = AsyncMock()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("database.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings"), \
             patch("services.notification_service.create_notification_internal", new=notify):
            await engine._reconcile_pipeline_runs_at_startup()

        notify.assert_awaited_once()
        kwargs = notify.await_args.kwargs
        assert kwargs["notification_type"] == "warning"
        assert kwargs["send_alerts"] is True
        assert kwargs["alert_category"] == "channel_pipeline"
        assert "circuit breaker" in kwargs["title"].lower()
        message = kwargs["message"]
        assert "circuit breaker" in message
        assert "without a clean shutdown" in message
        assert "Channel Pipeline tab" in message
        assert RESET_PATH in message
        assert "Live Sports" in message
        assert "2026-12-10 03:57 UTC" in message
        # Names, not ID numbers.
        assert "#" not in message

    @pytest.mark.asyncio
    async def test_already_tripped_breaker_raises_no_notification(
        self, session_factory, marker,
    ):
        session = session_factory()
        _add_run(session)
        session.close()

        engine = TaskEngine()
        notify = AsyncMock()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings(disabled=True)), \
             patch("config.save_settings") as save, \
             patch("services.notification_service.create_notification_internal", new=notify):
            await engine._reconcile_pipeline_runs_at_startup()

        save.assert_not_called()
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_notification_without_orphaned_runs(self, session_factory, marker):
        engine = TaskEngine()
        notify = AsyncMock()
        with patch("task_engine.get_session", side_effect=session_factory), \
             patch("config.get_settings", return_value=_settings()), \
             patch("config.save_settings") as save, \
             patch("services.notification_service.create_notification_internal", new=notify):
            await engine._reconcile_pipeline_runs_at_startup()
        save.assert_not_called()
        notify.assert_not_awaited()


# ---------------------------------------------------------------------------
# Skipped notification wording
# ---------------------------------------------------------------------------
class TestSkippedNotification:
    """The breaker's "Skipped" notification: in-app only, and only when a
    refresh was due and the run would otherwise have fired, once per refresh."""

    REFRESH = "2026-01-02T00:00:00+00:00"
    CONSUMED = "2026-01-01T00:00:00+00:00"

    def _settings(self, *, refresh=REFRESH, consumed=CONSUMED, disabled=True):
        return MagicMock(
            auto_creation_run_on_refresh_disabled=disabled,
            last_m3u_refresh_completed_at=refresh,
            last_auto_creation_consumed_refresh_at=consumed,
        )

    @staticmethod
    def _rules(*names):
        rules = []
        for index, name in enumerate(names, start=1):
            rule = MagicMock(id=index)
            rule.name = name
            rules.append(rule)
        return rules

    async def _tick(self, task, settings, rules):
        with patch.dict(os.environ, {}, clear=False), \
             patch("tasks.channel_pipeline.get_settings", return_value=settings), \
             patch("tasks.channel_pipeline.save_settings") as save, \
             patch("tasks.channel_pipeline._query_refresh_rules",
                   return_value=(rules, [], [])), \
             patch("database.get_session", return_value=MagicMock()), \
             patch("services.notification_service.create_notification_internal",
                   new=AsyncMock()) as notify, \
             patch("journal.log_entry"):
            os.environ.pop("ECM_DISABLE_RUN_ON_REFRESH", None)
            result = await task.execute()
        return result, notify, save

    @staticmethod
    def _task():
        from tasks.channel_pipeline import ChannelPipelineTask

        task = ChannelPipelineTask()
        task._enabled = True
        return task

    @pytest.mark.asyncio
    async def test_skipped_notification_names_breaker_reason_and_reset(self):
        result, notify, save = await self._tick(
            self._task(), self._settings(), self._rules("Live Sports", "News"),
        )

        assert result.details.get("skipped") is True
        notify.assert_awaited_once()
        kwargs = notify.await_args.kwargs
        assert "circuit breaker" in kwargs["title"].lower()
        message = kwargs["message"]
        assert "circuit breaker" in message
        assert "without a clean shutdown" in message
        assert "Channel Pipeline tab" in message
        assert RESET_PATH in message
        assert "Live Sports, News" in message
        assert "out-of-memory" in message

    @pytest.mark.asyncio
    async def test_skipped_notification_is_in_app_only(self):
        """The one trip notification is the only alert-method send."""
        _result, notify, _save = await self._tick(
            self._task(), self._settings(), self._rules("Live Sports"),
        )
        assert notify.await_args.kwargs["send_alerts"] is False

    @pytest.mark.asyncio
    async def test_no_skipped_notification_when_no_refresh_is_due(self):
        _result, notify, _save = await self._tick(
            self._task(),
            self._settings(refresh=self.CONSUMED, consumed=self.CONSUMED),
            self._rules("Live Sports"),
        )
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_skipped_notification_when_no_rule_would_run(self):
        _result, notify, _save = await self._tick(
            self._task(), self._settings(), [],
        )
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_skipped_notification_per_refresh(self):
        task = self._task()
        rules = self._rules("Live Sports")
        _r, first, _s = await self._tick(task, self._settings(), rules)
        _r, second, _s = await self._tick(task, self._settings(), rules)
        _r, third, _s = await self._tick(
            task, self._settings(refresh="2026-01-03T00:00:00+00:00"), rules,
        )
        first.assert_awaited_once()
        second.assert_not_awaited()
        third.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_suppressed_refresh_stays_pending_for_after_reset(self):
        """The watermark is not consumed while the breaker skips the run, so
        the refresh still fires on the first tick after a reset."""
        _result, _notify, save = await self._tick(
            self._task(), self._settings(), self._rules("Live Sports"),
        )
        save.assert_not_called()
