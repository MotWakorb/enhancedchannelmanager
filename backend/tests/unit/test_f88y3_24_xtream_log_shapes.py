"""Xtream Codes credential pairs in non-canonical shapes on the log path.

enhancedchannelmanager-f88y3.24 (security review S16-3). ``redact_exception_text``
-> ``redact_log_diagnostic`` -> the URL credential rules masked only the
canonical ``/<kind>/<user>/<pass>/<id>.<ext>`` tail of a URL with a scheme.
Each shape below reached the log with its pair intact. The credentials are
UNREGISTERED, so a pass proves the structural rule caught them, not the
registered-value sweep.
"""
import pytest

from log_utils import (
    redact_exception_text,
    redact_log_diagnostic,
    redact_stored_credentials,
)
from tests._cpu_cost import assert_linear_growth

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
            # The diagnostic's obfuscate_text step decodes an encoded URL and
            # hides its host like a raw one's (enhancedchannelmanager-f88y3.40).
            f"url=http%3A%2F%2Fprov%2Flive%2F{USER}%2F{PW}%2F1.ts",
            "url=http%3A%2F%2Fexample.com%2Flive%2F***REDACTED***%2F***REDACTED***%2F1.ts",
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
    # A literal slash after the pair is a path separator, not part of a
    # password, so a non-numeric segment there still keeps the pair.
    "GET /live/news/sports/today/1 returned 404",
    # A ``?`` or ``#`` inside the would-be pair ends the path (S24-5 M9).
    "GET /live/abc?ref=x/y/1 returned 404",
    "GET /live/abc#frag/y/1 returned 404",
    "GET /live/abc/def?ref=x/1 returned 404",
    # ``/m3u/<segment>`` that is not the last path segment (S24-5 M8).
    "GET /m3u/abc/def returned 404",
    # A fully encoded inner path with no id: the encoded-slash password
    # extension only applies when the path around it uses literal slashes.
    "url=http%3A%2F%2Fprov%2Flive%2Fnews%2Fsports%2Ftoday",
]


# The diagnostic's obfuscate_text step hides the host of an encoded URL as it
# does a raw one's (enhancedchannelmanager-f88y3.40); the path is still kept.
_DIAGNOSTIC_HOST_HIDDEN = {
    "url=http%3A%2F%2Fprov%2Flive%2Fnews%2Fsports%2Ftoday":
        "url=http%3A%2F%2Fexample.com%2Flive%2Fnews%2Fsports%2Ftoday",
}


@pytest.mark.parametrize("text", NEGATIVES)
def test_ordinary_text_is_unchanged(text):
    diagnostic = _DIAGNOSTIC_HOST_HIDDEN.get(text, text)
    assert redact_log_diagnostic(text) == diagnostic
    assert redact_exception_text(Exception(text)) == diagnostic
    if text not in _STORED_RULE_MASKS:
        assert redact_stored_credentials(text) == text


# The stored-text rule (SEC-9 S9-8, ``_mask_stored_xc_pair``) masks any
# ``/<kind>/<a>/<b>`` pair on purpose, id or not; that predates this bead and
# stays stricter than the log path, so these negatives hold on the log path only.
_STORED_RULE_MASKS = frozenset(
    {
        "GET /live/abc/def returned 404",
        "GET /live/news/sports/today returned 404",
        "GET /movie/details/cast/top returned 404",
        "GET /live/news/sports/today/1 returned 404",
        "GET /live/abc?ref=x/y/1 returned 404",
        "GET /live/abc#frag/y/1 returned 404",
        "GET /live/abc/def?ref=x/1 returned 404",
        # The same rule inside a percent-encoded URL (enhancedchannelmanager-f88y3.26 L1).
        "url=http%3A%2F%2Fprov%2Flive%2Fnews%2Fsports%2Ftoday",
    }
)


# ---------------------------------------------------------------------------
# Review round 1 (S24-1, S24-2, S24-3, S24-5).
# ---------------------------------------------------------------------------

def _assert_masked_everywhere(text, *secrets):
    for out in (
        redact_log_diagnostic(text),
        redact_exception_text(Exception(text)),
        redact_stored_credentials(text),
    ):
        for secret in secrets:
            assert secret not in out, out


# S24-1: punctuation after the id (a URL quoted in prose) ended the match.
PUNCTUATED = {
    "colon-scheme": f"Could not fetch http://prov.example:8080/live/{USER}/{PW}/123.ts: connection refused",
    "colon-schemeless": f"prov.example/live/{USER}/{PW}/123: timeout",
    "period-relative": f"Redirected to /live/{USER}/{PW}/123.ts.",
    "parens": f"(http://prov.example/hls/{USER}/{PW}/123)",
    "brackets": f"[http://prov.example/live/{USER}/{PW}/123.ts]",
    "comma": f"tried http://prov.example/live/{USER}/{PW}/123.ts, giving up",
    "encoded-comma": f"url=http%3A%2F%2Fprov%2Flive%2F{USER}%2F{PW}%2F1.ts%2C",
    "dash-id": f"GET /live/{USER}/{PW}/123-1.ts",
    "underscore-id": f"GET /live/{USER}/{PW}/123_1.ts",
    "double-ext": f"GET /live/{USER}/{PW}/123.ts.tmp",
    "encoded-query-id": f"GET /live/{USER}/{PW}/123%3Fx",
}


@pytest.mark.parametrize("text", PUNCTUATED.values(), ids=PUNCTUATED.keys())
def test_punctuation_after_the_id_does_not_defeat_the_rule(text):
    _assert_masked_everywhere(text, USER, PW)


@pytest.mark.parametrize("punct", [": ", ",", ".", ")", "]"])
def test_url_followed_by_punctuation_keeps_the_rest(punct):
    lead = {")": "(", "]": "["}.get(punct, "")
    text = f"at {lead}http://prov.example/live/{USER}/{PW}/123.ts{punct} end"
    out = redact_log_diagnostic(text)
    assert USER not in out and PW not in out
    assert out.endswith(f"/123.ts{punct} end")


# S24-2: ``&`` is ordinary in a path; an encoded slash can sit in a password.
def test_ampersand_in_password_is_masked():
    _assert_masked_everywhere("prov.example/live/USERX/PA&SSY/123.ts", "USERX", "PA&SSY", "SSY")


def test_encoded_slash_in_password_is_masked():
    _assert_masked_everywhere("GET http://prov.example/live/USERX/PA%2FSSY/123.ts", "USERX", "SSY")
    _assert_masked_everywhere("prov.example/live/USERX/PA%2FSSY/123.ts", "USERX", "SSY")


# S24-3: empty segments, short playlist forms, trailing slash on /m3u/.
@pytest.mark.parametrize(
    "text",
    [
        f"GET /live//{USER}/{PW}/1.ts",
        f"GET /live/{USER}//{PW}/1.ts",
        f"GET http://prov.example/playlist/{USER}/{PW}",
        f"GET /playlist/{USER}/{PW}?output=ts",
    ],
    ids=["empty-before-user", "empty-before-pass", "playlist-no-type", "playlist-query"],
)
def test_cheap_shape_variants_are_masked(text):
    _assert_masked_everywhere(text, USER, PW)


def test_m3u_token_with_trailing_slash_is_masked():
    _assert_masked_everywhere(f"GET http://prov.example/m3u/{PW}/", PW)
    assert redact_log_diagnostic(f"GET /m3u/{PW}/ failed") == "GET /m3u/***REDACTED***/ failed"


def test_playlist_query_keeps_the_query():
    assert (
        redact_log_diagnostic(f"GET /playlist/{USER}/{PW}?output=ts")
        == "GET /playlist/***REDACTED***/***REDACTED***?output=ts"
    )


# S24-5: tests that pin specific mutants.
@pytest.mark.parametrize(
    "text, secret",
    [("GET /live/user/REALPASS9/1 failed", "REALPASS9"), ("GET /live/REALUSER9/pass/1 failed", "REALUSER9")],
    ids=["user-blanked-pass-real", "user-real-pass-blanked"],
)
def test_half_blanked_pair_is_still_masked(text, secret):
    out = redact_log_diagnostic(text)
    assert secret not in out
    assert out == "GET /live/***REDACTED***/***REDACTED***/1 failed"


@pytest.mark.parametrize(
    "text",
    [
        f"GET /LIVE/{USER}/{PW}/1",
        f"GET /Live/{USER}/{PW}/1.ts",
        f"url=http%3a%2f%2fprov%2flive%2f{USER}%2f{PW}%2f1.ts",
    ],
    ids=["upper-kind", "mixed-kind", "lowercase-encoded-separators"],
)
def test_case_variants_are_masked(text):
    _assert_masked_everywhere(text, USER, PW)


# ---------------------------------------------------------------------------
# Review round 2 (S24-6, S24-7, playlist parent guard).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [f"GET /live/{USER}/{PW}/%31%32%33.ts", f"GET /live/{USER}/{PW}/%31"],
    ids=["encoded-digits-ext", "encoded-single-digit"],
)
def test_percent_encoded_digit_id_is_masked(text):
    # S24-6: masked at 50bbdb9c (the id was decoded), leaked at d72eb16d.
    _assert_masked_everywhere(text, USER, PW)


@pytest.mark.parametrize(
    "text",
    ["GET /live/a/b/1080p returned 404", "GET /live/a/b%2Fc/x returned 404"],
    ids=["resolution-not-id", "encoded-slash-no-id"],
)
def test_non_id_tail_stays_readable_on_the_log_path(text):
    # S24-7. The stored-text rule masks ``/live/<a>/<b>`` regardless, so
    # these hold on the log path only.
    assert redact_log_diagnostic(text) == text
    assert redact_exception_text(Exception(text)) == text


def test_known_limit_encoded_slash_password_at_token_start_is_not_masked():
    # Known limit: the encoded-slash password extension
    # needs a literal ``/`` before the kind, which a token starting with the
    # kind does not have. Pins today's behaviour so a change is deliberate.
    text = "GET live/USERQ/PA%2FSS/1 failed"
    assert redact_log_diagnostic(text) == text


def test_known_limit_password_with_two_encoded_slashes_is_not_masked():
    # Known limit: the extension spans one encoded slash.
    text = "GET /live/USERQ/PA%2FS%2FS/1 failed"
    assert redact_log_diagnostic(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "GET /api/playlist/123/items returned 500",
        "GET /output/playlist/abc/def returned 500",
        "GET /api/v2/playlist/abc/def returned 500",
    ],
)
def test_playlist_under_an_api_parent_is_unchanged(text):
    assert redact_log_diagnostic(text) == text
    assert redact_exception_text(Exception(text)) == text
    assert redact_stored_credentials(text) == text


_ADVERSARIAL_UNITS = [
    "/", "a/", "%2F", "live/", ":", "live%2F", "m3u/", "/live/a/b/",
    "playlist/a/b/", "live//", "/live/a/b%2Fc/", "/live/a/b/1/", "m3u//",
    "%31", "%3", "/live/a/b/%31",
]


def _log_path(text):
    return lambda: (
        redact_log_diagnostic(text),
        redact_exception_text(Exception(text)),
        redact_stored_credentials(text),
    )


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_log_path_is_linear_on_adversarial_input(unit):
    # Bead eskiw: CPU-time growth from an eighth of the input to all of it,
    # not a 3 s wall-clock bound that a loaded runner can cross.
    assert_linear_growth(lambda n: _log_path(unit * (n // len(unit))), 100_000, label=unit)
