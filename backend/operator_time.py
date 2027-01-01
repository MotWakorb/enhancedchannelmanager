"""The operator's local time: the Settings ``user_timezone``.

``user_timezone`` is an IANA name such as ``America/Chicago``. An empty value
means UTC, so an install that never set it keeps UTC days. An invalid name
also falls back to UTC, and so does a name ``ZoneInfo`` loads but the
accepted-name rule refuses (bead hmdmc). Either is logged once per name per
process, not on every call, because callers such as the bandwidth tracker run
every few seconds.

Consumers:

* Channel Pipeline and Event Sync rule active windows (``active_from`` /
  ``active_until``) are inclusive calendar days in the operator's timezone
  (bead oo2mx).
* Bandwidth statistics roll "today" over at operator-local midnight
  (``bandwidth_tracker`` re-exports these helpers).

Which names may be stored is :func:`is_accepted_timezone_name`, the one rule
the Settings save and every settings restore apply (bead hmdmc).

Tests freeze this module's clock with ``tests/fixtures/operator_clock.py``.
"""
from __future__ import annotations

import functools
import logging
import threading
from datetime import date, datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, available_timezones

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
    """Re-arm the once-per-name warning and forget runtime decisions (tests only)."""
    with _invalid_names_lock:
        _invalid_names_logged.clear()
    _runtime_accepts.cache_clear()


# Names ``zoneinfo.available_timezones()`` can list that browsers' ``Intl``
# rejects. ``localtime`` is a host-local alias, not an IANA zone; ``Factory`` is
# a tzdata placeholder. Checked against Node 24 (ICU 77.1) over the container's
# whole tz database: these were the only names it rejected (bead hmdmc).
_NOT_BROWSER_TIMEZONES: frozenset[str] = frozenset({"localtime", "Factory"})


def is_accepted_timezone_name(name: object) -> bool:
    """Whether ``name`` is a timezone both the backend and the browser read.

    The rule (bead hmdmc): a name ``zoneinfo.available_timezones()`` lists,
    except ``localtime`` and ``Factory``. That listing already leaves out the
    ``posix/`` and ``right/`` trees and ``posixrules``, which ``ZoneInfo`` loads
    where the host ships them but browsers reject. It is also case-exact on
    every filesystem. Every Settings dropdown option passes. Empty (UTC) is not
    a name; callers that allow it check for it first.
    """
    if not isinstance(name, str) or not name or name in _NOT_BROWSER_TIMEZONES:
        return False
    return name in available_timezones()


def restored_timezone_note(value: object) -> str | None:
    """The restore note for an archived ``user_timezone``, or None if it is fine.

    A restore writes a refused name as empty (UTC) and shows this note, so the
    operator is not left with a timezone that Settings displays but rule
    windows ignore. Empty is fine: it is UTC already.
    """
    if value == "" or is_accepted_timezone_name(value):
        return None
    shown = repr(value)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return (
        "ECM settings: the backup's timezone %s is not a timezone this version "
        "accepts, so the timezone was restored as UTC. Choose one under "
        "Settings > General." % shown
    )


@functools.lru_cache(maxsize=32)
def _runtime_accepts(name: str) -> bool:
    """:func:`is_accepted_timezone_name`, decided once per name per process.

    The runtime read (:func:`get_user_timezone`) runs on every bandwidth poll,
    and ``available_timezones()`` walks the tz database (about 5 ms). Only this
    read is cached: the Settings save and the restores call the rule directly,
    so they always see the database they run against. A tzdata change takes
    effect here on restart.
    """
    return is_accepted_timezone_name(name)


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
    # Bead hmdmc: a stored name the browser would not read (posix/..., right/...,
    # localtime, Factory) is UTC here too, so the badge and the backend agree.
    if not _runtime_accepts(name):
        _log_invalid_timezone_once(name, ValueError("not an accepted timezone name"))
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception as e:
        _log_invalid_timezone_once(name, e)
        return timezone.utc


def operator_now() -> datetime:
    """The current instant, timezone-aware, in the operator's timezone."""
    return datetime.now(get_user_timezone())


def operator_today() -> date:
    """Today's calendar date in the operator's timezone."""
    return datetime.now(get_user_timezone()).date()
