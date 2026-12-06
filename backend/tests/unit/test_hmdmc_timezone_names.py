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
from pathlib import Path

import pytest

import operator_time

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
