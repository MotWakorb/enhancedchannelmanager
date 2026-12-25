"""The virtual-clock test loop jumps idle time and fails fast on a spin (bead wf6dq.16).

Before the cap, a scenario that spun on ``await asyncio.sleep(0)`` never let
the clock move, so neither its elapsed bound nor ``wait_for`` fired and the
test hung until the outer CI timeout (QA mutation 4, killed at 120 s).
"""

import asyncio
import time

import pytest

from tests._virtual_clock import (
    DEFAULT_MAX_BUSY_ITERATIONS,
    VirtualClockSpinError,
    on_virtual_clock,
    run_on_virtual_clock,
)


def test_idle_time_jumps_to_the_next_timer():
    async def scenario():
        loop = asyncio.get_running_loop()
        await asyncio.sleep(300)
        async with asyncio.timeout(60):
            await asyncio.sleep(59)
        return loop.time()

    started = time.monotonic()
    assert run_on_virtual_clock(scenario) == 359
    # Generous hang guard, not a speed bound: 359 virtual seconds took no real wait.
    assert time.monotonic() - started < 30


def test_wait_for_deadline_fires_on_the_virtual_clock():
    async def scenario():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 5)
        return asyncio.get_running_loop().time()

    assert run_on_virtual_clock(scenario) == 5


def test_a_spin_on_sleep_zero_fails_fast_and_is_cleaned_up():
    """The spin is bounded only so that a loop without the cap returns instead of hanging."""
    spins = []

    async def spin():
        for n in range(DEFAULT_MAX_BUSY_ITERATIONS * 10):
            spins.append(n)
            await asyncio.sleep(0)
        return "spun without the clock moving"

    async def scenario():
        return await asyncio.wait_for(spin(), 5)  # never fires: time cannot move

    with pytest.raises(VirtualClockSpinError, match="asyncio.sleep"):
        run_on_virtual_clock(scenario)
    # Tripped at the cap, not after the whole bounded spin.
    assert len(spins) <= DEFAULT_MAX_BUSY_ITERATIONS + 10


def test_a_spinning_background_task_cannot_starve_the_clock():
    """A healthy main task waiting on a timer still trips the cap if another task spins."""

    async def spinner():
        while True:
            await asyncio.sleep(0)

    async def scenario():
        task = asyncio.create_task(spinner())
        try:
            await asyncio.sleep(1)
        finally:
            task.cancel()

    with pytest.raises(VirtualClockSpinError):
        run_on_virtual_clock(scenario, max_busy_iterations=1_000)


def test_bursts_of_ready_work_between_waits_do_not_trip_the_cap():
    """The count is per stretch without a wait: total busy work may exceed the cap."""

    async def scenario():
        for _ in range(20):
            for _ in range(80):
                await asyncio.sleep(0)
            await asyncio.sleep(1)
        return asyncio.get_running_loop().time()

    assert run_on_virtual_clock(scenario, max_busy_iterations=100) == 20


async def test_from_a_running_loop_the_scenario_runs_in_a_worker_thread():
    async def scenario():
        await asyncio.sleep(3600)
        return asyncio.get_running_loop().time()

    assert await on_virtual_clock(scenario) == 3600
