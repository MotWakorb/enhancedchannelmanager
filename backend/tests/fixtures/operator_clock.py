"""Freeze the operator clock for tests (bead oo2mx).

Rule active windows (``active_from`` / ``active_until``) are compared with
the operator's local calendar date, ``operator_time.operator_today()``: the
current instant read in the Settings ``user_timezone``. A test that depends
on "today" pins both halves, the instant and the zone, so the result depends
on neither the host's hour nor its timezone:

    with operator_clock(datetime(2026, 3, 15, 4, 30), "America/Chicago"):
        ...  # operator_today() == date(2026, 3, 14)

``utc_now`` is a naive UTC instant. ``user_timezone`` is the raw Settings
value: an IANA name, or "" for unset (UTC).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch


def frozen_datetime(utc_now: datetime) -> type[datetime]:
    """A ``datetime`` subclass whose clock reads stop at ``utc_now``."""
    aware_now = utc_now.replace(tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return aware_now.astimezone().replace(tzinfo=None)
            return aware_now.astimezone(tz)

        @classmethod
        def utcnow(cls):
            return utc_now

    return _FrozenDatetime


@contextmanager
def operator_clock(utc_now: datetime, user_timezone: str = ""):
    """Freeze ``operator_time``'s clock at ``utc_now`` in ``user_timezone``."""
    import config
    import operator_time

    configured = config.get_settings().model_copy(
        update={"user_timezone": user_timezone}
    )
    with patch.object(operator_time, "datetime", frozen_datetime(utc_now)), \
            patch.object(config, "get_settings", lambda: configured):
        yield
