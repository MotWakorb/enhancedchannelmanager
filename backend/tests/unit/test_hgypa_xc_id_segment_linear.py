"""The Xtream Codes id-segment rule stays linear on a long digit run
(enhancedchannelmanager-hgypa).

``obfuscate._XC_ID_SEGMENT_RE`` (``\\d+\\.\\w+``) is applied with
``fullmatch`` to the LAST segment of an already ``/``-split path. Anchored at
both ends it tries one start position, so a segment of n digits with no dot
costs O(n). Applied with ``search`` (or ``sub``/``finditer``) it would retry
the ``\\d+`` run from every start position and cost O(n^2): about 0.5 CPU s at
25,000 characters and 8 to 17 CPU s at 100,000. CodeQL reports the pattern as
``py/polynomial-redos`` because it cannot see the anchoring call; these
guards are what keeps that call anchored.

The input is the shape CodeQL names: ``http://h/a/b/`` plus a run of digits
and a final ``!`` (so no dot ever lets the match succeed).

Bounded red case. Sizes are measured in increasing order and the first
superlinear one fails the test, so a quadratic regression fails at the
32,000-character rung (about 1 CPU s per call) and never reaches the
100,000-character rung. No timeout plugin is needed to keep CI from hanging.
"""
import pytest

import obfuscate
from obfuscate import obfuscate_url, redact_text_url_credentials, redact_url_credentials
from tests._cpu_cost import assert_linear_growth

# Smallest rung first: a quadratic cost fails here, cheaply.
_SIZES = (32_000, 100_000)


def _url(n: int) -> str:
    return "http://h/a/b/" + "0" * n + "!"


_ENTRYPOINTS = {
    "redact_url_credentials": redact_url_credentials,
    "obfuscate_url": obfuscate_url,
    "redact_text_url_credentials": redact_text_url_credentials,
}


@pytest.mark.parametrize("name", sorted(_ENTRYPOINTS))
def test_long_digit_segment_is_linear(name):
    redact = _ENTRYPOINTS[name]

    def make_call(n):
        url = _url(n)
        return lambda: redact(url)

    for size in _SIZES:
        assert_linear_growth(make_call, size, label=f"{name} at {size}")


def test_xc_path_shape_is_linear_on_long_digit_segment():
    # The rule itself, without the URL parsing around it.
    def make_call(n):
        path = "/a/b/" + "0" * n + "!"
        return lambda: obfuscate._redact_xc_path_shape(path)

    for size in _SIZES:
        assert_linear_growth(make_call, size, label=f"_redact_xc_path_shape at {size}")


@pytest.mark.parametrize("name", sorted(_ENTRYPOINTS))
def test_long_digit_segment_reaches_the_id_segment_rule(name, monkeypatch):
    # The timing guards only mean something if the long segment actually
    # reaches the rule: record every path the rule is handed.
    seen = []
    real = obfuscate._redact_xc_path_shape

    def recording(path):
        seen.append(path)
        return real(path)

    monkeypatch.setattr(obfuscate, "_redact_xc_path_shape", recording)
    segment = "0" * 1_000 + "!"
    result = _ENTRYPOINTS[name]("http://h/a/b/" + segment)

    last_segments = [path.rsplit("/", 1)[-1] for path in seen]
    assert segment in last_segments
    # No ``<digits>.<ext>`` tail, so nothing is blanked.
    assert "/a/b/" + segment in result


def test_id_segment_rule_still_blanks_a_real_xc_tail():
    # The same rule on a matching tail: the pair before ``<digits>.<ext>`` goes.
    user, password = "u" * 6, "p" * 6
    path = obfuscate._redact_xc_path_shape(f"/live/{user}/{password}/12345.ts")
    assert user not in path
    assert password not in path
    assert path.endswith("/12345.ts")
