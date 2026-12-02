"""Xtream Codes credential pairs in non-canonical shapes on the log path.

enhancedchannelmanager-f88y3.24 (security review S16-3). ``redact_exception_text``
-> ``redact_log_diagnostic`` -> the URL credential rules masked only the
canonical ``/<kind>/<user>/<pass>/<id>.<ext>`` tail of a URL with a scheme.
Each shape below reached the log with its pair intact. The credentials are
UNREGISTERED, so a pass proves the structural rule caught them, not the
registered-value sweep.
"""
import time

import pytest

from log_utils import (
    redact_exception_text,
    redact_log_diagnostic,
    redact_stored_credentials,
)

USER = "xcuser9f3e"
PW = "xcpass7b1d"

LEAKING_SHAPES = {
    "live-id-dir-index": f"GET http://prov.example:8080/live/{USER}/{PW}/123/index.m3u8 failed",
    "extra-leading-segment-no-ext": f"GET http://prov.example/server1/live/{USER}/{PW}/123 failed",
    "hls": f"GET http://prov.example/hls/{USER}/{PW}/123 failed",
    "playlist": f"GET http://prov.example/playlist/{USER}/{PW}/m3u_plus failed",
    "m3u-token": f"GET http://prov.example/m3u/{PW} failed",
    "percent-encoded-inner-url": (
        "GET http://ecm.local/proxy?url=http%3A%2F%2Fprov%2Flive%2F"
        f"{USER}%2F{PW}%2F1.ts failed"
    ),
    "scheme-less": f"fetch prov.example/live/{USER}/{PW}/1.ts timed out",
    "relative-redirect": (
        "Redirect response '302 Found' for url 'http://prov.example/x'\n"
        f"Redirect location: '/live/{USER}/{PW}/123.ts'"
    ),
}


def _both_redactors(text):
    return {
        "redact_exception_text": redact_exception_text(Exception(text)),
        "redact_log_diagnostic": redact_log_diagnostic(text),
    }


@pytest.mark.parametrize(
    "redactor", ["redact_exception_text", "redact_log_diagnostic"]
)
@pytest.mark.parametrize("text", LEAKING_SHAPES.values(), ids=LEAKING_SHAPES.keys())
def test_pair_is_masked_on_the_log_path(text, redactor):
    out = _both_redactors(text)[redactor]
    assert USER not in out
    assert PW not in out


@pytest.mark.parametrize("text", LEAKING_SHAPES.values(), ids=LEAKING_SHAPES.keys())
def test_pair_is_masked_in_stored_text(text):
    # Same shared helper, so stored operator-facing text benefits too.
    out = redact_stored_credentials(text)
    assert USER not in out
    assert PW not in out


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            f"fetch prov.example/live/{USER}/{PW}/123/index.m3u8 failed",
            "fetch prov.example/live/***REDACTED***/***REDACTED***/123/index.m3u8 failed",
        ),
        (
            f"Redirect location: '/live/{USER}/{PW}/123.ts'",
            "Redirect location: '/live/***REDACTED***/***REDACTED***/123.ts'",
        ),
        (
            f"GET /playlist/{USER}/{PW}/m3u_plus?output=ts",
            "GET /playlist/***REDACTED***/***REDACTED***/m3u_plus?output=ts",
        ),
        (
            f"GET /m3u/{PW}?type=m3u_plus",
            "GET /m3u/***REDACTED***?type=m3u_plus",
        ),
        (
            f"url=http%3A%2F%2Fprov%2Flive%2F{USER}%2F{PW}%2F1.ts",
            "url=http%3A%2F%2Fprov%2Flive%2F***REDACTED***%2F***REDACTED***%2F1.ts",
        ),
    ],
    ids=["dir-index", "relative", "playlist-query", "m3u-query", "encoded"],
)
def test_masked_form_keeps_the_shape(text, expected):
    assert redact_log_diagnostic(text) == expected


@pytest.mark.parametrize("text", LEAKING_SHAPES.values(), ids=LEAKING_SHAPES.keys())
def test_masking_is_idempotent(text):
    once = redact_log_diagnostic(text)
    assert redact_log_diagnostic(once) == once


NEGATIVES = [
    "GET /api/channels/123/streams returned 404",
    "GET /logos/abc/def/1.png returned 404",
    "GET /epg/xmltv/2024/01/guide.xml returned 404",
    "poster /t/p/w500/abc.jpg missing",
    "GET /live/abc returned 404",
    "GET /live/abc/def returned 404",
    "GET /live/ returned 404",
    # A kind and three segments, but no numeric id after the pair.
    "GET /live/news/sports/today returned 404",
    "GET /movie/details/cast/top returned 404",
    "the channel went live at 9pm and stayed live for 3 hours",
    "GET /api/m3u/accounts returned 500",
    "GET /api/m3u/refresh/12 returned 500",
    "GET /output/m3u/default returned 500",
    "GET /api/v1/m3u/accounts returned 500",
    "playlist live/stream m3u/ entries: 12",
]


@pytest.mark.parametrize("text", NEGATIVES)
def test_ordinary_text_is_unchanged(text):
    assert redact_log_diagnostic(text) == text
    assert redact_exception_text(Exception(text)) == text
    if text not in _STORED_RULE_MASKS:
        assert redact_stored_credentials(text) == text


# The stored-text rule (SEC-9 S9-8, ``_mask_schemeless_xc_pair``) masks any
# ``/<kind>/<a>/<b>`` pair on purpose, id or not; that predates this bead and
# stays stricter than the log path, so these negatives hold on the log path only.
_STORED_RULE_MASKS = frozenset(
    {
        "GET /live/abc/def returned 404",
        "GET /live/news/sports/today returned 404",
        "GET /movie/details/cast/top returned 404",
    }
)


_ADVERSARIAL_UNITS = ["/", "a/", "%2F", "live/", ":", "live%2F", "m3u/", "/live/a/b/"]


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_log_path_is_linear_on_adversarial_input(unit):
    text = unit * (100_000 // len(unit))
    start = time.perf_counter()
    redact_log_diagnostic(text)
    redact_exception_text(Exception(text))
    redact_stored_credentials(text)
    assert time.perf_counter() - start < 3.0
