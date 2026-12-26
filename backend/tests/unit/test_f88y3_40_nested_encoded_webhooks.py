"""Webhook URLs nested in another URL, or encoded, are masked (enhancedchannelmanager-f88y3.40).

Three gaps from the 0.18.2-0254 security review:

* **L1, nested in a query.** ``redact_url_credentials`` read a query value
  only for its NAME, so ``?next=https://hooks.slack.com/services/...`` kept
  the Slack secret in the persistent log, log diagnostics, ``obfuscate_text``
  and the MCP log. A query value (or fragment) holding a URL is now scanned
  with the same rules, raw or percent-encoded, to
  :data:`obfuscate._NESTED_URL_MAX_DEPTH` levels; a URL nested deeper loses
  the whole value.
* **L2, encoded, through ``obfuscate_text`` alone.** ``routers/client_errors``
  and ``media_connection_errors`` call ``obfuscate_text`` directly, which did
  not decode a percent-encoded or JSON-escaped (``\\/``) URL the persistent
  log path already decoded.
* **L3, scheme-less.** ``hooks.slack.com/services/...`` with no scheme, and
  the same with ``%2F`` path separators.

A URL split across a newline, and Mattermost and Rocket.Chat tokens shorter
than 16 characters or holding ``-``/``_``, are covered by
test_poaft_wrapped_urls_and_short_hook_tokens.py.

Every secret here is unregistered. Budgets are thread CPU seconds, as in
tests/security/test_upstream_scrub_timing.py. The secrets are built from
patterned parts (docs/pytest_conventions.md).
"""
import json
from urllib.parse import quote

import pytest

import log_utils
import obfuscate
from log_utils import redact_log_diagnostic, redact_stored_credentials
from obfuscate import (
    REDACTED,
    obfuscate_text,
    obfuscate_url,
    redact_text_url_credentials,
    redact_url_credentials,
)
from tests._cpu_cost import assert_linear_growth

TEAM_ID = "T0" + "NEST" + "7EAM"
BOT_ID = "B0" + "NEST" + "8OOK"
SLACK_SECRET = "Ns" * 6 + "Fake" * 3
DISCORD_ID = "1" * 18
DISCORD_TOKEN = "Dt" * 20 + "F4ke_-x"
TG_SECRET = "AAH" + "tg" * 15

SLACK = "https://hooks.slack.com/services/" + TEAM_ID + "/" + BOT_ID + "/" + SLACK_SECRET
DISCORD = "https://discord.com/api/webhooks/" + DISCORD_ID + "/" + DISCORD_TOKEN
TELEGRAM = "https://api.telegram.org/bot123456:" + TG_SECRET + "/sendMessage"

NESTED = {
    "slack raw in query": ("https://proxy.example.com/go?next=" + SLACK, [SLACK_SECRET]),
    "discord raw in query": ("https://proxy.example.com/go?a=1&url=" + DISCORD + "&b=2", [DISCORD_TOKEN]),
    "slack encoded in query": (
        "https://proxy.example.com/go?next=" + quote(SLACK, safe=""), [SLACK_SECRET],
    ),
    "telegram encoded in query": (
        "https://proxy.example.com/go?next=" + quote(TELEGRAM, safe=""), [TG_SECRET],
    ),
    "slack in fragment": ("https://app.example.com/page#" + SLACK, [SLACK_SECRET]),
    "two levels deep": (
        "https://a.example.com/?u=" + quote("https://b.example.com/?v=" + SLACK, safe=""),
        [SLACK_SECRET],
    ),
}

ENCODED = {
    "slack percent-encoded": (quote(SLACK, safe=""), [SLACK_SECRET]),
    "slack percent-encoded keeping slashes": (quote(SLACK, safe="/"), [SLACK_SECRET]),
    # ``json.dumps`` leaves ``/`` alone; PHP's json_encode writes ``\\/``.
    "discord json-escaped": (DISCORD.replace("/", "\\/"), [DISCORD_TOKEN]),
    "slack json-escaped body": (
        json.dumps({"webhook": SLACK}).replace("/", "\\/"), [SLACK_SECRET],
    ),
    "telegram percent-encoded": (quote(TELEGRAM, safe=""), [TG_SECRET]),
}

SCHEMELESS = {
    "slack scheme-less": (SLACK.split("://", 1)[1], [SLACK_SECRET]),
    "discord scheme-less": (DISCORD.split("://", 1)[1], [DISCORD_TOKEN]),
    "slack scheme-less with %2F": (
        SLACK.split("://", 1)[1].replace("/", "%2F"), [SLACK_SECRET],
    ),
}

ALL = {**NESTED, **ENCODED, **SCHEMELESS}

REDACTORS = {
    "persistent log": log_utils._redact_persistent_string,
    "log diagnostic": redact_log_diagnostic,
    "stored text": redact_stored_credentials,
    "obfuscate_text": obfuscate_text,
}


@pytest.mark.parametrize("redactor", sorted(REDACTORS))
@pytest.mark.parametrize("shape", sorted(ALL))
def test_secret_is_masked(shape, redactor):
    text, secrets = ALL[shape]
    out = REDACTORS[redactor]("client error at " + text + " (502)")
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(NESTED))
def test_url_rules_mask_a_nested_url(shape):
    url, secrets = NESTED[shape]
    for out in (redact_url_credentials(url), redact_text_url_credentials(url), obfuscate_url(url)):
        assert [s for s in secrets if s in out] == [], out


def test_the_outer_url_and_the_nested_route_are_kept():
    out = redact_url_credentials("https://proxy.example.com/go?next=" + SLACK)
    assert out.startswith("https://proxy.example.com/go?next=")
    assert REDACTED in out
    assert TEAM_ID in out and BOT_ID in out


def test_a_clean_nested_url_leaves_the_query_byte_identical():
    url = "https://proxy.example.com/go?next=https%3A%2F%2Fexample.com%2Fdocs&x=1"
    assert redact_url_credentials(url) == url


def test_nesting_past_the_depth_bound_loses_the_whole_value():
    inner = "https://deep.example.com/x"
    for level in range(obfuscate._NESTED_URL_MAX_DEPTH + 1):
        inner = "https://l%d.example.com/?n=%s" % (level, quote(inner, safe=""))
    out = redact_url_credentials(inner)
    assert "deep.example.com" not in out, out
    assert REDACTED in out


@pytest.mark.parametrize("shape", sorted(ALL))
def test_masking_is_idempotent(shape):
    once = log_utils._redact_persistent_string(ALL[shape][0])
    assert log_utils._redact_persistent_string(once) == once


@pytest.mark.parametrize(
    "text",
    [
        "see docs/hooks/getting-started for setup",
        "path a/b/c and services/api/v1/status",
        "100%2F200 complete",
        "GET /api/channels/12 ok",
    ],
)
def test_ordinary_text_is_kept(text):
    assert log_utils._redact_persistent_string(text) == text


# (build, repeats): each input is built from a repeat count, so the same shape
# is measured at two sizes; the count given is the one this guard always used.
_PATHOLOGICAL = [
    # Nesting far past the bound, raw and encoded.
    (lambda r: "https://h/?n=" * r, 20_000),
    (lambda r: "https://h/?n=" + "https%3A%2F%2Fh%2F%3Fn%3D" * r, 20_000),
    (lambda r: "https%3A%2F%2F" * r, 50_000),
    (lambda r: "https:\\/\\/" * r, 50_000),
    # Scheme-less candidates with no secret.
    (lambda r: "a.b/" * r, 100_000),
    (lambda r: "hooks.slack.com%2F" * r, 50_000),
    (lambda r: "x/services/" * r, 50_000),
]


@pytest.mark.parametrize("build, repeats", _PATHOLOGICAL, ids=range(len(_PATHOLOGICAL)))
def test_pathological_input_cost_grows_linearly(build, repeats):
    """Bead joe9v: CPU-time growth from an eighth of the input to all of it,
    not a single 3 CPU s budget (0.9 CPU s was measured on a loaded host, a
    three-fold margin a busier runner can cross)."""
    def call(r):
        text = build(r)
        return lambda: (
            log_utils._redact_persistent_string(text),
            obfuscate_text(text),
            redact_text_url_credentials(text),
        )

    assert_linear_growth(call, repeats, label=build(1)[:40])
