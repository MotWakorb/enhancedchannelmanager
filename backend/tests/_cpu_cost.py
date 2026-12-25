"""CPU-time cost measurement for linear-time and budget guards (bead ip0eg).

A wall-clock bound (``time.perf_counter``) also counts every moment the test
thread was not running: another xdist worker, a parallel Vitest run or a
noisy CI neighbour took the CPU. Guards with large margins still failed that
way (0.9 s against 0.5 s, 0.41 s against 0.39 s) while the code was unchanged.

``cpu_seconds`` measures the calling thread's CPU time instead
(``time.thread_time``), so time spent descheduled does not count, and keeps
the best of a few runs, so a one-off cache or frequency dip does not either.
Regular expressions run in C on the calling thread, so their backtracking is
counted. The residual variation (a slower CPU, shared caches) is a small
factor; a quadratic or exponential regression is orders of magnitude.

Not for code that waits (I/O, sleeps, other threads): that time is not CPU
time on this thread and would be missed.

This module must stay free of application imports.
"""

from __future__ import annotations

import time
from collections.abc import Callable


def cpu_seconds(call: Callable[[], object], *, repeats: int = 3) -> float:
    """Best-of-``repeats`` CPU seconds the calling thread spent in ``call()``."""
    best = float("inf")
    for _ in range(repeats):
        started = time.thread_time()
        call()
        best = min(best, time.thread_time() - started)
    return best


# Linear-time guards (beads eskiw, joe9v). An absolute bound cannot separate
# a linear scan from a quadratic one on every host: a quadratic regex over
# 100,000 characters costs about 18 CPU s on a busy development host and
# could cost a third of that on a fast idle one, while the healthy scan costs
# 0.1 to 1 s busy. The growth ratio is host-independent: quadrupling the input
# multiplies a linear cost by about 4 and a quadratic one by about 16.
GROWTH_FACTOR = 4
LINEAR_GROWTH_LIMIT = 8.0
# Below this the timer and interpreter noise dominate the ratio. A quadratic
# scan of the inputs these guards use costs seconds, far above it.
NEGLIGIBLE_CPU_SECONDS = 0.05


def cpu_growth(
    make_call: Callable[[int], Callable[[], object]], size: int, *, repeats: int = 3
) -> tuple[float, float]:
    """Best-of-``repeats`` CPU seconds at ``size // GROWTH_FACTOR`` and at
    ``size``. ``make_call(n)`` returns the call to measure on an input of
    about ``n`` characters. The two sizes are measured alternately, so a
    change in host load affects both alike."""
    small_call = make_call(size // GROWTH_FACTOR)
    large_call = make_call(size)
    small = large = float("inf")
    for _ in range(repeats):
        small = min(small, cpu_seconds(small_call, repeats=1))
        large = min(large, cpu_seconds(large_call, repeats=1))
    return small, large


def assert_linear_growth(
    make_call: Callable[[int], Callable[[], object]], size: int, *, label: object = ""
) -> None:
    """Fail when quadrupling the input multiplies the CPU cost past
    ``LINEAR_GROWTH_LIMIT``, unless the larger cost is negligible."""
    small, large = cpu_growth(make_call, size)
    bound = max(LINEAR_GROWTH_LIMIT * small, NEGLIGIBLE_CPU_SECONDS)
    if large >= bound:
        raise AssertionError(
            f"{label}: x{GROWTH_FACTOR} input took {small:.4f} -> {large:.4f} CPU s "
            f"(x{large / small if small else float('inf'):.1f}; linear is about "
            f"x{GROWTH_FACTOR}, the limit x{LINEAR_GROWTH_LIMIT:g})"
        )
