"""Record what ``safe_regex`` did during a call (bead eskiw).

The ReDoS resilience tests used to time a call with a wall clock and compare
the result with a budget a few times the 100 ms ``safe_regex`` timeout. On a
loaded runner the clock also counts time the test thread spent descheduled,
so the budget measured the runner, not the code. What those tests guard is a
fact, not a speed: the user's pattern was evaluated by ``safe_regex`` with a
timeout, and on a genuinely catastrophic pattern that timeout fired.
``recording_safe_regex`` records both facts:

* ``guarded``: evaluations that went through ``safe_regex`` with a timeout
  (each one converts ``timeout_ms`` through ``_timeout_seconds``);
* ``timeouts``: the ``timeout_ms`` of every evaluation that timed out (each
  one is logged through ``_log_timeout``);
* ``seconds``: the timeout handed to the regex library per evaluation, so a
  unit slip (100 ms passed as 100 s, or scaled) is visible too.

A call site that drops ``safe_regex`` for ``re`` or the bare ``regex`` module
records no guarded evaluation; one that loses the timeout records no timeout
on the genuine ReDoS fixture, and runs it to completion instead.

``HANG_GUARD_SECONDS`` is the only time bound these tests keep: catastrophic
only, far above any healthy run, so a load spike cannot reach it.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest

import safe_regex

HANG_GUARD_SECONDS = 30.0

_TIMEOUT_PREFIX = "[SAFE_REGEX] pattern timed out"
_TIMEOUT_MS = re.compile(r"timeout_ms=(\d+)")


@dataclass
class SafeRegexRecord:
    guarded: int = 0
    timeouts: list[int] = field(default_factory=list)
    # The timeout, in seconds, handed to the regex library per evaluation.
    seconds: list[float] = field(default_factory=list)


@contextlib.contextmanager
def recording_safe_regex() -> Iterator[SafeRegexRecord]:
    """Count ``safe_regex`` evaluations and timeouts inside the block."""
    record = SafeRegexRecord()
    real_seconds = safe_regex._timeout_seconds

    def seconds(timeout_ms):
        record.guarded += 1
        value = real_seconds(timeout_ms)
        record.seconds.append(value)
        return value

    handler = _TimeoutHandler(record)
    logger = safe_regex.logger
    level = logger.level
    if logger.getEffectiveLevel() > logging.WARNING:
        logger.setLevel(logging.WARNING)
    logger.addHandler(handler)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(safe_regex, "_timeout_seconds", seconds)
            yield record
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


class _TimeoutHandler(logging.Handler):
    """Collects the ``timeout_ms`` of each ``[SAFE_REGEX] pattern timed out``
    record. A handler rather than a wrapper around ``_log_timeout``, which
    names its caller by frame depth."""

    def __init__(self, record: SafeRegexRecord):
        super().__init__(logging.WARNING)
        self._record = record

    def emit(self, log_record: logging.LogRecord) -> None:
        message = log_record.getMessage()
        if message.startswith(_TIMEOUT_PREFIX):
            self._record.timeouts.append(int(_TIMEOUT_MS.search(message).group(1)))
