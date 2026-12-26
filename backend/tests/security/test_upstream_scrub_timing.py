"""The upstream error scrubbers stay fast on adversarial bodies.

``_DETAIL_URL_RE``, ``_DETAIL_XC_PATH_RE`` and ``_DETAIL_USERINFO_RE`` in
``dispatcharr_client`` are polynomial on some inputs (an unanchored
``[^...]*`` before a literal, or a ``:`` run before a required ``@``). They
are kept as they are because every public entry point cuts the text to a
bounded window first: 800 characters for a relayed detail message, 4000 for
stored error text. These tests drive 1 MB bodies of the worst shapes through
the public entry points and check that the cut, not luck, keeps the work
bounded.

Bead joe9v: the guard is a count, not a CPU budget. Each test wraps the
three polynomial rules and requires that no text they see is longer than
the entry point's window (and, for the 20 fields x 5 messages body, that
the number of scrubs is bounded too). A CPU budget measured the host as
well: the slowest calls took 0.12 and 0.47 CPU s idle and about three
times that with every core busy, so a 1 s and 5 s budget kept only a
three-fold margin over a loaded runner. Each test keeps a catastrophic CPU
bound only (``CATASTROPHIC_CPU_SECONDS``), which an uncut 1 MB body
crosses by orders of magnitude.
``test_window_bound_fails_when_the_stored_text_cap_is_removed`` shows the
count can fail on the thing it guards.
"""
import json

import httpx
import pytest

import dispatcharr_client
from dispatcharr_client import scrub_upstream_error_text, upstream_error_detail
from models import scrub_execution_error_text
from tests._cpu_cost import cpu_seconds

ONE_MB = 1_000_000
CATASTROPHIC_CPU_SECONDS = 15.0
STORED_WINDOW = dispatcharr_client._STORED_ERROR_MAX_CHARS
DETAIL_WINDOW = dispatcharr_client._DETAIL_SCAN_CHARS
POLYNOMIAL_RULES = ("_DETAIL_URL_RE", "_DETAIL_XC_PATH_RE", "_DETAIL_USERINFO_RE")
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


@pytest.fixture
def scanned(monkeypatch):
    """The length of every text one of the polynomial rules is applied to."""
    lengths: list[int] = []

    class Spy:
        def __init__(self, real):
            self._real = real

        def sub(self, repl, text, *args, **kwargs):
            lengths.append(len(text))
            return self._real.sub(repl, text, *args, **kwargs)

    for name in POLYNOMIAL_RULES:
        monkeypatch.setattr(dispatcharr_client, name, Spy(getattr(dispatcharr_client, name)))
    return lengths


def _run(call, scanned, window):
    """Run ``call`` once, require every text the polynomial rules saw to fit
    ``window``, and hold the call to the catastrophic CPU bound."""
    spent = cpu_seconds(call, repeats=1)
    assert scanned, "the polynomial rules were not reached"
    assert max(scanned) <= window, (max(scanned), window)
    assert spent < CATASTROPHIC_CPU_SECONDS, f"{spent:.3f} CPU s"


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_scrub_of_a_1mb_body_is_within_budget(unit, scanned):
    text = _repeat(unit, ONE_MB)
    _run(lambda: scrub_upstream_error_text(text), scanned, STORED_WINDOW)


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_scrub_at_the_4000_char_bound_is_within_budget(unit, scanned):
    text = _repeat(unit, 4000)
    _run(lambda: scrub_upstream_error_text(text), scanned, STORED_WINDOW)


@pytest.mark.parametrize("unit", SHAPES)
def test_execution_error_scrub_of_a_1mb_body_is_within_budget(unit, scanned):
    text = _repeat(unit, ONE_MB)
    _run(lambda: scrub_execution_error_text(text), scanned, STORED_WINDOW)


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_of_a_1mb_message_is_within_budget(unit, scanned):
    error = _status_error(400, json.dumps({"detail": _repeat(unit, ONE_MB)}))
    _run(lambda: upstream_error_detail(error), scanned, DETAIL_WINDOW)


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_at_the_800_char_bound_is_within_budget(unit, scanned):
    error = _status_error(400, json.dumps({"detail": _repeat(unit, 800)}))
    _run(lambda: upstream_error_detail(error), scanned, DETAIL_WINDOW)


@pytest.mark.parametrize("unit", SHAPES)
def test_upstream_detail_of_20_fields_by_5_messages_is_within_budget(unit, scanned):
    """The most messages a detail relays, each one a 10,000-char adversarial
    string: a 1 MB body that takes the per-message scrub 100 times. Each
    message and each field name is scrubbed once, each within the window."""
    fields = {f"field{i}": [_repeat(unit, 10_000)] * 5 for i in range(20)}
    error = _status_error(400, json.dumps(fields))

    _run(lambda: upstream_error_detail(error), scanned, DETAIL_WINDOW)
    scrubs = dispatcharr_client._DETAIL_MAX_FIELDS * (
        dispatcharr_client._DETAIL_MAX_MESSAGES_PER_FIELD + 1
    )
    assert len(scanned) <= len(POLYNOMIAL_RULES) * scrubs, len(scanned)


@pytest.mark.parametrize("unit", SHAPES)
def test_stored_error_with_an_embedded_20_by_5_detail_is_within_budget(unit, scanned):
    """The same maximum embedded as ``"... failed: 400 - <JSON>"`` in stored
    text, small enough to stay whole under the 16,000-char pre-cut."""
    fields = {f"field{i}": [_repeat(unit, 140)] * 5 for i in range(20)}
    text = "create_channel failed: 400 - " + json.dumps(fields)
    assert len(text) < 16_000

    _run(lambda: scrub_upstream_error_text(text), scanned, STORED_WINDOW)


def test_window_bound_fails_when_the_stored_text_cap_is_removed(monkeypatch, scanned):
    """Instrument check: with the 4000/16,000-char cut lifted, the polynomial
    rules see the whole text. Without this the window bound above could pass
    whether or not the cap does its job. A plain text is used, so the uncut
    rules stay cheap."""
    monkeypatch.setattr(dispatcharr_client, "_STORED_ERROR_MAX_CHARS", 10**9)
    monkeypatch.setattr(dispatcharr_client, "_STORED_ERROR_PRE_CUT_CHARS", 10**9)
    text = _repeat("word ", 48_000)

    scrub_upstream_error_text(text)

    assert max(scanned) > STORED_WINDOW, max(scanned)
