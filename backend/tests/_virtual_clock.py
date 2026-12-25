"""A virtual-clock asyncio event loop for timing-shaped tests.

Some tests bound how long a run takes in capacity windows, retry delays or
timeouts. On the real clock those bounds also measure how fast the host is,
so a loaded CI runner stretches a correct run past them (beads za6ta,
wf6dq.12, bov0q). On ``VirtualClockLoop`` time moves only when every task is
waiting: the loop then jumps straight to the next timer. ``asyncio.sleep``,
``asyncio.timeout``, ``wait_for`` and ``loop.time()`` all read that one clock,
so elapsed virtual time counts the timers a run waited on, never host speed.

Two trade-offs follow, and tests that rely on this loop accept both:

- A task that blocks the thread (``time.sleep``, a synchronous stall) costs
  no virtual time, so a blocking stall is invisible to an elapsed bound here.
- A task that spins on ``await asyncio.sleep(0)`` keeps the loop busy, so the
  clock never moves and no deadline or ``wait_for`` would ever fire. The loop
  therefore counts consecutive iterations that had work ready and no timer
  wait in between, and raises ``VirtualClockSpinError`` once that count passes
  ``max_busy_iterations``, instead of hanging until the outer CI timeout
  (bead wf6dq.16).

This module must stay free of application imports.
"""

from __future__ import annotations

import asyncio

# Consecutive busy loop iterations allowed between two waits. Measured peaks
# of the scenarios that use this loop: about 230 (test_probe_run_fanout.py,
# test_live_status_blocked.py) and about 100 (test_black_screen_scan_fanout.py),
# so the cap leaves a wide margin. A spin passes it in well under a second.
DEFAULT_MAX_BUSY_ITERATIONS = 200_000


class VirtualClockSpinError(RuntimeError):
    """The virtual clock could not advance: some task never waits on a timer."""


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock moves only when no task can run."""

    def __init__(self, max_busy_iterations: int = DEFAULT_MAX_BUSY_ITERATIONS):
        super().__init__()
        self._virtual_now = 0.0
        self._busy_iterations = 0
        self.max_busy_iterations = max_busy_iterations
        select = self._selector.select

        def virtual_select(timeout=None):
            events = select(0)
            if events or timeout is None or timeout > 0:
                self._busy_iterations = 0
                if not events and timeout:
                    self._virtual_now += timeout  # idle: jump to the next timer
                elif not events:
                    events = select(0.01)  # no timer at all: wait for real I/O
                return events
            # timeout == 0: a callback is ready, so the clock cannot move.
            self._busy_iterations += 1
            if self._busy_iterations > self.max_busy_iterations:
                self._busy_iterations = 0  # let asyncio.run cancel and clean up
                raise VirtualClockSpinError(
                    f"virtual clock stuck: {self.max_busy_iterations} loop iterations in a "
                    "row had work ready and none waited on a timer, so time cannot "
                    "advance; a task is probably spinning on 'await asyncio.sleep(0)'"
                )
            return events

        self._selector.select = virtual_select

    def time(self):
        return self._virtual_now


def run_on_virtual_clock(scenario, *, max_busy_iterations: int = DEFAULT_MAX_BUSY_ITERATIONS):
    """Run ``scenario()`` (an async callable) to completion on a fresh VirtualClockLoop."""
    return asyncio.run(
        scenario(), loop_factory=lambda: VirtualClockLoop(max_busy_iterations=max_busy_iterations)
    )


async def on_virtual_clock(scenario, *, max_busy_iterations: int = DEFAULT_MAX_BUSY_ITERATIONS):
    """From a running test loop: run ``scenario()`` on a VirtualClockLoop in a worker thread."""
    return await asyncio.to_thread(
        run_on_virtual_clock, scenario, max_busy_iterations=max_busy_iterations
    )
