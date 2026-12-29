"""operator_time: "today" in the operator's Settings timezone (bead oo2mx).

Rule active dates are operator-local days. "Local" is the Settings
``user_timezone`` (an IANA name); an empty value means UTC, so an install that
never set it behaves exactly as before. Every case freezes the module clock,
so the results hold on any host timezone and at any hour.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import bandwidth_tracker
import operator_time
from tests.fixtures.operator_clock import operator_clock

# 04:30 UTC on 15 March is 23:30 on 14 March in US Central (CDT, UTC-5).
LATE_EVENING_CHICAGO = datetime(2026, 3, 15, 4, 30)
# 05:30 UTC on 15 March is 00:30 on 15 March in US Central.
JUST_AFTER_MIDNIGHT_CHICAGO = datetime(2026, 3, 15, 5, 30)
# 14:30 UTC on 14 March is 23:30 on 14 March in Tokyo (JST, UTC+9).
LATE_EVENING_TOKYO = datetime(2026, 3, 14, 14, 30)
# 15:30 UTC on 14 March is 00:30 on 15 March in Tokyo.
JUST_AFTER_MIDNIGHT_TOKYO = datetime(2026, 3, 14, 15, 30)


@pytest.fixture(autouse=True)
def _rearm_invalid_zone_warning():
    operator_time._reset_invalid_timezone_warnings_for_tests()
    yield
    operator_time._reset_invalid_timezone_warnings_for_tests()


def test_unset_timezone_is_utc():
    with operator_clock(LATE_EVENING_CHICAGO, ""):
        assert operator_time.get_user_timezone() is timezone.utc
        assert operator_time.operator_today() == date(2026, 3, 15)


@pytest.mark.parametrize(
    ("utc_now", "expected"),
    [
        (LATE_EVENING_CHICAGO, date(2026, 3, 14)),         # UTC date is 15th
        (JUST_AFTER_MIDNIGHT_CHICAGO, date(2026, 3, 15)),
    ],
)
def test_zone_west_of_utc_rolls_over_at_local_midnight(utc_now, expected):
    with operator_clock(utc_now, "America/Chicago"):
        assert operator_time.get_user_timezone() == ZoneInfo("America/Chicago")
        assert operator_time.operator_today() == expected


@pytest.mark.parametrize(
    ("utc_now", "expected"),
    [
        (LATE_EVENING_TOKYO, date(2026, 3, 14)),
        (JUST_AFTER_MIDNIGHT_TOKYO, date(2026, 3, 15)),     # UTC date is 14th
    ],
)
def test_zone_east_of_utc_rolls_over_at_local_midnight(utc_now, expected):
    with operator_clock(utc_now, "Asia/Tokyo"):
        assert operator_time.operator_today() == expected


@pytest.mark.parametrize("bad_name", ["Not/AZone", "../etc/passwd", " "])
def test_invalid_timezone_falls_back_to_utc_and_logs_once(bad_name, caplog):
    caplog.set_level(logging.DEBUG, logger="operator_time")
    with operator_clock(JUST_AFTER_MIDNIGHT_TOKYO, bad_name):
        for _ in range(3):
            assert operator_time.get_user_timezone() is timezone.utc
            assert operator_time.operator_today() == date(2026, 3, 14)

    lines = [r for r in caplog.records if r.name == "operator_time"]
    assert len(lines) == 1
    assert lines[0].levelno == logging.WARNING
    assert "UTC" in lines[0].getMessage()


def test_unreadable_settings_fall_back_to_utc():
    import config

    def boom():
        raise OSError("settings unreadable")

    with operator_clock(JUST_AFTER_MIDNIGHT_TOKYO, "Asia/Tokyo"), \
            patch.object(config, "get_settings", boom):
        assert operator_time.get_user_timezone() is timezone.utc
        assert operator_time.operator_today() == date(2026, 3, 14)


def test_bandwidth_tracker_reuses_the_shared_helper():
    """Bandwidth stats keep their behaviour: same zone, same "today"."""
    assert bandwidth_tracker.get_user_timezone is operator_time.get_user_timezone
    with operator_clock(LATE_EVENING_CHICAGO, "America/Chicago"):
        assert bandwidth_tracker.get_current_date() == date(2026, 3, 14)
    with operator_clock(LATE_EVENING_CHICAGO, ""):
        assert bandwidth_tracker.get_current_date() == date(2026, 3, 15)
