"""Ordered test pairs for the per-test event loop (enhancedchannelmanager-9lwaq).

Not collected by a normal run: the name does not match ``test_*.py``.
``test_9lwaq_test_event_loop_isolation.py`` runs each class below in a child
pytest process, serially and in file order, so test_1 always runs before
test_2 in the same process whatever xdist does with the outer run
(enhancedchannelmanager-abvvq). The child process loads the real
``tests/conftest.py``, so these pairs exercise the real fixture.

In each pair, test_1 breaks the loop slot the way some real test once did,
and test_2 checks that the break did not carry over.
"""
from __future__ import annotations

import asyncio

import pytest


async def _answer() -> int:
    return 42


class TestAsyncioRunDoesNotLeak:
    def test_1_asyncio_run_clears_the_current_loop(self):
        assert asyncio.run(_answer()) == 42
        with pytest.raises(RuntimeError, match="no current event loop"):
            asyncio.get_event_loop()

    def test_2_next_test_still_has_a_current_loop(self):
        assert asyncio.get_event_loop().run_until_complete(_answer()) == 42


class TestClosedLoopDoesNotLeak:
    def test_1_close_the_current_loop(self):
        asyncio.get_event_loop().close()

    def test_2_next_test_gets_an_open_loop(self):
        loop = asyncio.get_event_loop()
        assert not loop.is_closed()
        assert loop.run_until_complete(_answer()) == 42


class TestLoopIsFreshPerTest:
    seen: list = []

    def test_1_record_loop(self):
        self.seen.append(asyncio.get_event_loop())

    def test_2_loop_differs_and_previous_is_closed(self):
        assert self.seen, "test_1 must run first"
        previous = self.seen[0]
        current = asyncio.get_event_loop()
        assert current is not previous
        assert previous.is_closed()


class TestLeakedTaskIsCancelled:
    """A task left pending on one test's loop must not run inside a later test."""

    ran: list = []

    def test_1_leave_a_pending_task(self):
        async def _later():
            self.ran.append("leaked")

        loop = asyncio.get_event_loop()
        loop.create_task(_later())

    def test_2_task_did_not_run_here(self):
        asyncio.get_event_loop().run_until_complete(asyncio.sleep(0))
        assert self.ran == []


class TestHigherScopeFixtureHasALoop:
    """Setup that runs outside any one test (class, module and session
    fixtures) still finds a current loop after a test ran ``asyncio.run()``."""

    def test_1_asyncio_run_clears_the_current_loop(self):
        asyncio.run(_answer())

    @pytest.fixture(scope="class")
    def class_value(self):
        return asyncio.get_event_loop().run_until_complete(_answer())

    def test_2_class_fixture_ran_on_a_loop(self, class_value):
        assert class_value == 42
