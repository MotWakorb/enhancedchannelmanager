"""The operator's local time: the Settings ``user_timezone``.

``user_timezone`` is an IANA name such as ``America/Chicago``. An empty value
means UTC, so an install that never set it keeps UTC days. An invalid name
also falls back to UTC; it is logged once per name per process, not on every
call, because callers such as the bandwidth tracker run every few seconds.

Consumers:

* Channel Pipeline and Event Sync rule active windows (``active_from`` /
  ``active_until``) are inclusive calendar days in the operator's timezone
  (bead oo2mx).
* Bandwidth statistics roll "today" over at operator-local midnight
  (``bandwidth_tracker`` re-exports these helpers).

Tests freeze this module's clock with ``tests/fixtures/operator_clock.py``.
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timezone, tzinfo
from zoneinfo import ZoneInfo

from log_utils import redact_exception_text

logger = logging.getLogger(__name__)

_invalid_names_logged: set[str] = set()
_invalid_names_lock = threading.Lock()


def _log_invalid_timezone_once(name: str, error: Exception) -> None:
    with _invalid_names_lock:
        if name in _invalid_names_logged:
            return
        _invalid_names_logged.add(name)
    logger.warning(
        "[OPERATOR-TIME] Settings timezone %r is not a valid IANA timezone "
        "(%s); using UTC. Choose a timezone under Settings > General.",
        name, redact_exception_text(error),
    )


def _reset_invalid_timezone_warnings_for_tests() -> None:
    """Re-arm the once-per-name invalid-timezone warning (tests only)."""
    with _invalid_names_lock:
        _invalid_names_logged.clear()


def get_user_timezone() -> tzinfo:
    """The operator's configured timezone, or UTC if unset or invalid."""
    try:
        import config
        name = config.get_settings().user_timezone
    except Exception as e:
        logger.debug(
            "[OPERATOR-TIME] Could not read the Settings timezone: %s",
            redact_exception_text(e),
        )
        return timezone.utc
    if not name:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception as e:
        _log_invalid_timezone_once(name, e)
        return timezone.utc


def operator_today() -> date:
    """Today's calendar date in the operator's timezone."""
    return datetime.now(get_user_timezone()).date()
