"""Partially percent-encoded credential forms the redactors missed.

enhancedchannelmanager-jnxki (from the f88y3.26 security review). Each form
is tested raw, with NO registered secrets, so a pass proves a structural rule
caught the credential, not the registered-value sweep (which is empty after a
restart until the accounts are fetched again).

(1) ``quote(url, safe=':/')``: a raw ``://`` with the ``@`` encoded as ``%40``
    (and ``%2540`` when double-encoded), which the URL rule did not see as a
    userinfo delimiter;
(2) a scheme separator that is only partly encoded (``http:%2F%2F``), an
    all-encoded scheme (``%68%74%74%70%3A…``), and a scheme-less
    ``alice%3Apw%40host``;
(3) a Docker-style underscore host (``alice:pw@dispatcharr_app_1:9191``).

THE AUTHORITY RULE: in an authority (after ``scheme://`` up to the first
``/``, ``?`` or ``#``) the userinfo delimiter is the LAST ``@`` or encoded
``@`` (``%40``, ``%2540``), and everything before it is userinfo to mask. A
password holding an encoded ``@`` therefore never leaves a piece behind.
"""
import re
from urllib.parse import quote, unquote

import pytest

import log_utils
import obfuscate
from log_utils import (
    redact_exception_text,
    redact_log_diagnostic,
    redact_stored_credentials,
)

from tests._cpu_cost import assert_linear_growth, cpu_seconds

USER = "aliceQ7k"
PW = "s3cretPW"
SENTINEL = "***REDACTED***"


@pytest.fixture(autouse=True)
def _no_registered_secrets():
    log_utils._reset_sensitive_values_for_tests()
    yield
    log_utils._reset_sensitive_values_for_tests()


def _all_outputs(text):
    return (
        redact_stored_credentials(text),
        log_utils._redact_persistent_string(text),
        redact_log_diagnostic(text),
        redact_exception_text(Exception(text)),
    )


def _assert_masked(text, *secrets):
    for out in _all_outputs(text):
        for secret in secrets:
            assert secret not in out, (secret, out)


def _assert_well_formed_and_idempotent(text):
    out = redact_stored_credentials(text)
    # Every ``%`` still introduces a two-digit escape.
    assert re.search(r"%(?![0-9A-Fa-f]{2})", out) is None, out
    assert redact_stored_credentials(out) == out
    persisted = log_utils._redact_persistent_string(text)
    assert log_utils._redact_persistent_string(persisted) == persisted


def _encode_all(text):
    return "".join("%%%02X" % ord(c) for c in text)


# ---------------------------------------------------------------------------
# (1) raw ``://`` with an encoded ``@`` in the authority
# ---------------------------------------------------------------------------

_PLAIN = {
    "http-path": f"http://{USER}:{PW}@prov.example.com/x",
    "https-port": f"https://{USER}:{PW}@prov.example.com:8443/get.php?type=m3u",
    "rtsp-ip": f"rtsp://{USER}:{PW}@10.0.0.7:554/stream",
    "no-path": f"http://{USER}:{PW}@prov.example.com",
    "query-only": f"http://{USER}:{PW}@prov.example.com?x=1",
    "underscore-host": f"http://{USER}:{PW}@dispatcharr_app_1:9191/api",
}
QUOTED = {}
for _name, _url in _PLAIN.items():
    QUOTED[f"{_name}-quote"] = quote(_url, safe=":/")
    QUOTED[f"{_name}-quote-in-text"] = f"GET {quote(_url, safe=':/')} failed: 401"
    QUOTED[f"{_name}-double"] = quote(quote(_url, safe=":/"), safe=":/")
QUOTED["lowercase-hex"] = f"http://{USER}:{PW}%40prov.example.com/x"
QUOTED["no-password"] = f"http://{PW}%40prov.example.com/x"


@pytest.mark.parametrize("text", QUOTED.values(), ids=QUOTED.keys())
def test_quoted_authority_is_masked(text):
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


def test_quoted_authority_exact_output_keeps_host_and_delimiter():
    text = quote(f"http://{USER}:{PW}@prov.example.com/x", safe=":/")
    assert text == f"http://{USER}:{PW}%40prov.example.com/x"
    assert redact_stored_credentials(text) == f"http://{SENTINEL}%40prov.example.com/x"
    assert log_utils._redact_persistent_string(text) == f"http://{SENTINEL}%40prov.example.com/x"


def test_double_encoded_authority_exact_output():
    text = f"GET http://{USER}:{PW}%2540prov.example.com:8080/x failed"
    assert redact_stored_credentials(text) == (
        f"GET http://{SENTINEL}%2540prov.example.com:8080/x failed"
    )


@pytest.mark.parametrize("text, expected", [
    # A literal ``@`` delimiter AND an encoded one in the password: the last
    # delimiter wins, so nothing of the password survives.
    ("http://alice:p%40ss@host.example/x", f"http://{SENTINEL}@host.example/x"),
    ("http://al%40ice:p%40ss@host.example/x", f"http://{SENTINEL}@host.example/x"),
    ("http://alice:p%40ss%40host.example/x", f"http://{SENTINEL}%40host.example/x"),
    ("http://alice:p@ss%40host.example/x", f"http://{SENTINEL}%40host.example/x"),
    ("http://alice:p%2540ss%2540host.example/x", f"http://{SENTINEL}%2540host.example/x"),
    ("http://alice:p%40ss@host.example:8080?a=1", f"http://{SENTINEL}@host.example:8080?a=1"),
], ids=["enc-in-pw-raw-delim", "enc-in-user-and-pw", "enc-in-pw-enc-delim",
        "raw-in-pw-enc-delim", "double-enc", "port-and-query"])
def test_authority_delimiter_is_the_last_at_or_encoded_at(text, expected):
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected
    assert obfuscate.redact_url_credentials(text) == expected
    for out in _all_outputs(text):
        assert "ss@" not in out and "ss%40" not in out and "ss%2540" not in out, out
        assert "p%40" not in out and "p@ss" not in out, out


def test_encoded_at_after_the_authority_is_not_a_delimiter():
    # The authority ends at the first ``/``, ``?`` or ``#``: a ``%40`` in the
    # path, query or fragment is data.
    for text in (
        "http://prov.example.com/users/bob%40example.com",
        "http://prov.example.com/?to=bob%40example.com",
        "https://medium.example.com/%40writer/post",
    ):
        assert redact_stored_credentials(text) == text
        assert log_utils._redact_persistent_string(text) == text
    # Stored text masks a token-like fragment by the f88y3.20 rule, so the
    # fragment case is checked on the log path only.
    text = "http://prov.example.com#bob%40example.com"
    assert log_utils._redact_persistent_string(text) == text


def test_ipv6_zone_id_is_not_a_delimiter():
    # ``%2540`` inside a bracketed IPv6 literal is the zone id ``40``.
    text = "http://[fe80::1%2540]:8080/x"
    assert redact_stored_credentials(text) == text
    assert log_utils._redact_persistent_string(text) == text


def test_encoded_userinfo_before_an_ipv6_host_fails_closed():
    # ``urlsplit`` rejects an IPv6 literal behind an encoded ``@`` ("Invalid
    # IPv6 URL"), so the whole URL becomes the sentinel. The URL pattern takes
    # the bracketed host and what follows with it, so no piece is left behind.
    text = f"GET http://{USER}:{PW}%40[fe80::1%2540]:8080/x failed"
    assert redact_stored_credentials(text) == f"GET {SENTINEL} failed"
    assert log_utils._redact_persistent_string(text) == f"GET {SENTINEL} failed"
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


def test_url_regex_keeps_an_ipv6_authority_after_encoded_userinfo_whole():
    match = obfuscate._URL_RE.search(f"see http://u:p%40[::1]:80/x now")
    assert match is not None and match.group(0) == "http://u:p%40[::1]:80/x"


# ---------------------------------------------------------------------------
# (2) partly or fully encoded scheme separators, scheme-less encoded userinfo
# ---------------------------------------------------------------------------

ENCODED_SCHEME = {
    "raw-colon-enc-slashes": f"http:%2F%2F{USER}:{PW}@prov.example.com%2Fx",
    "raw-colon-all-enc": f"http:%2F%2F{USER}%3A{PW}%40prov.example.com%2Fx",
    "raw-colon-mixed-slashes": f"http:/%2F{USER}%3A{PW}%40prov.example.com/x",
    "raw-colon-mixed-slashes-2": f"http:%2F/{USER}%3A{PW}%40prov.example.com/x",
    "raw-colon-single-label": f"http:%2F%2F{USER}:{PW}@dispatcharr%2Fx",
    "raw-colon-double": f"http:%252F%252F{USER}%253A{PW}%2540prov.example.com%252Fx",
    "all-encoded-scheme": f"%68%74%74%70%3A%2F%2F{USER}%3A{PW}%40prov.example.com%2Fx",
    "all-encoded-scheme-lower": f"%68%74%74%70%3a%2f%2f{USER}%3a{PW}%40prov.example.com%2fx",
    "every-char-encoded": _encode_all(f"http://{USER}:{PW}@prov.example.com/x"),
    "every-char-single-label": _encode_all(f"rtsp://{USER}:{PW}@camera:554/s"),
    "every-char-double": quote(_encode_all(f"http://{USER}:{PW}@prov.example.com/x"), safe=""),
    "enc-scheme-raw-sep": f"%68ttp://{USER}:{PW}@dispatcharr/x",
    "enc-scheme-in-query": (
        f"GET https://ecm.local/p?u={_encode_all('https:')}%2F%2F{USER}%3A{PW}%40h.example&b=1"
    ),
}


@pytest.mark.parametrize("text", ENCODED_SCHEME.values(), ids=ENCODED_SCHEME.keys())
def test_encoded_scheme_forms_are_masked(text):
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


def test_raw_colon_encoded_slashes_keeps_the_scheme():
    text = f"GET http:%2F%2F{USER}:{PW}@prov.example.com%2Fx failed"
    expected = f"GET http:%2F%2F{SENTINEL}@prov.example.com%2Fx failed"
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected


def test_all_encoded_scheme_decodes_to_a_masked_url():
    text = f"%68%74%74%70%3A%2F%2F{USER}%3A{PW}%40prov.example.com%2Fx"
    out = redact_stored_credentials(text)
    assert unquote(out) == f"http://{SENTINEL}@prov.example.com/x"


def test_raw_colon_encoded_slashes_single_label_exact():
    text = f"http:%2F%2F{USER}:{PW}@dispatcharr%2Fx"
    assert redact_stored_credentials(text) == f"http:%2F%2F{SENTINEL}@dispatcharr%2Fx"


SCHEMELESS_ENCODED = {
    "all-encoded": f"{USER}%3A{PW}%40prov.example.com",
    "lower-hex": f"{USER}%3a{PW}%40prov.example.com",
    "raw-colon": f"{USER}:{PW}%40prov.example.com",
    "raw-at": f"{USER}%3A{PW}@prov.example.com",
    "double": f"{USER}%253A{PW}%2540prov.example.com",
    "ipv4-port": f"{USER}%3A{PW}%4010.0.0.1:8080",
    "port-encoded-colon": f"{USER}%3A{PW}%40prov.example.com%3A8080",
    "single-label-encoded-port": f"{USER}%3A{PW}%40dispatcharr%3A9191",
    "underscore-encoded-port": f"{USER}%3A{PW}%40dispatcharr_app_1%253A9191",
    "in-query": f"GET https://ecm.local/p?src={USER}%3A{PW}%40prov.example.com&b=1 failed",
    "after-equals": f"source={USER}%3A{PW}%40prov.example.com",
    "mid-sentence": f"connect to {USER}%3A{PW}%40prov.example.com failed",
    "pw-with-enc-at": f"{USER}%3Ap%40{PW}%40prov.example.com",
    "pw-with-raw-at": f"{USER}%3Ap@{PW}%40prov.example.com",
    "underscore-host": f"{USER}%3A{PW}%40dispatcharr_app_1:9191",
}


@pytest.mark.parametrize("text", SCHEMELESS_ENCODED.values(), ids=SCHEMELESS_ENCODED.keys())
def test_schemeless_encoded_userinfo_is_masked(text):
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


@pytest.mark.parametrize("text, expected", [
    (f"{USER}%3A{PW}%40prov.example.com", f"{SENTINEL}%40prov.example.com"),
    (f"{USER}:{PW}%40prov.example.com:8080/live", f"{SENTINEL}%40prov.example.com:8080/live"),
    (f"{USER}%3A{PW}@prov.example.com", f"{SENTINEL}@prov.example.com"),
    (f"{USER}%3Ap%40ss%40prov.example.com", f"{SENTINEL}%40prov.example.com"),
    (f"to%3A{USER}%3A{PW}%40prov.example.com", f"to%3A{SENTINEL}%40prov.example.com"),
    (f"US%3A{USER}%3A{PW}%40prov.example.com", f"US%3A{SENTINEL}%40prov.example.com"),
    # Review L-R2-1, encoded: after a skipped label, a user holding an encoded
    # ``@`` is part of the credential.
    (f"US%3Abob%40example.com%3A{PW}%40host.tld", f"US%3A{SENTINEL}%40host.tld"),
    (f"to%3A%3A{PW}%40host.tld", f"to%3A{SENTINEL}%40host.tld"),
])
def test_schemeless_encoded_userinfo_exact_output(text, expected):
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected


ENCODED_NEGATIVES = [
    # The f88y3.26 trade-offs, encoded: e-mail addresses, clock times, label
    # words and country-code channel names stay readable.
    "bob%40example.com",
    "mailto%3Abob%40example.com",
    "email%3Abob%40example.com",
    "Contact%3A bob%40example.com",
    "10%3A30%40venue.example.com",
    "re%3A10%3A30%40venue.example.com",
    "US%3ACNN%40fubo.tv",
    "DE%3AARD%40zdf.de",
    "q=US%3ACNN%40fubo.tv&page=2",
    "https://ecm.local/search?q=US%3ACNN%40fubo.tv",
    "50%25 of 10%3A30 slots",
    "GET https://ecm.local/proxy?url=http%3A%2F%2Fprov.example%2Flogo.png failed",
    "http:%2F%2Fprov.example.com%2Flogo.png",
    "%68%74%74%70%3A%2F%2Fprov.example.com%2Flogo.png",
]


@pytest.mark.parametrize("text", ENCODED_NEGATIVES)
def test_encoded_ordinary_text_is_unchanged(text):
    assert redact_stored_credentials(text) == text
    assert log_utils._redact_persistent_string(text) == text


# A user name that is itself an e-mail address, its ``@`` encoded (as a URL
# encoder writes it). The user may hold an encoded ``@``; only an encoded
# ``:`` ends it.
EMAIL_USER = {
    "raw-colon-raw-at": "connect bob%40corp.com:Pw7secretQ@provider.example.com:8080 refused",
    "bare": "bob%40corp.com:Pw7secretQ@host.tld",
    "fully-encoded": "bob%40corp.com%3APw7secretQ%40host.tld",
    "encoded-colon": "bob%40corp.com%3APw7secretQ%40h.example.com",
    "double-encoded": "bob%2540corp.com%253APw7secretQ%2540h.example.com",
    "single-label-port": "bob%40corp.com:Pw7secretQ@dispatcharr:9191",
}


@pytest.mark.parametrize("text", EMAIL_USER.values(), ids=EMAIL_USER.keys())
def test_email_address_user_is_masked(text):
    _assert_masked(text, "Pw7secretQ", "bob%40corp", "bob%2540corp")
    _assert_well_formed_and_idempotent(text)


def test_email_address_user_exact_output():
    text = "connect bob%40corp.com:Pw7secretQ@provider.example.com:8080 refused"
    assert redact_stored_credentials(text) == (
        f"connect {SENTINEL}@provider.example.com:8080 refused"
    )
    text = "bob%40corp.com%3APw7secretQ%40h.example.com"
    assert redact_stored_credentials(text) == f"{SENTINEL}%40h.example.com"


@pytest.mark.parametrize("text", [
    "contact bob%40example.com",
    "mailto%3Abob%40example.com",
    "US%3ACNN%40fubo.tv",
    "mail to bob%40corp.com%2C alice%40corp.com",
])
def test_encoded_email_text_stays_readable(text):
    assert redact_stored_credentials(text) == text
    assert log_utils._redact_persistent_string(text) == text


# An encoded ``@`` past the encoded URL's own path, query or fragment. The
# userinfo is masked through the last ``@``, so the URL's host and path may go
# with it (trade-off, failing closed: cutting the authority at an encoded
# ``/``, ``?`` or ``#`` could land inside a password). The scheme and the text
# around the URL stay, and the output stays well-formed.
ENCODED_AT_AFTER_AUTHORITY = [
    "GET /login?return=https%3A%2F%2Fapp.example.com%2Finvite%3Femail%3Dbob%2540corp.com failed",
    "GET /login?next=https%3A%2F%2Fapp.example.com%2Fp%3Fe%3Dbob%40x.com failed",
    "GET /login?next=http:%2F%2Fexample.com%2Fu%2Fbob%40x.com failed",
    "GET /login?next=http:%2F%2Fexample.com%23bob%40x.com failed",
    "GET /login?next=http%253A%252F%252Fexample.com%252Fu%252Fbob%2540x.com failed",
]


@pytest.mark.parametrize("text", ENCODED_AT_AFTER_AUTHORITY)
def test_encoded_at_after_the_encoded_authority_fails_closed(text):
    for out in (redact_stored_credentials(text), log_utils._redact_persistent_string(text)):
        assert out.startswith("GET /login?") and out.endswith(" failed"), out
        assert re.search(r"%(?![0-9A-Fa-f]{2})", out) is None, out
    _assert_well_formed_and_idempotent(text)


def test_credential_before_an_encoded_path_at_is_masked():
    text = f"next=http:%2F%2F{USER}:{PW}@prov.example.com%2Fu%2Fbob%40x.com"
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)
    assert redact_stored_credentials(text).startswith(f"next=http:%2F%2F{SENTINEL}")


# A password holding ``/``, ``?`` or ``#`` encoded at the ``//`` level, as
# ``quote(url, safe=":@")`` writes it: the mask must cover the whole password.
R2_PASSWORD_SEPARATORS = {
    "slash": "next=http:%2F%2Faliceq:Pw9%2FSecretX@host.com",
    "question-email-user": "next=http:%2F%2Fbob%40corp.com:Pw9%3FSecretX@host.com",
    "hash-with-path": "next=http:%2F%2Faliceq:Pw9%23SecretX@host.com%2Flive",
    "slash-double": "next=http:%252F%252Faliceq:Pw9%252FSecretX@host.com",
    "question-triple": "next=http:%25252F%25252Faliceq:Pw9%25253FSecretX@host.com",
}


@pytest.mark.parametrize("text", R2_PASSWORD_SEPARATORS.values(), ids=R2_PASSWORD_SEPARATORS.keys())
def test_password_holding_an_encoded_separator_is_masked_whole(text):
    _assert_masked(text, "Pw9", "SecretX", "aliceq", "bob%40corp")
    _assert_well_formed_and_idempotent(text)


@pytest.mark.parametrize("text, expected", [
    ("http:%2F%2Falice:p@ss@prov.example.com%2Fx", f"http:%2F%2F{SENTINEL}@prov.example.com%2Fx"),
    ("http:%2F%2Falice:p%40ss@prov.example.com%2Fx", f"http:%2F%2F{SENTINEL}@prov.example.com%2Fx"),
    ("http:%2F%2Falice:p@ss%40prov.example.com%2Fx", f"http:%2F%2F{SENTINEL}%40prov.example.com%2Fx"),
])
def test_encoded_scheme_password_holding_an_at_is_masked_whole(text, expected):
    # The userinfo of an encoded URL's authority ends at its LAST ``@``.
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected
    _assert_masked(text, "alice", "ss@", "ss%40")


# A seeded regression corpus of URLs built the way the standard library
# builds them: a credential URL, its password raw or component-encoded, then
# ``quote`` with a given safe set, one to three times. The password holds
# ``/``, ``?``, ``#``, ``@`` or ``:``; some users are e-mail addresses. The
# password must never survive either redactor. A raw ``/`` in a password left
# raw by the safe set is a known limit, so that combination is not built.
_CORPUS_SAFE_SETS = ("", ":/", ":@", ":/@")
_CORPUS_SPECIALS = "/?#@:"
_CORPUS_HOSTS = ("prov.example.com", "10.0.0.5:8080", "dispatcharr:9191", "prov.example.com:8443")


def _corpus():
    import random

    rng = random.Random(20261206)
    cases = []
    for index in range(40):
        special = _CORPUS_SPECIALS[index % len(_CORPUS_SPECIALS)]
        head, tail = f"Pw{rng.randrange(10**5, 10**6)}", f"Sx{rng.randrange(10**5, 10**6)}"
        password = head + special + tail
        user = rng.choice(("alice", "bob@corp.com", "svc_user", "u1"))
        host = _CORPUS_HOSTS[index % len(_CORPUS_HOSTS)]
        path = rng.choice(("", "/", "/live/1.ts", "/get.php?type=m3u"))
        for component_encoded in (False, True):
            pw = quote(password, safe="") if component_encoded else password
            us = quote(user, safe="") if component_encoded else user
            url = f"http://{us}:{pw}@{host}{path}"
            for safe in _CORPUS_SAFE_SETS:
                if special == "/" and "/" in safe and not component_encoded:
                    continue
                text = url
                for _ in (1, 2, 3):
                    text = quote(text, safe=safe)
                    cases.append((head, tail, f"next={text} failed"))
    return cases


_CORPUS = _corpus()


def test_regression_corpus_is_sizeable():
    assert len(_CORPUS) >= 300


def test_regression_corpus_never_leaks_the_password():
    leaks = []
    for head, tail, text in _CORPUS:
        for out in (redact_stored_credentials(text), redact_log_diagnostic(text)):
            if head in out or tail in out:
                leaks.append((text, out))
    assert not leaks, leaks[:5]


# Up to three encoding levels of ``:`` and ``@`` are read (``%3A``, ``%253A``,
# ``%25253A``).
TRIPLE_ENCODED = {
    "schemeless": f"{USER}%25253A{PW}%252540prov.example.com",
    "schemeless-raw-colon": f"{USER}:{PW}%252540prov.example.com",
    "authority": f"http://{USER}:{PW}%252540prov.example.com/x",
}


@pytest.mark.parametrize("text", TRIPLE_ENCODED.values(), ids=TRIPLE_ENCODED.keys())
def test_triple_encoded_separators_are_masked(text):
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


def test_triple_encoded_schemeless_exact_output():
    text = f"{USER}%25253A{PW}%252540prov.example.com"
    assert redact_stored_credentials(text) == f"{SENTINEL}%252540prov.example.com"


def test_all_encoded_scheme_with_raw_separator():
    # A raw ``://`` is left to the URL rules. ``_URL_RE`` reads the raw
    # letters before it as the scheme, so a partly encoded scheme is masked.
    text = f"%68ttp://{USER}:{PW}@dispatcharr/x"
    assert redact_stored_credentials(text) == f"%68ttp://{SENTINEL}@dispatcharr/x"
    # With every scheme character encoded, the scheme-less rule masks a host
    # that is dotted, an IP address or has a port; the stream-path and
    # credential-query rules still apply.
    text = f"%68%74%74%70://{USER}:{PW}@prov.example.com/x"
    assert redact_stored_credentials(text) == f"%68%74%74%70://{SENTINEL}@prov.example.com/x"
    text = f"%68%74%74%70://prov.example.com/live/{USER}/{PW}/1.ts"
    _assert_masked(text, USER, PW)
    # Known limit: a single-label host with no port is not masked in this
    # shape, which no standard encoder writes.
    text = f"%68%74%74%70://{USER}:{PW}@dispatcharr/x"
    assert redact_stored_credentials(text) == text


def test_known_limit_userinfo_mixing_encoding_levels():
    # Known limit: a URL whose userinfo mixes encoding levels (a ``//`` encoded
    # twice, a raw ``@`` in an e-mail user name, a ``?`` encoded once in the
    # password and the delimiting ``@`` encoded twice). The scheme-less rule
    # ends the userinfo at the first ``@`` that a host follows, and decoding
    # one level cuts the authority at the ``?``, so the password after the
    # e-mail user's domain is not masked. No standard encoder writes this
    # shape. Pinned so that a change is deliberate.
    text = "https%253A%252F%252FbobQ9z@corp.com:S3CRETAAA%3FBBBPW2%2540dispatcharr/live/x/y/1.ts"
    expected = (
        "https%253A%252F%252F***REDACTED***@corp.com:S3CRETAAA%3FBBBPW2%2540dispatcharr"
        "/live/***REDACTED***/***REDACTED***/1.ts"
    )
    assert redact_stored_credentials(text) == expected
    assert log_utils._redact_persistent_string(text) == expected
    # The diagnostic's obfuscate_text step decodes the span and replaces its
    # whole authority, password included (enhancedchannelmanager-f88y3.40).
    diagnostic = redact_log_diagnostic(text)
    assert "S3CRETAAA" not in diagnostic
    assert "bobQ9z" not in diagnostic
    assert diagnostic.endswith("/live/***REDACTED***/***REDACTED***/1.ts")


def test_encoded_country_code_user_keeps_the_known_limit():
    # The country-code trade-off holds in the encoded form too: a two or three
    # letter upper-case user reads as a channel-name prefix.
    text = "AB%3As3cretPW%40prov.example.com"
    assert redact_stored_credentials(text) == text


# ---------------------------------------------------------------------------
# (3) Docker-style underscore hosts
# ---------------------------------------------------------------------------

UNDERSCORE_HOSTS = {
    "compose-v1": f"{USER}:{PW}@dispatcharr_app_1:9191",
    "compose-v1-path": f"{USER}:{PW}@dispatcharr_app_1:9191/api/accounts",
    "ecm-container": f"{USER}:{PW}@ecm_ecm_1:6100",
    "leading-underscore": f"{USER}:{PW}@_svc:80",
    "mid-sentence": f"connect to {USER}:{PW}@dispatcharr_app_1:9191 failed: refused",
    "after-equals": f"url={USER}:{PW}@dispatcharr_app_1:9191",
    "label-in-front": f"to:{USER}:{PW}@dispatcharr_app_1:9191",
}


@pytest.mark.parametrize("text", UNDERSCORE_HOSTS.values(), ids=UNDERSCORE_HOSTS.keys())
def test_underscore_host_with_port_is_masked(text):
    _assert_masked(text, USER, PW)
    _assert_well_formed_and_idempotent(text)


def test_underscore_host_exact_output_keeps_host():
    text = f"connect to {USER}:{PW}@dispatcharr_app_1:9191 failed"
    assert redact_stored_credentials(text) == f"connect to {SENTINEL}@dispatcharr_app_1:9191 failed"


@pytest.mark.parametrize("text", [
    # Trade-off: ``_`` is accepted only in a single-label host that
    # carries a port. Without a port (or in a dotted name) a ``word_word`` host
    # cannot be told from a code identifier in an error message.
    f"{USER}:{PW}@dispatcharr_app_1",
    "handler:on_message@bot_core.dispatch",
    "pkg:fn@my_obj.my_attr",
    "10:30@team_room:5",
    "US:CNN@fubo_tv:80",
])
def test_underscore_host_trade_off_is_kept(text):
    assert redact_stored_credentials(text) == text
    assert log_utils._redact_persistent_string(text) == text


# ---------------------------------------------------------------------------
# Linearity: 100k-character adversarial input
# ---------------------------------------------------------------------------

_ADVERSARIAL_UNITS = [
    "%40", "%25", ":", "_", "%3A", "%2540", "%253A", "%2F", "%252F", "a%40",
    "a%3A", "a:b%40", "a%3Ab%40", "a%3Ab%40c.", "a:b@c_", "a:b@c_:", "a_:",
    "_:", ":_@", "%68", "%68%74", "http:%2F%2F", "h:%2F", "%3A%2F%2F",
    "http://a%40", "x://a%40", "x://a:b%40", "a:b%40[", "x://[a%2540",
    "%2525", "%25%40", "%40:", "a%40b%40", "to%3A", "to:",
    "a:b@c%3A", "a%3Ab%40c_%3A", "%3A9", "a:b%40c%253A1",
]


# Bead eskiw: these were absolute wall-clock bounds (3 s, 1 s). A quadratic
# rule on 100,000 characters costs from a few to about 18 CPU s depending on
# the host, so no absolute bound both survives a loaded runner and fails the
# regression everywhere. Each guard now measures the CPU-time growth from a
# quarter of the input to all of it (tests/_cpu_cost.assert_linear_growth).


def _redact_both(text):
    return lambda: (redact_stored_credentials(text), redact_log_diagnostic(text))


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_redactors_are_linear_on_adversarial_input(unit):
    assert_linear_growth(lambda n: _redact_both(unit * (n // len(unit))), 100_000, label=unit)


def _scan(pattern, text):
    def call():
        for _ in pattern.finditer(text):
            pass
    return call


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_patterns_are_linear_on_adversarial_input(unit):
    tails = ("", "://", "%3A%2F%2F", ":%2F%2F", "@", "%40", ":", "%40a.b", ":x%40a.bc", "@a_b:1")
    for tail in tails:
        for pattern in (
            obfuscate._URL_RE,
            obfuscate._PERCENT_ENCODED_URL_RE,
            log_utils._SCHEMELESS_USERINFO_RE,
        ):
            assert_linear_growth(
                lambda n, pattern=pattern, tail=tail: _scan(pattern, unit * (n // len(unit)) + tail),
                100_000,
                label=(pattern.pattern, unit, tail),
            )


# Each sample is built from its length, so the same shape is measured at two
# sizes (the 100,000-character size is the one these guards always used).
_NEAR_MISS_SHAPES = [
    lambda n: "http://" + "a%40" * (n // 4),
    lambda n: "http://" + "%2525" * (n // 5) + "40",
    lambda n: "http://" + "%25" * (n // 3) + "40@h",
    lambda n: "a" * n + "%3A" + "b" * n + "%40",
    lambda n: "a%3A" + "%40" * (n // 3),
    lambda n: "a%3A" + "%40a" * (n // 4),
    lambda n: "a%3A" + "b%40" * (n // 4) + "!",
    lambda n: "a:b%40" + "a_" * (n // 2),
    lambda n: "a:b@" + "_" * n,
    lambda n: "a:b@" + "_" * n + ":1",
    lambda n: "%68" * (n // 3) + "%3A%2F%2F",
    lambda n: "http:" + "%2F" * (n // 3),
    lambda n: "to%3A" * (n // 5) + f"{USER}%3A{PW}%40prov.example.com",
]


@pytest.mark.parametrize("shape", _NEAR_MISS_SHAPES, ids=lambda s: s(16)[:16])
def test_long_near_miss_runs_are_linear(shape):
    assert_linear_growth(lambda n: _redact_both(shape(n)), 100_000, label=shape(16))


def test_encoded_label_chain_cost_grows_linearly():
    # CPU time on this thread, not wall clock (bead ip0eg): the wall-clock
    # ratio failed at 0.407 s against 8 x 0.049 s while Vitest shared the CPUs.
    def best(labels):
        text = "to%3A" * labels + f"{USER}%3A{PW}%40prov.example.com"
        return cpu_seconds(lambda: log_utils._redact_schemeless_userinfo(text))

    small, large = best(50_000), best(200_000)
    assert large < 8 * small, (small, large)
