"""The upstream error scrubbers stay fast on adversarial bodies.

``_DETAIL_URL_RE``, ``_DETAIL_XC_PATH_RE`` and ``_DETAIL_USERINFO_RE`` in
``dispatcharr_client`` are polynomial on some inputs (an unanchored
``[^...]*`` before a literal, or a ``:`` run before a required ``@``). They
are kept as they are because every public entry point cuts the text to a
bounded window first: 800 characters for a relayed detail message, 4000 for
stored error text. These tests drive 1 MB bodies of the worst shapes through
the public entry points and hold each call to a CPU budget, so the cap, not
luck, is what keeps the work bounded.

Budgets are measured in thread CPU seconds (``time.thread_time()``), as in
``tests/unit/test_normalization_safe_regex_migration.py``: backtracking is CPU
work, while being descheduled under parallel test load is not counted.
Measured on an idle host, the slowest single-text case took 0.12 s and the
20 fields x 5 messages case 0.47 s. With every core busy, the slowest calls
took 0.33 s and 1.3 s of wall-clock time, so the 1 s and 5 s budgets keep
about three times the loaded figure and eight to ten times the idle one.
``test_budget_fails_when_the_stored_text_cap_is_removed`` shows the budget can
fail on the thing it guards.
"""
import json
import time

import httpx
import pytest

import dispatcharr_client
from dispatcharr_client import scrub_upstream_error_text, upstream_error_detail
from models import scrub_execution_error_text

ONE_MB = 1_000_000
SINGLE_TEXT_BUDGET_SECONDS = 1.0
DETAIL_MAXIMUM_BUDGET_SECONDS = 5.0
# Units whose repetition is worst for the three rules: ``a/`` for the Xtream
# Codes path rule, ``x:y/`` and ``A:`` / ``!:`` for the userinfo rule.
SHAPES = [
    pytest.param("a/", id="a-slash"),
    pytest.param("x:y/", id="x-colon-y-slash"),
    pytest.param("A:", id="A-colon"),
    pytest.param("!:", id="bang-colon"),
]


def _repeat(unit: str, length: int) -> str:
    return unit * (length // len(unit))


def _status_error(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://dispatcharr.invalid/api/channels/")
    response = httpx.Response(status, text=body, request=request)
    return httpx.HTTPStatusError("upstream error", request=request, response=response)


def _cpu_seconds(call) -> float:
    start = time.thread_time()
    call()
    return time.thread_time() - start


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_scrub_of_a_1mb_body_is_within_budget(unit):
    text = _repeat(unit, ONE_MB)

    spent = _cpu_seconds(lambda: scrub_upstream_error_text(text))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_scrub_at_the_4000_char_bound_is_within_budget(unit):
    text = _repeat(unit, 4000)

    spent = _cpu_seconds(lambda: scrub_upstream_error_text(text))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_execution_error_scrub_of_a_1mb_body_is_within_budget(unit):
    text = _repeat(unit, ONE_MB)

    spent = _cpu_seconds(lambda: scrub_execution_error_text(text))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_of_a_1mb_message_is_within_budget(unit):
    error = _status_error(400, json.dumps({"detail": _repeat(unit, ONE_MB)}))

    spent = _cpu_seconds(lambda: upstream_error_detail(error))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_at_the_800_char_bound_is_within_budget(unit):
    error = _status_error(400, json.dumps({"detail": _repeat(unit, 800)}))

    spent = _cpu_seconds(lambda: upstream_error_detail(error))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_of_20_fields_by_5_messages_is_within_budget(unit):
    """The most messages a detail relays, each one a 10,000-char adversarial
    string: a 1 MB body that takes the per-message scrub 100 times."""
    fields = {f"field{i}": [_repeat(unit, 10_000)] * 5 for i in range(20)}
    error = _status_error(400, json.dumps(fields))

    spent = _cpu_seconds(lambda: upstream_error_detail(error))

    assert spent < DETAIL_MAXIMUM_BUDGET_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_with_an_embedded_20_by_5_detail_is_within_budget(unit):
    """The same maximum embedded as ``"... failed: 400 - <JSON>"`` in stored
    text, small enough to stay whole under the 16,000-char pre-cut."""
    fields = {f"field{i}": [_repeat(unit, 140)] * 5 for i in range(20)}
    text = "create_channel failed: 400 - " + json.dumps(fields)
    assert len(text) < 16_000

    spent = _cpu_seconds(lambda: scrub_upstream_error_text(text))

    assert spent < SINGLE_TEXT_BUDGET_SECONDS, f"{spent:.3f} CPU s"


def test_budget_fails_when_the_stored_text_cap_is_removed(monkeypatch):
    """With the 4000/16,000-char cut lifted, the same public entry point on a
    growing ``a/`` run crosses the budget. Without this the budgets above
    could pass whether or not the cap does its job."""
    monkeypatch.setattr(dispatcharr_client, "_STORED_ERROR_MAX_CHARS", 10**9)
    monkeypatch.setattr(dispatcharr_client, "_STORED_ERROR_PRE_CUT_CHARS", 10**9)
    spent = 0.0
    for length in (8_000, 16_000, 24_000, 32_000, 48_000):
        text = _repeat("a/", length)
        spent = _cpu_seconds(lambda: scrub_upstream_error_text(text))
        if spent >= SINGLE_TEXT_BUDGET_SECONDS:
            break

    assert spent >= SINGLE_TEXT_BUDGET_SECONDS, f"uncapped scrub only cost {spent:.3f} CPU s"
