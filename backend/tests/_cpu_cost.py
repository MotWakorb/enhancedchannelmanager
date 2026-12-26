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
# 0.1 to 1 s busy. The growth ratio is host-independent: an eightfold input
# multiplies a linear cost by about 8 and a quadratic one by about 64.
#
# The factor was 4 against a limit of 8 (bead eskiw, 0.18.2-0283): a margin
# of two on each side. The healthy guards peaked at x4.3 under -n 4 load,
# but a quadratic known-bad passed on an arm64 CI runner, so something on
# that host (another tenant's load on the vCPU, a small measurement caught
# in a slow moment) halved the measured x16. At x8 against a limit of 16 the
# healthy guards keep the margin they had (peak x8.7, a margin of 1.8) and
# a quadratic cost measures about x63, a margin of 3.9 where it was 2. A
# cost that is only partly quadratic gains less, but still gains: a
# per-position rescan beside a linear scrub measured x10 to x12 at x4 and
# x21 to x43 at x8.
GROWTH_FACTOR = 8
LINEAR_GROWTH_LIMIT = 16.0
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


def grows_superlinearly(small: float, large: float) -> bool:
    """Whether ``large`` (at ``GROWTH_FACTOR`` times the input of ``small``)
    is past ``LINEAR_GROWTH_LIMIT`` times ``small`` and not negligible."""
    return large >= max(LINEAR_GROWTH_LIMIT * small, NEGLIGIBLE_CPU_SECONDS)


def describe_growth(small: float, large: float, label: object = "") -> str:
    ratio = large / small if small else float("inf")
    return (
        f"{label}: x{GROWTH_FACTOR} input took {small:.4f} -> {large:.4f} CPU s "
        f"(x{ratio:.1f}; linear is about x{GROWTH_FACTOR}, the limit "
        f"x{LINEAR_GROWTH_LIMIT:g})"
    )


def assert_linear_growth(
    make_call: Callable[[int], Callable[[], object]], size: int, *, label: object = ""
) -> None:
    """Fail when a ``GROWTH_FACTOR``-fold input multiplies the CPU cost past
    ``LINEAR_GROWTH_LIMIT``, unless the larger cost is negligible."""
    small, large = cpu_growth(make_call, size)
    if grows_superlinearly(small, large):
        raise AssertionError(describe_growth(small, large, label))
