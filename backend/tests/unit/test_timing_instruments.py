"""The instruments behind the load-independent timing guards can fail
(beads eskiw, joe9v).

A counter that never counts, or a growth check that never trips, passes on
a healthy and a broken system alike. Each instrument is run here on a
known-good and a known-bad input.
"""
import re

import pytest

import safe_regex
import tests._cpu_cost as cpu_cost
from tests._cpu_cost import (
    assert_linear_growth,
    cpu_growth,
    describe_growth,
    grows_superlinearly,
)
from tests._safe_regex_spy import recording_safe_regex

GENUINE_REDOS = r"(a|aa)+b"
SHORT_CIRCUITED = r"(a+)+b"
TEXT = "a" * 30 + "!"


def test_the_spy_records_a_timeout_when_one_fires():
    with recording_safe_regex() as record:
        assert safe_regex.search(GENUINE_REDOS, TEXT) is None
    assert record.guarded == 1
    assert record.timeouts == [safe_regex.DEFAULT_TIMEOUT_MS]
    assert record.seconds == [safe_regex.DEFAULT_TIMEOUT_MS / 1000]


def test_the_spy_records_no_timeout_when_none_fires():
    with recording_safe_regex() as record:
        assert safe_regex.search(SHORT_CIRCUITED, TEXT) is None
    assert record.guarded == 1
    assert record.timeouts == []


def test_the_spy_records_nothing_for_a_bare_regex_call():
    with recording_safe_regex() as record:
        safe_regex._regex.search(SHORT_CIRCUITED, TEXT)
    assert record.guarded == 0
    assert record.timeouts == []


def test_the_spy_stops_recording_when_the_block_ends():
    with recording_safe_regex() as record:
        pass
    safe_regex.search(GENUINE_REDOS, TEXT)
    assert record.guarded == 0
    assert record.timeouts == []


def _linear(n):
    text = "a" * n
    return lambda: sum(map(ord, text))


# Every start position scans to the end of the text: quadratic.
_QUADRATIC = re.compile(r"(?=[^\x00]*)b")


def _quadratic(n):
    text = "a" * n
    return lambda: _QUADRATIC.search(text)


def test_linear_growth_passes_a_linear_cost():
    # About 0.2 CPU s at full size on a development host, above the noise
    # floor, so the ratio itself is what passes.
    assert_linear_growth(_linear, 8_000_000, label="linear")


def test_linear_growth_fails_a_quadratic_cost():
    # 80,000 characters: about 1.4 CPU s at full size and 20 ms at an eighth
    # on a development host, so neither measurement is near the timer's or
    # the scheduler's granularity. The measured costs are in the failure
    # message: at 40,000 and x4 this once passed on an arm64 CI runner with
    # nothing to show why.
    small, large = cpu_growth(_quadratic, 80_000)
    assert grows_superlinearly(small, large), describe_growth(small, large, "quadratic not flagged")


@pytest.mark.parametrize("small, large, raises", [
    (0.1, 6.4, True),     # quadratic at x8
    (0.1, 1.7, True),     # just past the limit (x16)
    (0.1, 1.5, False),    # just under it
    (0.1, 0.9, False),    # linear with noise
    (0.001, 0.04, False),  # past the limit but negligible
])
def test_linear_growth_raises_past_the_limit(monkeypatch, small, large, raises):
    # assert_linear_growth is cpu_growth plus grows_superlinearly: with the
    # measurement fixed, the raise is pinned without timing anything.
    monkeypatch.setattr(cpu_cost, "cpu_growth", lambda make_call, size: (small, large))
    if raises:
        with pytest.raises(AssertionError, match="CPU s"):
            assert_linear_growth(_linear, 8, label="fixed")
    else:
        assert_linear_growth(_linear, 8, label="fixed")
