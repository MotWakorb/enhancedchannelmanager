"""The MCP log scrubber covers the backend's full log-scrub rule set.

Beads enhancedchannelmanager-f88y3.34 (incoming-webhook path secrets),
f88y3.35 (unusual Xtream Codes URL forms and scheme-less ``user:pass@host``)
and f88y3.37 (registered values in encoded spellings). The MCP copy used to
carry only a subset of the backend rules, so each shape below reached the MCP
container log in full. Rule-for-rule parity with the backend is pinned in
``backend/tests/unit/test_f88y3_32_mcp_log_redaction_parity.py``.

The secrets are built from patterned parts (the repo pytest conventions).
"""
import io
import json
import logging
import time
from urllib.parse import quote, quote_plus

import pytest

import log_redaction

SLACK_SECRET = "Ms" * 6 + "Fake" * 3
TEAMS_SECRET = "cd34" * 8
MATTERMOST_ID = "mt" * 9 + "f4ke" * 2
XC_USER = "op" + "Q7k" * 2
XC_PASS = "Mx" * 5 + "32"
USERINFO_PASS = "Mu" * 5 + "32"
API_KEY = "Mk" * 8 + "/+ &" + "Zz" * 4

SHAPES = {
    "slack incoming webhook": (
        "https://hooks.slack.com/services/" + "T0FAKE7EAM" + "/" + "B0FAKE8OOK" + "/" + SLACK_SECRET,
        [SLACK_SECRET],
    ),
    "teams incoming webhook": (
        "https://contoso.webhook.office.com/webhookb2/" + "a1" * 4 + "@" + "b2" * 4
        + "/IncomingWebhook/" + TEAMS_SECRET + "/" + "c3" * 4,
        [TEAMS_SECRET],
    ),
    "mattermost": ("https://chat.example.com/hooks/" + MATTERMOST_ID, [MATTERMOST_ID]),
    "power automate sig": (
        "https://prod-1.westus.logic.azure.com:443/workflows/" + "e5" * 8
        + "/triggers/manual/paths/invoke?api-version=1&sv=1.0&sig=" + SLACK_SECRET,
        [SLACK_SECRET],
    ),
    "xtream scheme-less": (
        "provider.example:8080/live/" + XC_USER + "/" + XC_PASS + "/1001.ts",
        [XC_USER, XC_PASS],
    ),
    "xtream relative redirect": (
        "Location: /movie/" + XC_USER + "/" + XC_PASS + "/77.mkv",
        [XC_USER, XC_PASS],
    ),
    "xtream deep prefix": (
        "http://provider.example/server1/live/" + XC_USER + "/" + XC_PASS + "/1001.ts",
        [XC_USER, XC_PASS],
    ),
    "xtream timeshift": (
        "http://provider.example/timeshift/" + XC_USER + "/" + XC_PASS + "/60/2026-01-01:10-00/5.ts",
        [XC_USER, XC_PASS],
    ),
    "xtream playlist": (
        "http://provider.example/playlist/" + XC_USER + "/" + XC_PASS + "/m3u_plus",
        [XC_USER, XC_PASS],
    ),
    "xtream inside an encoded url": (
        "http://ecm/api/proxy?u=" + quote("http://provider.example/live/" + XC_USER + "/" + XC_PASS + "/1.ts", safe=""),
        [XC_USER, XC_PASS],
    ),
    "scheme-less userinfo": (
        "connect " + XC_USER + ":" + USERINFO_PASS + "@provider.example:8080 refused",
        [USERINFO_PASS],
    ),
    "scheme-less userinfo, encoded": (
        "src=" + XC_USER + "%3A" + USERINFO_PASS + "%40provider.example",
        [USERINFO_PASS],
    ),
    "encoded url userinfo": (
        "next=" + quote("http://" + XC_USER + ":" + USERINFO_PASS + "@provider.example/x", safe=""),
        [USERINFO_PASS],
    ),
    "aws signed url": (
        "PUT https://bucket.s3.example.com/k?X-Amz-Signature=" + "ab" * 16,
        ["ab" * 16],
    ),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_shape_is_scrubbed(shape):
    text, secrets = SHAPES[shape]
    out = log_redaction.redact_text(text)
    assert [s for s in secrets if s in out] == [], out
    assert out != log_redaction.REDACTED


def test_hosts_and_ids_are_kept():
    out = log_redaction.redact_text(SHAPES["slack incoming webhook"][0])
    assert out == "https://hooks.slack.com/services/T0FAKE7EAM/B0FAKE8OOK/" + log_redaction.REDACTED
    out = log_redaction.redact_text(SHAPES["xtream scheme-less"][0])
    assert out.startswith("provider.example:8080/live/") and out.endswith("/1001.ts")


@pytest.fixture
def registry():
    with log_redaction._registered_lock:
        saved = list(log_redaction._registered)
        log_redaction._registered.clear()
    try:
        yield log_redaction
    finally:
        with log_redaction._registered_lock:
            log_redaction._registered[:] = saved


@pytest.mark.parametrize(
    "spelling",
    [
        lambda v: v,
        lambda v: quote(v, safe=""),
        lambda v: quote_plus(v),
        lambda v: json.dumps(v)[1:-1],
    ],
    ids=["raw", "percent", "plus", "json"],
)
def test_registered_key_is_scrubbed_in_every_spelling(registry, spelling):
    registry.register_sensitive_values(API_KEY)
    form = spelling(API_KEY)
    out = registry.redact_text("ECM rejected key [" + form + "]")
    assert form not in out
    assert out == "ECM rejected key [" + registry.REDACTED + "]"


def test_encoded_registered_key_is_scrubbed_through_the_handler(registry):
    registry.register_sensitive_values(API_KEY)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    registry.redact_handler_output(handler)
    logger = logging.getLogger("tools.f88y3_37")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.error("[F88Y3-37] GET /api?k=%s failed", quote(API_KEY, safe=""))
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    assert quote(API_KEY, safe="") not in stream.getvalue()
    assert "[F88Y3-37] GET /api?k=" in stream.getvalue()


_ADVERSARIAL = [
    "https://h/hooks/" + "a" * 200_000,
    "https://h/services/" + ("T" + "A" * 9 + "/") * 20_000,
    "https://h/" + "IncomingWebhook/" * 12_000,
    "x" * 100_000 + ":" + "y" * 100_000 + "@",
    "%3A" * 60_000,
    "/live/" * 30_000,
    "http%3A%2F%2F" * 15_000,
]


@pytest.mark.parametrize("text", _ADVERSARIAL, ids=range(len(_ADVERSARIAL)))
def test_scrub_is_linear_on_adversarial_input(text):
    start = time.perf_counter()
    log_redaction.redact_text(text)
    assert time.perf_counter() - start < 2.0
