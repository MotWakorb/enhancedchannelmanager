"""Credential-bearing URL shapes the stored-text and log redactors missed.

enhancedchannelmanager-f88y3.26 (0m06f.7.2 security review). Each shape is
tested raw, with NO registered secrets, so a pass proves the structural rule
caught the credential, not the in-memory registered-value sweep (which is
empty after a restart until the accounts are fetched again).

(a) a URL glued to a long alphanumeric prefix;
(b) an Xtream Codes ``/<kind>/<user>/<pass>/`` path whose last segment is not
    a numeric stream id;
(c) a fully percent-encoded URL;
(d) scheme-less ``user:pass@host``.
"""
import json
import re
from urllib.parse import unquote, urlsplit

import pytest

import log_utils
from log_utils import (
    redact_exception_text,
    redact_log_diagnostic,
    redact_stored_credentials,
)
from obfuscate import _JSON_ESCAPED_URL_RE, _PERCENT_ENCODED_URL_RE, _URL_RE
from tests._cpu_cost import assert_linear_growth

USER = "aliceQ7k"
PW = "pwZ9x2Lm"
SENTINEL = "***REDACTED***"


@pytest.fixture(autouse=True)
def _no_registered_secrets():
    log_utils._reset_sensitive_values_for_tests()
    yield
    log_utils._reset_sensitive_values_for_tests()


def _assert_masked(out, *secrets):
    for secret in secrets:
        assert secret not in out, out


# ---------------------------------------------------------------------------
# (a) URL glued to an alphanumeric prefix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prefix", [
    "x" * 28, "x" * 29, "x" * 40, "x" * 500, "1" * 40, "_" * 40, "a_" * 30, "Ab3" * 20,
])
@pytest.mark.parametrize("scheme", ["http", "https", "rtmp", "rtsp", "udp", "HTTP", "RTSP"])
def test_glued_prefix_userinfo_is_masked(prefix, scheme):
    text = f"{prefix}{scheme}://{USER}:{PW}@prov.example:8080/live/x"
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text),
                redact_exception_text(Exception(text))):
        _assert_masked(out, USER, PW)
    out = redact_stored_credentials(text)
    # The scheme is lower-cased with the URL, so compare the prefix case-blind.
    assert out[: len(prefix)].lower() == prefix.lower()
    assert "@prov.example:8080/live/x" in out


def test_glued_prefix_keeps_the_rest_of_the_line():
    text = "x" * 29 + f"http://{USER}:{PW}@host/ failed"
    assert redact_stored_credentials(text) == "x" * 29 + f"http://{SENTINEL}@host/ failed"


def test_url_regex_matches_a_scheme_glued_to_any_prefix():
    # The shared URL pattern itself (debug bundles use it too).
    for prefix in ("x" * 29, "x" * 200, "_" * 5, "9" * 50):
        match = _URL_RE.search(prefix + "http://u:p@h/")
        assert match is not None and match.group(0).endswith("http://u:p@h/")


# ---------------------------------------------------------------------------
# Realistic variants of the URL forms (most already masked; pinned here)
# ---------------------------------------------------------------------------

URL_VARIANTS = {
    "https": f"https://{USER}:{PW}@prov.example/get.php",
    "rtmp-port": f"rtmp://{USER}:{PW}@prov.example:1935/app/stream",
    "rtsp-ipv6": f"rtsp://{USER}:{PW}@[2001:db8::1]:554/stream",
    "udp-userinfo": f"udp://{USER}:{PW}@239.0.0.1:1234",
    "ipv6-zone": f"http://{USER}:{PW}@[fe80::1%25eth0]:8080/live",
    "upper-scheme": f"HTTPS://{USER}:{PW}@PROV.EXAMPLE/x",
    "mid-sentence": f"Refresh of account 'Prov' via http://{USER}:{PW}@prov.example:80/x failed: timeout",
    "several": (
        f"tried http://{USER}:{PW}@a.example/ then rtsp://{USER}2:{PW}3@b.example:554/s "
        f"and finally {USER}:{PW}@c.example:8080"
    ),
    "parenthesised": f"(see http://{USER}:{PW}@prov.example/x)",
    "quoted": f"url='http://{USER}:{PW}@prov.example/x'",
}


@pytest.mark.parametrize("text", URL_VARIANTS.values(), ids=URL_VARIANTS.keys())
def test_url_variants_are_masked(text):
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
        _assert_masked(out, USER, PW)


@pytest.mark.parametrize("text", URL_VARIANTS.values(), ids=URL_VARIANTS.keys())
def test_url_variants_are_idempotent(text):
    once = redact_stored_credentials(text)
    assert redact_stored_credentials(once) == once


# ---------------------------------------------------------------------------
# (b) Xtream Codes pair whose last segment is not a stream id
# ---------------------------------------------------------------------------

XC_NO_ID = {
    "trailing-slash": f"GET http://prov.example:8080/live/{USER}/{PW}/ failed",
    "text-filename": f"GET http://prov.example/live/{USER}/{PW}/yyyy.ts failed",
    "long-text-tail": f"GET http://prov.example/live/{USER}/{PW}/some-long-channel-name-tail failed",
    "movie-trailing": f"GET https://prov.example/movie/{USER}/{PW}/ failed",
    "series-text": f"GET https://prov.example/series/{USER}/{PW}/episode.mkv failed",
    "upper-scheme-kind": f"GET HTTP://prov.example/LIVE/{USER}/{PW}/ failed",
    "deeper-prefix": f"GET http://prov.example/server1/live/{USER}/{PW}/abc.m3u8 failed",
    "ipv6-host": f"GET http://[2001:db8::2]:8080/live/{USER}/{PW}/ failed",
    "no-tail": f"GET http://prov.example/live/{USER}/{PW} failed",
}


@pytest.mark.parametrize("text", XC_NO_ID.values(), ids=XC_NO_ID.keys())
def test_xc_pair_without_an_id_is_masked_in_stored_text(text):
    out = redact_stored_credentials(text)
    _assert_masked(out, USER, PW)
    assert "prov.example" in out or "2001:db8::2" in out
    assert redact_stored_credentials(out) == out


@pytest.mark.parametrize("text", [
    f"GET http://prov.example:8080/live/{USER}/{PW}/ failed",
    f"GET http://prov.example/live/{USER}/{PW}/yyyy.ts failed",
    f"GET http://prov.example/movie/{USER}/{PW}/film.mp4 failed",
    f"GET prov.example/live/{USER}/{PW}/ failed",
    f"Redirect location: '/series/{USER}/{PW}/ep.mkv'",
], ids=["trailing-slash", "ts-name", "mp4-name", "schemeless-trailing", "relative-mkv"])
def test_xc_pair_with_trailing_slash_or_media_file_is_masked_on_the_log_path(text):
    for out in (redact_log_diagnostic(text), redact_exception_text(Exception(text))):
        _assert_masked(out, USER, PW)


def test_xc_pair_keeps_the_tail_and_host():
    out = redact_stored_credentials(f"GET http://prov.example/live/{USER}/{PW}/yyyy.ts failed")
    assert out == f"GET http://prov.example/live/{SENTINEL}/{SENTINEL}/yyyy.ts failed"


def test_canonical_xc_url_is_not_masked_twice():
    # The URL rules blank the canonical pair to ``user``/``pass``; the stored
    # rule must leave that alone rather than rewriting it again.
    text = f"GET http://prov.example/live/{USER}/{PW}/123.ts failed"
    assert redact_stored_credentials(text) == "GET http://prov.example/live/user/pass/123.ts failed"


def test_kind_as_host_is_not_a_path_pair():
    # ``live`` here is the host, not a path segment.
    text = "GET http://live/news/today returned 404"
    assert redact_stored_credentials(text) == text


# ---------------------------------------------------------------------------
# (c) percent-encoded URLs
# ---------------------------------------------------------------------------

ENCODED = {
    "userinfo": f"http%3A%2F%2F{USER}%3A{PW}%40prov.example%2F",
    "lowercase-hex": f"http%3a%2f%2f{USER}%3a{PW}%40prov.example%3a8080%2flive",
    "in-outer-query": (
        f"GET https://ecm.local/proxy?url=http%3A%2F%2F{USER}%3A{PW}%40prov.example%2Fx&b=1 failed"
    ),
    "get-php-query": (
        f"next=http%3A%2F%2Fprov.example%2Fget.php%3Fusername%3D{USER}%26password%3D{PW}%26type%3Dm3u"
    ),
    "slashes-raw": f"http%3A//{USER}%3A{PW}%40prov.example/live",
    "double-encoded": f"http%253A%252F%252F{USER}%253A{PW}%2540prov.example%252F",
    "rtsp-ipv6": f"rtsp%3A%2F%2F{USER}%3A{PW}%40%5B2001%3Adb8%3A%3A1%5D%3A554%2Fs",
    "xc-no-id": f"http%3A%2F%2Fprov.example%2Flive%2F{USER}%2F{PW}%2F",
}


@pytest.mark.parametrize("text", ENCODED.values(), ids=ENCODED.keys())
def test_percent_encoded_url_is_masked(text):
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
        _assert_masked(out, USER, PW)


@pytest.mark.parametrize("text", ENCODED.values(), ids=ENCODED.keys())
def test_percent_encoded_output_stays_well_formed(text):
    out = redact_stored_credentials(text)
    # Every ``%`` still introduces a two-digit escape.
    assert re.search(r"%(?![0-9A-Fa-f]{2})", out) is None, out
    assert redact_stored_credentials(out) == out


def test_percent_encoded_userinfo_exact_output():
    text = f"http%3A%2F%2F{USER}%3A{PW}%40prov.example%2F"
    out = redact_stored_credentials(text)
    assert out == f"http%3A%2F%2F{SENTINEL}%40prov.example%2F"
    parts = urlsplit(unquote(out))
    assert parts.hostname == "prov.example"
    assert parts.password is None


def test_reencoding_keeps_the_characters_the_original_left_raw():
    # A partly encoded URL (raw ``/`` and ``.``) comes back in the same style.
    text = f"http%3A//{USER}%3A{PW}%40prov.example/live"
    assert redact_stored_credentials(text) == f"http%3A//{SENTINEL}%40prov.example/live"


def test_double_encoded_output_keeps_its_encoding_level():
    text = f"http%253A%252F%252F{USER}%253A{PW}%2540prov.example%252F"
    out = redact_stored_credentials(text)
    assert urlsplit(unquote(unquote(out))).hostname == "prov.example"
    assert unquote(unquote(out)).startswith(f"http://{SENTINEL}@")


def test_percent_encoded_clean_url_is_unchanged():
    text = "GET https://ecm.local/proxy?url=http%3A%2F%2Fprov.example%2Flogo.png failed"
    assert redact_stored_credentials(text) == text
    # (redact_log_diagnostic replaces every host by design, so not compared.)
    assert log_utils._redact_persistent_string(text) == text


# ---------------------------------------------------------------------------
# JSON-escaped (``\/``) forms: a provider's PHP JSON body quoted in an error
# ---------------------------------------------------------------------------

JSON_ESCAPED = {
    "userinfo": json.dumps({"url": f"http://{USER}:{PW}@prov.example/live"}).replace("/", "\\/"),
    "xc-path": json.dumps({"url": f"http://prov.example/live/{USER}/{PW}/1.ts"}).replace("/", "\\/"),
    "xc-schemeless": '{"path":"\\/live\\/' + USER + '\\/' + PW + '\\/123.ts"}',
}


@pytest.mark.parametrize("text", JSON_ESCAPED.values(), ids=JSON_ESCAPED.keys())
def test_json_escaped_url_is_masked_and_stays_json(text):
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
        _assert_masked(out, USER, PW)
    out = redact_stored_credentials(text)
    json.loads(out)
    assert redact_stored_credentials(out) == out


# ---------------------------------------------------------------------------
# (d) scheme-less user:pass@host
# ---------------------------------------------------------------------------

SCHEMELESS = {
    "dotted-host": f"{USER}:{PW}@prov.example.com",
    "ipv4-port-path": f"{USER}:{PW}@10.0.0.1:8080/live",
    "ipv6": f"{USER}:{PW}@[2001:db8::1]:8080",
    "single-label-with-port": f"{USER}:{PW}@dispatcharr:9191",
    "localhost": f"{USER}:{PW}@localhost",
    "mid-sentence": f"connect to {USER}:{PW}@prov.example.com failed: refused",
    "password-with-at": f"{USER}:{PW}@x@prov.example.com",
    "password-with-colon": f"{USER}:{PW}:9@prov.example.com",
    "after-equals": f"source={USER}:{PW}@prov.example.com",
    "sentence-end": f"Use {USER}:{PW}@prov.example.com.",
    "numeric-xc-pair": "123456789:987654321@prov.example.com",
}


@pytest.mark.parametrize("text", SCHEMELESS.values(), ids=SCHEMELESS.keys())
def test_schemeless_userinfo_is_masked(text):
    secrets = (USER, PW) if USER in text else ("123456789", "987654321")
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
        _assert_masked(out, *secrets)
    once = redact_stored_credentials(text)
    assert redact_stored_credentials(once) == once


def test_schemeless_userinfo_keeps_the_host():
    text = f"connect to {USER}:{PW}@prov.example.com:8080 failed"
    assert redact_stored_credentials(text) == f"connect to {SENTINEL}@prov.example.com:8080 failed"


SCHEMELESS_NEGATIVES = [
    "email me at bob@example.com",
    "10:30@venue",
    "meet at 10:30@venue.example.com",
    "doors 9:05@club.example",
    "mailto:bob@example.com",
    "Contact: bob@example.com",
    "contact:bob@example.com",
    "email:bob@example.com",
    "bob@example.com:8080",
    "see https://medium.example.com/@writer/post",
    "Error: timeout at 12:00 (bob@example.com)",
    "ratio 16:9@cinema.example",
    "M3U refresh warning: 4 streams",
    r"Group C:\_Sports",
    # IPTV channel names: a country or region code, ``:``, then a name (L4).
    "US:CNN@fubo.tv",
    "DE:ARD@zdf.de",
    "UK:BBC One@bbc.co.uk",
    "Channel USA:ESPN2@espn.com HD",
]


@pytest.mark.parametrize("text", SCHEMELESS_NEGATIVES)
def test_ordinary_text_with_at_and_colon_is_unchanged(text):
    assert redact_stored_credentials(text) == text
    assert log_utils._redact_persistent_string(text) == text


def test_ordinary_credential_after_review_examples_is_masked():
    for text in (
        "alice:s3cretPW@prov.example.com",
        "Us:s3cretPW@prov.example.com",
        "usa:s3cretPW@prov.example.com",
        "ABCD:s3cretPW@prov.example.com",
    ):
        out = redact_stored_credentials(text)
        assert "s3cretPW" not in out, out
        assert out.endswith("***REDACTED***@prov.example.com")


def test_known_limit_country_code_user_is_kept():
    # Trade-off: a user that is a two or three letter upper-case
    # code reads as a channel-name prefix (``US:CNN@fubo.tv``), so a real
    # account named like one is not masked by this rule. A registered account
    # is still swept by value.
    text = "AB:s3cretPW@prov.example.com"
    assert redact_stored_credentials(text) == text


def test_known_limit_category_word_channel_name_is_masked():
    # Trade-off: ``Sports:ESPN@sky.com`` is NOT excluded. A capitalised
    # word followed by an upper-case word cannot be told from ``Admin:SECRET1``,
    # so excluding it would open a credential gap; the name is over-masked.
    out = redact_stored_credentials("Sports:ESPN@sky.com HD")
    assert out == "***REDACTED***@sky.com HD"


@pytest.mark.parametrize("label", ["to", "email", "sip", "re", "mailto", "US", "to:email"])
def test_credential_behind_a_label_word_is_masked(label):
    # L3: a label word (or a country code) in front of ``user:pass@host`` must
    # not hide the credential after it.
    text = f"{label}:{USER}:{PW}@prov.example.com"
    for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
        _assert_masked(out, USER, PW)
    out = redact_stored_credentials(text)
    assert out == f"{label}:{SENTINEL}@prov.example.com"
    assert redact_stored_credentials(out) == out


def test_label_chain_cost_grows_linearly():
    # Four times the chain must cost well under sixteen times as much (a
    # quadratic re-read would). Bead eskiw: CPU time, best of three, the two
    # sizes measured alternately, not a wall-clock ratio.
    def call(labels):
        text = "to:" * labels + f"{USER}:{PW}@prov.example.com"
        return lambda: log_utils._redact_schemeless_userinfo(text)

    assert_linear_growth(call, 400_000, label="label chain")


@pytest.mark.parametrize("text, expected", [
    ("US:alice@example.com:pw@host.tld", "US:***REDACTED***@host.tld"),
    ("US::secret@host.tld", "US:***REDACTED***@host.tld"),
    ("to:alice@example.com:pw@host.tld", "to:***REDACTED***@host.tld"),
    ("to::secret@host.tld", "to:***REDACTED***@host.tld"),
])
def test_credential_after_a_skipped_label_is_masked_when_odd_shaped(text, expected):
    # Review L-R2-1: after a label or country code is skipped, an empty user or
    # one holding ``@`` must not end the scan unmasked; the rest is the
    # credential.
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected
    out = redact_log_diagnostic(text)
    assert "secret" not in out and ":pw@" not in out, out


def test_label_rescan_keeps_its_unchanged_cases():
    assert redact_stored_credentials("US:CNN@fubo.tv") == "US:CNN@fubo.tv"
    assert redact_stored_credentials("to:alice:pw@host.tld") == "to:***REDACTED***@host.tld"


def test_label_word_before_clock_time_is_kept():
    text = "re:10:30@venue.example.com"
    assert redact_stored_credentials(text) == text


def _stored(text):
    return lambda: redact_stored_credentials(text)


def test_label_chain_is_linear():
    for tail, masked in ((f"{USER}:{PW}@prov.example.com", True), ("x@prov.example.com", False)):
        # 600k characters: a chain re-read with a slice per label (quadratic)
        # grows about x64 for a x8 chain; one pass grows about x8 (bead
        # eskiw: CPU-time growth, not a 3 s wall-clock bound).
        assert_linear_growth(
            lambda labels, tail=tail: _stored("to:" * labels + tail), 200_000, label=tail
        )
        text = "to:" * 200_000 + tail
        out = redact_stored_credentials(text)
        # A label chain ending in an e-mail address stays; one ending in a
        # credential loses only the credential.
        assert (out == "to:" * 200_000 + f"{SENTINEL}@prov.example.com") is masked
        assert (out == text) is not masked


def test_encoded_xc_pair_without_an_id_is_masked_in_stored_text():
    # L1: the plain form is masked by the stored-text rule; the encoded form too.
    text = f"http%3A%2F%2Fprov.example.com%2Flive%2F{USER}%2F{PW}"
    out = redact_stored_credentials(text)
    _assert_masked(out, USER, PW)
    assert re.search(r"%(?![0-9A-Fa-f]{2})", out) is None
    assert redact_stored_credentials(out) == out


def test_known_limit_single_label_host_without_port_is_kept():
    # Trade-off: without a dot or a port, ``a:b@word`` cannot be told
    # from ordinary text such as ``10:30@venue``, so it is left alone.
    text = f"{USER}:{PW}@myserver"
    assert redact_stored_credentials(text) == text


# ---------------------------------------------------------------------------
# Linearity: every new pattern and the full redactors on 100k adversarial input
# ---------------------------------------------------------------------------

_ADVERSARIAL_UNITS = [
    "x", "1", "_", "a.", "a:", "a@", ":@", "a:b@", "a:b@c.", "@a.a", "a:b@c:",
    "%3A%2F%2F", "a%3A%2F%2F", "%3A", "%25", "http%3A%2F%2Fa%3Ab%40",
    ":\\/\\/", "a:\\/\\/", "\\/", "\\/live\\/a\\/b\\/", "x://", "x://a:b",
    "x://a", "/live/a/b/", "live/a/b/", "[::1]", "a:b@[", "a:b@1.1.1.",
]


# Bead eskiw: these were absolute wall-clock bounds (3 s, 1 s), which a
# loaded runner can cross and a fast host can keep a quadratic rule under.
# Each guard now measures the CPU-time growth from an eighth of the input to
# all of it (tests/_cpu_cost.assert_linear_growth).


def _redact_both(text):
    return lambda: (redact_stored_credentials(text), redact_log_diagnostic(text))


def _scan(pattern, text):
    def call():
        for _ in pattern.finditer(text):
            pass
    return call


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_redactors_are_linear_on_adversarial_input(unit):
    assert_linear_growth(lambda n: _redact_both(unit * (n // len(unit))), 100_000, label=unit)


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_new_patterns_are_linear_on_adversarial_input(unit):
    tails = (
        "", "://", "%3A%2F%2F", ":\\/\\/", "@", ":", "@a.b", ":x@a.bc",
    )
    for tail in tails:
        for pattern in (
            _URL_RE,
            _PERCENT_ENCODED_URL_RE,
            _JSON_ESCAPED_URL_RE,
            log_utils._SCHEMELESS_USERINFO_RE,
        ):
            assert_linear_growth(
                lambda n, pattern=pattern, tail=tail: _scan(pattern, unit * (n // len(unit)) + tail),
                100_000,
                label=(pattern.pattern, unit, tail),
            )


def test_long_near_miss_userinfo_runs_are_linear():
    shapes = [
        lambda n: "a" * n + ":" + "b" * n + "@",
        lambda n: "a:" + "@" * n,
        lambda n: "a:" + "@a" * (n // 2),
        lambda n: "a:@" + "a." * (n // 2) + "!",
        lambda n: "a:b@" + "a-" * (n // 2),
        lambda n: "a:b@" + "1." * (n // 2),
        lambda n: "http://" + "a" * n + "@",
        lambda n: "http%3A%2F%2F" + "a%3A" * (n // 4),
    ]
    for shape in shapes:
        assert_linear_growth(
            lambda n, shape=shape: _redact_both(shape(n)), 100_000, label=shape(16)
        )
