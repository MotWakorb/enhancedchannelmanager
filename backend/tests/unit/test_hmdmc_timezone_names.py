"""Which ``user_timezone`` names ECM accepts (bead hmdmc).

The backend reads the Settings timezone with Python's ``zoneinfo``; the
frontend reads the same value with the browser's ``Intl``. ``zoneinfo`` loads
any TZif file on its search path, so on a host whose tz database has the
``posix/`` and ``right/`` trees it accepts ``posix/America/Chicago`` and
``right/UTC``, and it accepts ``localtime`` and ``Factory`` where those files
exist. Browsers reject all four, so the rule-window badge and the backend
would disagree about the operator's day.

The rule: a name is accepted when ``zoneinfo.available_timezones()`` lists it
and it is not ``localtime`` or ``Factory``. ``available_timezones()`` already
leaves out the ``posix/`` and ``right/`` trees and ``posixrules``.

Every case that needs one of those files builds its own tz database in a temp
directory, so the result does not depend on what the host happens to ship.
"""
from __future__ import annotations

import re
import shutil
import zoneinfo
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import bandwidth_tracker
import operator_time
from tests.fixtures.operator_clock import operator_clock

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_TIMEZONES = REPO_ROOT / "frontend" / "src" / "constants" / "userTimezones.ts"


@pytest.fixture
def fabricated_tzpath(tmp_path):
    """A tz database holding canonical zones plus every non-browser name.

    Each non-canonical entry is a real TZif file, so ``ZoneInfo`` loads it: the
    only thing that can reject it is the accepted-name rule itself.
    """
    chicago = zoneinfo._tzpath.find_tzfile("America/Chicago")
    utc = zoneinfo._tzpath.find_tzfile("UTC")
    assert chicago and utc, "host tz database lacks America/Chicago or UTC"
    root = tmp_path / "zoneinfo"
    for rel, src in {
        "America/Chicago": chicago,
        "UTC": utc,
        "posix/America/Chicago": chicago,
        "right/UTC": utc,
        "localtime": chicago,
        "Factory": utc,
        "posixrules": chicago,
    }.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    zoneinfo.reset_tzpath(to=[str(root)])
    zoneinfo.ZoneInfo.clear_cache()
    try:
        yield root
    finally:
        zoneinfo.reset_tzpath()
        zoneinfo.ZoneInfo.clear_cache()


@pytest.mark.parametrize(
    "name", ["posix/America/Chicago", "right/UTC", "localtime", "Factory", "posixrules"]
)
def test_names_browsers_reject_are_refused_even_when_zoneinfo_loads_them(
    fabricated_tzpath, name
):
    # Precondition: zoneinfo itself loads the name, so a zoneinfo-only check
    # would accept it.
    zoneinfo.ZoneInfo(name)

    assert operator_time.is_accepted_timezone_name(name) is False


@pytest.mark.parametrize("name", ["America/Chicago", "UTC"])
def test_canonical_names_in_the_same_database_are_accepted(fabricated_tzpath, name):
    assert operator_time.is_accepted_timezone_name(name) is True


@pytest.mark.parametrize(
    "name", ["", " ", "Not/AZone", "america/chicago", "../etc/passwd", None, 0, ["UTC"]]
)
def test_empty_unknown_and_non_string_names_are_refused(name):
    assert operator_time.is_accepted_timezone_name(name) is False


@pytest.mark.parametrize("name", ["America/Chicago", "Asia/Tokyo", "Etc/UTC", "UTC"])
def test_real_canonical_names_are_accepted(name):
    assert operator_time.is_accepted_timezone_name(name) is True


def _frontend_timezone_values() -> list[str]:
    text = FRONTEND_TIMEZONES.read_text(encoding="utf-8")
    block = text.split("USER_TIMEZONE_OPTIONS", 1)[1].split("];", 1)[0]
    return re.findall(r"value:\s*'([^']*)'", block)


def test_every_settings_option_passes_the_rule():
    """The rule must keep every choice in the Settings dropdown valid."""
    values = _frontend_timezone_values()
    # Not vacuous: the parse found the list (21 options today, '' among them).
    assert len(values) >= 20
    assert "" in values
    rejected = [v for v in values if v and not operator_time.is_accepted_timezone_name(v)]
    assert rejected == []


# ---------------------------------------------------------------------------
# Runtime: a stored name the rule refuses reads as UTC (review F1)
#
# A value stored before this bead (or written straight to settings.json) is
# never rewritten. ``get_user_timezone`` used to decide with ``ZoneInfo``
# alone, so a stored ``Factory`` or ``posix/America/Chicago`` ran as that zone
# on the backend while the browser fell back to UTC. It now applies the same
# rule, and caches the decision per name because the bandwidth tracker calls
# it on every poll and ``available_timezones()`` walks the tz database.
# ---------------------------------------------------------------------------

# 04:30 UTC on 15 March is 23:30 on 14 March in US Central, so a Chicago
# reading and a UTC reading give different days.
LATE_EVENING_CHICAGO = datetime(2026, 3, 15, 4, 30)


@pytest.fixture
def fresh_runtime_cache():
    operator_time._reset_invalid_timezone_warnings_for_tests()
    yield
    operator_time._reset_invalid_timezone_warnings_for_tests()


@pytest.mark.parametrize(
    "name", ["posix/America/Chicago", "right/UTC", "localtime", "Factory", "posixrules"]
)
def test_stored_refused_name_reads_as_utc_at_runtime(
    fabricated_tzpath, fresh_runtime_cache, name
):
    zoneinfo.ZoneInfo(name)  # precondition: a ZoneInfo-only runtime would use it

    with operator_clock(LATE_EVENING_CHICAGO, name):
        assert operator_time.get_user_timezone() is timezone.utc
        assert operator_time.operator_today() == date(2026, 3, 15)


def test_refused_stored_name_is_warned_about_once(fabricated_tzpath, fresh_runtime_cache, caplog):
    with operator_clock(LATE_EVENING_CHICAGO, "posix/America/Chicago"):
        with caplog.at_level("WARNING", logger="operator_time"):
            for _ in range(3):
                operator_time.get_user_timezone()
    assert sum("posix/America/Chicago" in r.getMessage() for r in caplog.records) == 1


def test_stored_accepted_name_still_reads_as_that_zone(fabricated_tzpath, fresh_runtime_cache):
    with operator_clock(LATE_EVENING_CHICAGO, "America/Chicago"):
        assert operator_time.get_user_timezone() == zoneinfo.ZoneInfo("America/Chicago")
        assert operator_time.operator_today() == date(2026, 3, 14)


# Names the rule has to scan for (Factory and localtime are refused before any
# scan): one accepted, one refused.
@pytest.mark.parametrize("name", ["America/Chicago", "posix/America/Chicago"])
def test_bandwidth_poll_path_scans_the_tz_database_once(fresh_runtime_cache, name):
    """The tracker's per-poll reads (its get_user_timezone / get_current_date
    aliases) decide each name once, not once per poll."""
    real = operator_time.available_timezones
    with patch.object(operator_time, "available_timezones", wraps=real) as scan:
        with operator_clock(LATE_EVENING_CHICAGO, name):
            for _ in range(25):
                bandwidth_tracker.get_user_timezone()
                bandwidth_tracker.get_current_date()
    assert scan.call_count == 1


def test_save_and_restore_checks_are_not_cached(fresh_runtime_cache):
    """Only the runtime read is cached; the save/restore rule scans each time,
    so it always reflects the tz database it runs against."""
    real = operator_time.available_timezones
    with patch.object(operator_time, "available_timezones", wraps=real) as scan:
        for _ in range(3):
            operator_time.is_accepted_timezone_name("America/Chicago")
    assert scan.call_count == 3
