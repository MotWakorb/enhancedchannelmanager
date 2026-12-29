"""W3-follow-up A (enhancedchannelmanager-t44t2): scheduled-task journal
attribution.

Scheduled/background tasks run with NO HTTP request, so the actor-source
middleware (``main.py``) never fires and their ``journal.log_entry`` rows would
land with ``mutation_source=NULL``. The task engine therefore stamps the
``"scheduler"`` actor at its single execution chokepoint
(``TaskEngine._execute_task``) for runs whose ``triggered_by == "scheduled"``,
via the same contextvar the middleware uses, so EVERY journal call made inside a
scheduled run picks it up automatically.

These tests drive the chokepoint directly (no real task registry / DB) and
assert:

* (scheduler)    a journal call made inside a scheduled run records "scheduler"
* (explicit-wins) an explicit ``mutation_source="auto_creation"`` call inside a
  scheduled run still records "auto_creation" — explicit beats the contextvar
* (no-context)   outside any scheduled run the source stays None (legacy/NULL)
* (no-leak)      the contextvar is reset after the job, even on exception
* (manual)       a ``triggered_by="manual"`` run does NOT stamp "scheduler"
  (the HTTP middleware owns ui/mcp_ai attribution for those)
"""
import asyncio

import journal
from task_engine import _scheduler_mutation_source_scope


def _run_isolated(coro):
    """Run ``coro`` to completion on a private loop, leaving the thread's
    current event loop exactly as it was.

    ``asyncio.run`` installs its loop as the current one and, on exit, sets the
    current loop to ``None``. Any later test that calls
    ``asyncio.get_event_loop()`` then fails with "There is no current event
    loop" (bead enhancedchannelmanager-wf6dq.4: 9 of 17 failures for this file
    followed by ``test_event_sync_dummy_epg.py``, 254 of 256 in a reverse-order
    run). ``new_event_loop`` never touches the current-loop slot.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _capture_resolved_source():
    """Resolve what ``journal.log_entry`` (no explicit source) would persist."""
    return journal._resolve_mutation_source(None)


class TestSchedulerMutationSourceScope:
    def test_scheduled_run_stamps_scheduler(self):
        # Inside the scope opened for a scheduled run, an implicit journal call
        # resolves to "scheduler".
        captured = {}

        async def body():
            captured["inside"] = _capture_resolved_source()

        async def run():
            with _scheduler_mutation_source_scope("scheduled"):
                await body()

        _run_isolated(run())
        assert captured["inside"] == journal.MUTATION_SOURCE_SCHEDULER

    def test_explicit_auto_creation_wins_over_scheduler(self):
        # An auto-creation run triggered BY the scheduler journals its channel
        # mutations with an explicit "auto_creation" source; explicit must win
        # over the scheduler contextvar.
        captured = {}

        async def run():
            with _scheduler_mutation_source_scope("scheduled"):
                captured["explicit"] = journal._resolve_mutation_source(
                    journal.MUTATION_SOURCE_AUTO_CREATION
                )
                captured["implicit"] = journal._resolve_mutation_source(None)

        _run_isolated(run())
        assert captured["explicit"] == journal.MUTATION_SOURCE_AUTO_CREATION
        assert captured["implicit"] == journal.MUTATION_SOURCE_SCHEDULER

    def test_outside_any_run_source_is_none(self):
        # No scheduled scope, no HTTP request -> NULL (legacy/unknown actor).
        assert _capture_resolved_source() is None

    def test_contextvar_reset_after_scope(self):
        async def run():
            with _scheduler_mutation_source_scope("scheduled"):
                pass
            return _capture_resolved_source()

        assert _run_isolated(run()) is None

    def test_contextvar_reset_after_scope_on_exception(self):
        async def run():
            try:
                with _scheduler_mutation_source_scope("scheduled"):
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            return _capture_resolved_source()

        assert _run_isolated(run()) is None

    def test_manual_run_does_not_stamp_scheduler(self):
        # Manual/API runs carry an HTTP request whose middleware already set
        # ui/mcp_ai; the engine must NOT override that with "scheduler".
        captured = {}

        async def run():
            with _scheduler_mutation_source_scope("manual"):
                captured["inside"] = _capture_resolved_source()

        _run_isolated(run())
        assert captured["inside"] is None

    def test_api_run_does_not_stamp_scheduler(self):
        captured = {}

        async def run():
            with _scheduler_mutation_source_scope("api"):
                captured["inside"] = _capture_resolved_source()

        _run_isolated(run())
        assert captured["inside"] is None

    def test_manual_run_preserves_existing_source(self):
        # If a request already stamped "ui" (middleware), a manual run inside it
        # leaves it intact.
        token = journal.set_mutation_source(journal.MUTATION_SOURCE_UI)
        try:
            captured = {}

            async def run():
                with _scheduler_mutation_source_scope("manual"):
                    captured["inside"] = _capture_resolved_source()

            _run_isolated(run())
            assert captured["inside"] == journal.MUTATION_SOURCE_UI
        finally:
            journal.reset_mutation_source(token)


class TestEventLoopIsolation:
    """This file must not change the thread's current event loop
    (bead enhancedchannelmanager-wf6dq.4)."""

    # Each probe runs in a fresh interpreter: asserting on, or restoring, the
    # event-loop slot in-process would itself change the state every later
    # test inherits (``set_event_loop(None)`` marks the slot as deliberately
    # empty, which is the failure being guarded).
    _PROBE = (
        "import asyncio\n"
        "from tests.unit.test_t44t2_scheduler_actor import _run_isolated\n"
        "async def noop():\n"
        "    return 1\n"
        "{runner}(noop())\n"
        "asyncio.get_event_loop()\n"
    )

    @classmethod
    def _probe(cls, runner):
        import subprocess
        import sys
        from pathlib import Path

        return subprocess.run(
            [sys.executable, "-W", "ignore", "-c", cls._PROBE.format(runner=runner)],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
        )

    def test_get_event_loop_still_works_after_a_scheduler_scope_run(self):
        done = self._probe("_run_isolated")
        assert done.returncode == 0, done.stderr

    def test_asyncio_run_is_what_clears_the_current_loop(self):
        """Negative control: the probe can fail. ``asyncio.run`` leaves no
        current loop, which is the bug ``_run_isolated`` avoids."""
        done = self._probe("asyncio.run")
        assert done.returncode != 0
        assert "no current event loop" in done.stderr
