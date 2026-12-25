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
