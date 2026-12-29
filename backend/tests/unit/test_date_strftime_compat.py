"""Same-source glibc date-format observations must survive the musl migration."""

import json
import os
import time
import tracemalloc
from datetime import datetime
from pathlib import Path

import date_placeholders
import pytest

FIXTURE = Path(__file__).parents[1] / "fixtures/alpine/strftime-baseline.json"


@pytest.fixture
def timezone():
    original = os.environ.get("TZ")

    def set_zone(zone):
        os.environ["TZ"] = zone
        time.tzset()

    yield set_zone
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    time.tzset()


def test_portable_formatter_matches_recorded_baseline_directives_flags_and_literals(
    monkeypatch, timezone
):
    fixture = json.loads(FIXTURE.read_text())
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    for vector in fixture["vectors"]:
        timezone(vector["tz"])
        value = datetime.fromisoformat(vector["date"])
        for fmt, expected in zip(fixture["formats"], vector["expected"], strict=True):
            assert date_placeholders._format_date(value, fmt) == expected, (
                vector["tz"],
                vector["date"],
                fmt,
            )


@pytest.mark.parametrize("ranges", [True, False])
def test_unknown_directive_cannot_disappear_from_condition_patterns(
    monkeypatch, ranges
):
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    assert date_placeholders.expand_date_placeholders("{date:%Q}", ranges) == "%Q"
    assert (
        date_placeholders.expand_date_placeholders("{today:prefix-%Q-suffix}", ranges)
        == "prefix-%Q-suffix"
    )
    assert date_placeholders.expand_date_placeholders("{date:%%Q}", ranges) == "%Q"
    assert date_placeholders.expand_date_placeholders("{date:%%%Q}", ranges) == "%%Q"


def test_ranges_use_the_same_compatibility_formatter(monkeypatch):
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    assert date_placeholders.expand_date_placeholders("{date+2:%Q}") == "(%Q|%Q|%Q)"
    assert date_placeholders.expand_date_placeholders("{date-1:%Q}") == "(%Q|%Q)"


def test_legitimate_empty_timezone_output_is_not_treated_as_an_invalid_format(
    monkeypatch,
):
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    value = datetime(2026, 11, 8)
    for fmt in ["", "%z", "%Z"]:
        assert date_placeholders._format_date(value, fmt) == ""


def test_save_gates_and_real_evaluator_preserve_literal_unknown_directives(monkeypatch):
    from channel_pipeline_evaluator import ConditionEvaluator, StreamContext
    from channel_pipeline_schema import Condition
    from regex_lint import lint_conditions_json

    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    condition = Condition(type="stream_name_matches", value="prefix-{date:%Q}")
    assert condition.validate() == []
    assert (
        lint_conditions_json(
            [{"type": "stream_name_matches", "value": condition.value}]
        )
        == []
    )
    evaluator = ConditionEvaluator()
    assert evaluator.evaluate(condition, StreamContext(1, "prefix-%Q")).matched
    assert not evaluator.evaluate(condition, StreamContext(2, "prefix-")).matched


# glibc outputs recorded on a glibc host (Python 3.12). glibc applies the '#'
# flag to %b/%h BEFORE rejecting the E modifier, so the invalid directive's
# literal comes out uppercased; for every other code the E check runs first.
_HASH_E_LITERALS = {
    "%#Eb": "%#EB",
    "%#Eh": "%#EH",
    "x%#Eby": "x%#EBy",
    "%#10Eb": "    %#10EB",
    "%#010Eh": "000%#010EH",
    "%-#Eb": "%-#EB",
    "%#^Eb": "%#^EB",
    # Neighbours that must NOT change case.
    "%#EB": "%#EB",
    "%#Ea": "%#Ea",
    "%#EA": "%#EA",
    "%Eb": "%Eb",
    "%^Eb": "%^EB",
    "%#Ob": "MAR",
    "%#Oh": "MAR",
}


@pytest.mark.parametrize("fmt,expected", sorted(_HASH_E_LITERALS.items()))
def test_hash_flag_on_era_month_literal_matches_glibc_case(
    monkeypatch, fmt, expected
):
    """The invalid-directive literal keeps glibc's case on musl (bead 2ixgf.4)."""
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    assert date_placeholders._format_date(datetime(2026, 3, 4, 13), fmt) == expected


@pytest.mark.skipif(
    not date_placeholders._GNU_STRFTIME, reason="needs a glibc host to compare"
)
@pytest.mark.parametrize("fmt", sorted(_HASH_E_LITERALS))
def test_recorded_hash_era_literals_are_what_glibc_produces(fmt):
    """Keeps the hard-coded table above honest wherever glibc is available."""
    value = datetime(2026, 3, 4, 13)
    assert value.strftime(fmt) == _HASH_E_LITERALS[fmt]


# ---------------------------------------------------------------------------
# CPython's own pre-libc substitution (bead xvlbs)
# ---------------------------------------------------------------------------

# datetime.strftime replaces %z, %:z, %Z and %f itself, scanning the format
# two characters at a time, before libc sees it. A stray flag, width or
# modifier in front of one of them therefore stays behind as literal text
# ('a%E%z' -> 'a%E'), and that substitution can leave a directive for glibc
# ('%5%f' -> '%5000789', a width too large for CPython's output buffer, so
# glibc's result is empty). Outputs recorded on a glibc host, Python 3.12, for
# the naive datetime(2026, 3, 4, 13, 5, 6, 789).
_PYTHON_PREPASS_CASES = {
    "a%:z": "a",
    "a%E%z": "a%E",
    "a%E%:z": "a%E",
    "a%E%Z": "a%E",
    "%O%z": "%O",
    "%-%z": "%-",
    "%^%z": "%^",
    "%#%Z": "%#",
    "%:%z": "%:",
    "%:zz": "z",
    "%E%f": "%E000789",
    "%5%f": "",
    # Neighbours that already matched and must keep matching.
    "a%:Z": "a%:Z",
    "%::z": "%::z",
    "%%z": "%z",
    "%%:z": "%:z",
    "%%f": "%f",
    "%E:z": "%E:z",
    "%5:z": "  %5:z",
    "%-z": "",
    "%Ez": "",
    "x%": "x%",
}
_PREPASS_VALUE = datetime(2026, 3, 4, 13, 5, 6, 789)


@pytest.fixture
def libc_refuses_directives(monkeypatch):
    """Stand in for libc beneath datetime.strftime, so libc cannot decide.

    CPython's datetime.strftime looks up time.strftime at call time and hands
    it the format left after its own substitution. This stub returns plain
    text unchanged and fails the test if any directive reaches it, so a
    passing case shows the module produced the output itself on either libc.
    """
    received = []

    def fake_strftime(fmt, timetuple=None):
        received.append(fmt)
        assert "%" not in fmt, f"directive delegated to libc: {fmt!r}"
        return fmt

    monkeypatch.setattr(time, "strftime", fake_strftime)
    monkeypatch.setattr(date_placeholders, "_GNU_STRFTIME", False)
    return received


@pytest.mark.parametrize("fmt,expected", sorted(_PYTHON_PREPASS_CASES.items()))
def test_python_substituted_directives_match_glibc_without_libc(
    libc_refuses_directives, fmt, expected
):
    assert date_placeholders._format_date(_PREPASS_VALUE, fmt) == expected


@pytest.mark.parametrize("ranges", [True, False])
def test_condition_patterns_drop_stray_timezone_directives_like_glibc(
    libc_refuses_directives, ranges
):
    expand = date_placeholders.expand_date_placeholders
    assert expand("{date:a%:z}", ranges) == "a"
    assert expand("{today:a%E%z}", ranges) == "a%E"


def test_oversized_width_yields_glibc_empty_result_without_building_it(
    libc_refuses_directives,
):
    """CPython gives libc a buffer of at most ~256x the format; glibc output
    that does not fit comes back empty. The musl path must not materialise a
    width-sized string first: a rule's format is user-supplied."""
    assert date_placeholders._format_date(_PREPASS_VALUE, "%2047d") == "4".rjust(2047, "0")
    for fmt in ["%2048d", "%2048Q", "ab%2047d", "%2048z", "%2048%"]:
        assert date_placeholders._format_date(_PREPASS_VALUE, fmt) == "", fmt
    # A %z field is empty for a naive date and glibc never pads it.
    assert date_placeholders._format_date(_PREPASS_VALUE, "ab%9999z") == "ab"

    # 50 MB widths: the padded field must not be built before being discarded.
    tracemalloc.start()
    try:
        for fmt in ["%50000000d", "%50000000Q", "x%50000000%"]:
            assert date_placeholders._format_date(_PREPASS_VALUE, fmt) == "", fmt
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 5_000_000, peak


@pytest.mark.parametrize("fmt", ["a%12s", "a%^12s", "a%#12Es", "a%12Os"])
def test_epoch_seconds_pad_with_spaces_by_default_like_glibc(
    libc_refuses_directives, fmt
):
    """Found by the xvlbs sweep: glibc space-pads %s; only the 0 flag zero-pads."""
    epoch = str(int(time.mktime(_PREPASS_VALUE.timetuple())))
    assert date_placeholders._format_date(_PREPASS_VALUE, fmt) == "a" + epoch.rjust(12)
    assert date_placeholders._format_date(_PREPASS_VALUE, "%012s") == epoch.rjust(12, "0")


@pytest.mark.skipif(
    not date_placeholders._GNU_STRFTIME, reason="needs a glibc host to compare"
)
@pytest.mark.parametrize(
    "fmt,expected",
    sorted(
        {
            **_PYTHON_PREPASS_CASES,
            "%2047d": "4".rjust(2047, "0"),
            "%2048d": "",
            "%2048Q": "",
            "ab%2047d": "",
            "%2048z": "",
            "%2048%": "",
            "ab%9999z": "ab",
        }.items()
    ),
)
def test_recorded_prepass_cases_are_what_glibc_produces(fmt, expected):
    """Keeps the hard-coded expectations above honest wherever glibc is available."""
    assert _PREPASS_VALUE.strftime(fmt) == expected
