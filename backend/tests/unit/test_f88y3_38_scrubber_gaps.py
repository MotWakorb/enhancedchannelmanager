"""Four secret shapes the log scrubber used to miss (enhancedchannelmanager-f88y3.38).

From the f88y3.34 provider survey:

* an ntfy topic in the URL PATH (``https://ntfy.sh/<topic>``). The topic is
  the whole credential of a public ntfy topic, and backups and the UI treat
  it as a secret. The rule is tied to the ntfy host (``ntfy.sh``, or a host
  whose first label is ``ntfy``) because a first path segment is not a
  secret anywhere else;
* a header-form secret (``X-Gotify-Key: <token>``, ``x-functions-key``): any
  ``X-...-Key`` header name;
* an Azure Functions key in the query (``?code=``), on an
  ``*.azurewebsites.net`` host or under an ``/api/`` path;
* an n8n webhook id in the path (``/webhook/<uuid>``,
  ``/webhook-test/<uuid>``).

Every secret here is unregistered, so a pass proves the structural rule
caught it. The secrets are built from patterned parts
(docs/pytest_conventions.md).
"""
import pytest

import log_utils
from cloud_storage.upload_security import redact_secrets
from log_utils import redact_log_diagnostic, redact_stored_credentials
from obfuscate import (
    REDACTED,
    obfuscate_text,
    obfuscate_url,
    redact_text_url_credentials,
    redact_url_credentials,
)
from tests._cpu_cost import assert_linear_growth

NTFY_TOPIC = "alerts" + "Fk7" * 4
GOTIFY_KEY = "Gk" * 7 + "Q"
FUNCTIONS_KEY = "Az" * 20 + "F4ke%3D%3D"
N8N_ID = "5e5e5e5e-" + "6f6f-" + "7a7a-" + "8b8b-" + "9c9c9c9c9c9c"

URL_SHAPES = {
    "ntfy.sh topic": (
        "https://ntfy.sh/" + NTFY_TOPIC,
        [NTFY_TOPIC],
        ["https://ntfy.sh/"],
    ),
    "ntfy.sh topic with a suffix": (
        "https://ntfy.sh/" + NTFY_TOPIC + "/json?poll=1",
        [NTFY_TOPIC],
        ["https://ntfy.sh/", "/json?poll=1"],
    ),
    "self-hosted ntfy topic": (
        "https://ntfy.example.com:8443/" + NTFY_TOPIC,
        [NTFY_TOPIC],
        ["https://ntfy.example.com:8443/"],
    ),
    "azure functions code": (
        "https://contoso-fn.azurewebsites.net/api/Notify?code=" + FUNCTIONS_KEY,
        [FUNCTIONS_KEY, FUNCTIONS_KEY[:-6]],
        ["contoso-fn.azurewebsites.net/api/Notify"],
    ),
    "azure functions code on a custom domain": (
        "https://hooks.example.com/api/Notify?clientId=ecm&code=" + FUNCTIONS_KEY,
        [FUNCTIONS_KEY, FUNCTIONS_KEY[:-6]],
        ["hooks.example.com/api/Notify", "clientId=ecm"],
    ),
    "n8n production webhook": (
        "https://n8n.example.com/webhook/" + N8N_ID,
        [N8N_ID],
        ["n8n.example.com/webhook/"],
    ),
    "n8n test webhook": (
        "https://n8n.example.com/webhook-test/" + N8N_ID + "/run",
        [N8N_ID],
        ["n8n.example.com/webhook-test/", "/run"],
    ),
}

HEADER_SHAPES = {
    "gotify header line": ("X-Gotify-Key: " + GOTIFY_KEY, [GOTIFY_KEY]),
    "gotify header dict": ("headers={'X-Gotify-Key': '" + GOTIFY_KEY + "'}", [GOTIFY_KEY]),
    "gotify header json": ('{"x-gotify-key": "' + GOTIFY_KEY + '"}', [GOTIFY_KEY]),
    "azure functions header": ("x-functions-key=" + GOTIFY_KEY, [GOTIFY_KEY]),
}

REDACTORS = {
    "persistent log": log_utils._redact_persistent_string,
    "log diagnostic": redact_log_diagnostic,
    "stored text": redact_stored_credentials,
}
URL_REDACTORS = {**REDACTORS, "url text rule": redact_text_url_credentials, "obfuscate_text": obfuscate_text}


@pytest.mark.parametrize("redactor", sorted(URL_REDACTORS))
@pytest.mark.parametrize("shape", sorted(URL_SHAPES))
def test_url_secret_is_masked(shape, redactor):
    url, secrets, _kept = URL_SHAPES[shape]
    out = URL_REDACTORS[redactor]("POST " + url + " failed: 502")
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(URL_SHAPES))
def test_obfuscate_url_masks_the_secret(shape):
    url, secrets, _kept = URL_SHAPES[shape]
    out = obfuscate_url(url)
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(URL_SHAPES))
def test_host_and_route_are_kept(shape):
    url, _secrets, kept = URL_SHAPES[shape]
    out = redact_url_credentials(url)
    assert REDACTED in out
    for part in kept:
        assert part in out, out


@pytest.mark.parametrize("shape", sorted(URL_SHAPES))
def test_masking_is_idempotent(shape):
    once = log_utils._redact_persistent_string(URL_SHAPES[shape][0])
    assert log_utils._redact_persistent_string(once) == once


def test_ntfy_mask_is_exactly_the_topic():
    assert redact_url_credentials("https://ntfy.sh/" + NTFY_TOPIC + "/json") == (
        "https://ntfy.sh/" + REDACTED + "/json"
    )


@pytest.mark.parametrize("redactor", sorted(REDACTORS))
@pytest.mark.parametrize("shape", sorted(HEADER_SHAPES))
def test_header_secret_is_masked(shape, redactor):
    text, secrets = HEADER_SHAPES[shape]
    out = REDACTORS[redactor]("webhook send failed; request " + text)
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(HEADER_SHAPES))
def test_header_name_is_kept(shape):
    text, _secrets = HEADER_SHAPES[shape]
    out = redact_secrets(text)
    assert REDACTED in out
    assert "-key" in out.lower(), out


@pytest.mark.parametrize(
    "url",
    [
        # The first path segment is not a secret on any other host.
        "https://example.com/" + NTFY_TOPIC,
        "https://notify.example.com/" + NTFY_TOPIC,
        "https://docs.ntfy.sh/config",
        "https://ntfy.sh/",
        "https://ntfy.sh/v1/health",
        "https://ntfy.sh/docs/publish",
        "https://ntfy.sh/static/css/app.css",
        # ``code`` is only a key on a Functions host or an ``/api/`` path.
        "https://example.com/search?code=US",
        "https://example.com/apidocs?code=200",
        # ``/webhook/`` followed by a word is a page, not an id.
        "https://example.com/webhook/status",
        "https://n8n.example.com/webhook-test/help",
    ],
)
def test_ordinary_urls_keep_their_path(url):
    assert redact_url_credentials(url) == url
    assert redact_text_url_credentials("GET " + url + " ok") == "GET " + url + " ok"


@pytest.mark.parametrize(
    "text",
    [
        "X-Request-Id: 1234",
        "x-forwarded-for: 10.0.0.1",
        "sort key: name",
        "X-Key-Count: 4",
    ],
)
def test_ordinary_headers_are_kept(text):
    assert redact_secrets(text) == text


# (build, repeats): each input is built from a repeat count, so the same shape
# is measured at two sizes; the count given is the one this guard always used.
_ADVERSARIAL = [
    (lambda r: "https://ntfy.sh/" + "a/" * r, 100_000),
    (lambda r: "https://ntfy." + "a." * r + "sh/topic", 50_000),
    (lambda r: "https://h/" + "webhook/" * r, 30_000),
    (lambda r: "https://h/" + "webhook-test/" * r + N8N_ID, 20_000),
    (lambda r: "https://h/api/x?" + "code=1&" * r, 30_000),
    (lambda r: "X" + "-a" * r + "-key: v", 60_000),
    (lambda r: ("x" + "-abc" * 5) * r + "-key", 20_000),
]


@pytest.mark.parametrize("build, repeats", _ADVERSARIAL, ids=range(len(_ADVERSARIAL)))
def test_rules_are_linear_on_adversarial_input(build, repeats):
    """Bead joe9v: CPU-time growth from an eighth of the input to all of it,
    not a single 2 CPU s budget, which a loaded runner can cross and a fast
    host can keep a quadratic rule under."""
    def call(r):
        text = build(r)
        return lambda: (
            redact_url_credentials(text),
            obfuscate_url(text),
            redact_secrets(text),
            log_utils._redact_persistent_string(text),
        )

    assert_linear_growth(call, repeats, label=build(2))
