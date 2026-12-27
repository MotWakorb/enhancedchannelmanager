"""``scrub_upstream_error_text`` keeps the HTTP status and names the real
upstream (enhancedchannelmanager-6qem7).

Bead rd8k1 fixed ``upstream_error_detail``: every detail now starts with a
fixed sentence naming the upstream and the HTTP status, and the upstream is
named only from ECM's own code (the fixed prefix of a hand-built client
error, or the tag the Dispatcharr client puts on its requests). The stored
text scrub still did neither: an embedded ``"<prefix> failed: <status> -
<JSON>"`` became the body message alone, and the fixed sentences it fell back
to always said Dispatcharr, whatever the upstream.

Now each embedded failure becomes ``"failed: "`` followed by the same detail
``upstream_error_detail`` gives for that error, and httpx
``raise_for_status`` text, which names no upstream ECM can trust, is the
fixed sentence for "The remote server". No raw body or URL is kept.
"""
from __future__ import annotations

import json

import pytest

from dispatcharr_client import scrub_upstream_error_text, upstream_error_detail

XC_USER = "synthetic-xc-user-6qem7-5b21"
XC_PASS = "synthetic-xc-pass-6qem7-a3f0"
PROVIDER_URL = f"http://synthetic-provider-6qem7.invalid/get.php?username={XC_USER}&password={XC_PASS}"
INTERNAL_URL = "http://dispatcharr-6qem7.internal:9191"
SECRETS = (XC_USER, XC_PASS, "synthetic-provider-6qem7", "dispatcharr-6qem7")


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {text!r}"


def _failure(prefix: str, status: int, body) -> str:
    return f"{prefix} failed: {status} - {json.dumps(body)}"


# ---------------------------------------------------------------------------
# The status is kept beside the message
# ---------------------------------------------------------------------------


def test_an_embedded_dispatcharr_failure_keeps_its_status():
    text = _failure("Channel creation", 400, {
        "name": ["This field may not be blank."], "url": [f"Bad {PROVIDER_URL}"],
    })

    out = scrub_upstream_error_text(text)

    assert out == (
        "Channel creation failed: Dispatcharr rejected the request (HTTP 400): "
        "name: This field may not be blank. url: Bad [URL omitted]"
    )
    _assert_clean(out)


def test_a_body_with_nothing_safe_is_the_fixed_sentence_for_its_status():
    out = scrub_upstream_error_text(_failure("Stream creation", 500, {"count": 3}))

    assert out == "Stream creation failed: Dispatcharr returned an error (HTTP 500)."


# ---------------------------------------------------------------------------
# The upstream is the one ECM's own code names
# ---------------------------------------------------------------------------


def test_an_acme_failure_is_named_as_the_acme_authority():
    out = scrub_upstream_error_text(_failure("ACME request", 400, {"detail": "Bad nonce"}))

    assert out == (
        "ACME request failed: The ACME certificate authority rejected the "
        "request (HTTP 400): Bad nonce"
    )


def test_an_unknown_prefix_is_never_named_dispatcharr():
    out = scrub_upstream_error_text(_failure("Webhook post", 403, {"detail": "Nope"}))

    assert out == "Webhook post failed: The remote server refused the request (HTTP 403): Nope"


def test_a_wrapped_failure_is_named_by_the_prefix_right_before_it():
    text = "Restore failed: " + _failure("Stream creation", 422, {"name": ["Too long."]})

    out = scrub_upstream_error_text(text)

    assert out == (
        "Restore failed: Stream creation failed: Dispatcharr rejected the "
        "request (HTTP 422): name: Too long."
    )


def test_each_failure_in_one_text_is_named_by_its_own_prefix():
    text = (
        "2 action(s) failed during this run ('R' create_channel: "
        + _failure("Channel creation", 400, {"name": ["This field is required."]})
        + "; 'R' renew: "
        + _failure("ACME request", 429, {"detail": "Slow down"})
        + ")"
    )

    out = scrub_upstream_error_text(text)

    assert out == (
        "2 action(s) failed during this run ('R' create_channel: Channel "
        "creation failed: Dispatcharr rejected the request (HTTP 400): name: "
        "This field is required.; 'R' renew: ACME request failed: The ACME "
        "certificate authority rejected the request (HTTP 429): Slow down)"
    )


def test_httpx_status_text_keeps_its_status_and_names_no_upstream():
    """httpx text names a URL, never an upstream ECM can trust."""
    text = (
        f"Server error '502 Bad Gateway' for url '{INTERNAL_URL}/api/channels/channels/5/'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/502"
    )

    out = scrub_upstream_error_text(f"Failed to delete channel 5: {text}")

    assert out == "Failed to delete channel 5: The remote server returned an error (HTTP 502)."
    _assert_clean(out)


# ---------------------------------------------------------------------------
# Same wording as rd8k1's detail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("prefix", "status", "body"), [
    ("Channel creation", 400, {"name": ["This field is required."]}),
    ("Channel group creation", 409, {"detail": "Exists"}),
    ("Logo upload", 413, ["Too big", f"see {PROVIDER_URL}"]),
    ("ACME request", 503, {"type": "urn:ietf:params:acme:error:serverInternal"}),
    ("Unlisted thing", 404, {"detail": "Gone"}),
])
def test_the_stored_text_matches_upstream_error_detail(prefix, status, body):
    text = _failure(prefix, status, body)

    out = scrub_upstream_error_text(text)

    assert out == f"{prefix} failed: {upstream_error_detail(Exception(text))}"
    _assert_clean(out)


def test_a_credential_field_keeps_the_status_and_drops_the_value():
    """The whole-text pass that follows masks ``password: <word>`` once more,
    so the withheld-value sentence reads differently from the detail; the
    status and the upstream are kept and the value never is."""
    out = scrub_upstream_error_text(
        _failure("User creation", 400, {"password": [f"{XC_PASS} is too common"]})
    )

    assert out.startswith("User creation failed: Dispatcharr rejected the request (HTTP 400): password: ")
    _assert_clean(out)
