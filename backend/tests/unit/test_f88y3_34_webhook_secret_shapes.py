"""Incoming-webhook secrets in a URL path are masked by every redactor
(enhancedchannelmanager-f88y3.34).

The generic webhook alert method posts to any URL, so a Slack, Microsoft
Teams, Mattermost, Rocket.Chat, Zapier, Home Assistant or IFTTT webhook can
be pasted into the Alert Methods dialog. Each carries its secret in the URL
PATH, where no query-name rule sees it. A URL typed into the dialog and
tested before it is saved is never registered with the literal sweep, so an
exception quoting it was logged in full. Every secret here is unregistered,
so a pass proves the structural path rule caught it.

Shapes whose secret travels in the QUERY (Teams and Power Automate workflow
``sig=``, Google Chat ``key=``/``token=``, Gotify and Pushover ``token=``,
ntfy ``auth=``) were already covered by the credential-named query keys;
they are pinned here too so a vocabulary change cannot drop them.

The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import pytest

import log_utils
from log_utils import redact_log_diagnostic, redact_stored_credentials
from obfuscate import (
    REDACTED,
    obfuscate_url,
    redact_text_url_credentials,
    redact_url_credentials,
)
from tests._cpu_cost import assert_linear_growth

TEAM_ID = "T0" + "FAKE" + "7EAM"
BOT_ID = "B0" + "FAKE" + "8OOK"
APP_ID = "A0" + "FAKE" + "9APP"
SLACK_SECRET = "Sk" * 6 + "Fake" * 3
SLACK_TRIGGER_SECRET = "a1b2" * 8
GUID = "0f0f0f0f-" + "1e1e-" + "2d2d-" + "3c3c-" + "4b4b4b4b4b4b"
TEAMS_HEX = "ab12" * 8
TEAMS_V2 = "Tm" * 20 + "Fk"
MATTERMOST_ID = "mm" * 9 + "f4ke" * 2
ROCKET_ID = "Rc" * 8 + "x"
ROCKET_TOKEN = "Rt" * 20 + "F4ke" * 2
ZAPIER_SECRET = "zq" + "7f4k3"
HA_WEBHOOK_ID = "-Ha" + "Hw" * 20
IFTTT_KEY = "If" * 10 + "Fk"
SIG = "Sg" * 20 + "F4k"
GC_KEY = "AIza" + "Gc" * 17 + "F4"
GC_TOKEN = "Gt" * 20 + "%3D"
GOTIFY_TOKEN = "Gy" * 7 + "A"
PUSHOVER_TOKEN = "Po" * 15
PUSHOVER_USER = "Pu" * 15
NTFY_AUTH = "Bt" * 18 + "Zg"

PATH_SHAPES = {
    "slack incoming webhook": (
        "https://hooks.slack.com/services/" + TEAM_ID + "/" + BOT_ID + "/" + SLACK_SECRET,
        [SLACK_SECRET],
        ["hooks.slack.com/services/" + TEAM_ID + "/" + BOT_ID + "/"],
    ),
    "slack workflow trigger": (
        "https://hooks.slack.com/triggers/" + TEAM_ID + "/" + "7" * 13 + "/" + SLACK_TRIGGER_SECRET,
        [SLACK_TRIGGER_SECRET],
        ["hooks.slack.com/triggers/" + TEAM_ID + "/" + "7" * 13 + "/"],
    ),
    "slack legacy workflow": (
        "https://hooks.slack.com/workflows/" + TEAM_ID + "/" + APP_ID + "/" + "8" * 18 + "/" + SLACK_SECRET,
        [SLACK_SECRET],
        ["hooks.slack.com/workflows/" + TEAM_ID + "/" + APP_ID + "/" + "8" * 18 + "/"],
    ),
    "teams incoming webhook": (
        "https://contoso.webhook.office.com/webhookb2/" + GUID + "@" + GUID
        + "/IncomingWebhook/" + TEAMS_HEX + "/" + GUID + "/V2" + TEAMS_V2,
        [TEAMS_HEX, TEAMS_V2],
        ["contoso.webhook.office.com/webhookb2/", "/IncomingWebhook/"],
    ),
    "mattermost": (
        "https://chat.example.com/hooks/" + MATTERMOST_ID,
        [MATTERMOST_ID],
        ["chat.example.com/hooks/"],
    ),
    "rocket.chat": (
        "https://rocket.example.com/hooks/" + ROCKET_ID + "/" + ROCKET_TOKEN,
        [ROCKET_TOKEN],
        ["rocket.example.com/hooks/"],
    ),
    "zapier catch hook": (
        "https://hooks.zapier.com/hooks/catch/" + "1234567" + "/" + ZAPIER_SECRET + "/",
        [ZAPIER_SECRET],
        ["hooks.zapier.com/hooks/catch/1234567/"],
    ),
    "home assistant": (
        "http://homeassistant.local:8123/api/webhook/" + HA_WEBHOOK_ID,
        [HA_WEBHOOK_ID],
        ["homeassistant.local:8123/api/webhook/"],
    ),
    "ifttt maker": (
        "https://maker.ifttt.com/trigger/ecm_alert/json/with/key/" + IFTTT_KEY,
        [IFTTT_KEY],
        ["maker.ifttt.com/trigger/ecm_alert/json/with/key/"],
    ),
}

QUERY_SHAPES = {
    "power automate workflow": (
        "https://prod-12.westus.logic.azure.com:443/workflows/" + TEAMS_HEX
        + "/triggers/manual/paths/invoke?api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun"
        "&sv=1.0&sig=" + SIG,
        [SIG],
        ["logic.azure.com:443/workflows/" + TEAMS_HEX + "/triggers/manual/paths/invoke"],
    ),
    "teams workflow (power platform)": (
        "https://default" + TEAMS_HEX + ".0a.environment.api.powerplatform.com:443"
        "/powerautomate/automations/direct/workflows/" + TEAMS_HEX
        + "/triggers/manual/paths/invoke?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=" + SIG,
        [SIG],
        ["/powerautomate/automations/direct/workflows/"],
    ),
    "google chat": (
        "https://chat.googleapis.com/v1/spaces/AAAA" + "Qx" * 4 + "/messages?key=" + GC_KEY + "&token=" + GC_TOKEN,
        [GC_KEY, GC_TOKEN[:-3]],
        ["chat.googleapis.com/v1/spaces/"],
    ),
    "gotify": (
        "https://gotify.example.com/message?token=" + GOTIFY_TOKEN,
        [GOTIFY_TOKEN],
        ["gotify.example.com/message"],
    ),
    "pushover": (
        "https://api.pushover.net/1/messages.json?token=" + PUSHOVER_TOKEN + "&user=" + PUSHOVER_USER,
        [PUSHOVER_TOKEN, PUSHOVER_USER],
        ["api.pushover.net/1/messages.json"],
    ),
    "ntfy auth query": (
        "https://ntfy.example.com/alerts?auth=" + NTFY_AUTH,
        [NTFY_AUTH],
        # The topic (``alerts``) is masked too since f88y3.38.
        ["ntfy.example.com/"],
    ),
}

ALL_SHAPES = {**PATH_SHAPES, **QUERY_SHAPES}

REDACTORS = {
    "persistent log": log_utils._redact_persistent_string,
    "log diagnostic": redact_log_diagnostic,
    "stored text": redact_stored_credentials,
    "url text rule": redact_text_url_credentials,
}


@pytest.mark.parametrize("redactor", sorted(REDACTORS))
@pytest.mark.parametrize("shape", sorted(ALL_SHAPES))
def test_webhook_secret_is_masked(shape, redactor):
    url, secrets, _kept = ALL_SHAPES[shape]
    out = REDACTORS[redactor]("POST " + url + " failed: 502")
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(PATH_SHAPES))
def test_obfuscate_url_masks_the_path_secret(shape):
    url, secrets, _kept = PATH_SHAPES[shape]
    out = obfuscate_url(url)
    assert [s for s in secrets if s in out] == [], out


@pytest.mark.parametrize("shape", sorted(ALL_SHAPES))
def test_host_and_route_are_kept(shape):
    url, _secrets, kept = ALL_SHAPES[shape]
    out = redact_url_credentials(url)
    assert REDACTED in out
    for part in kept:
        assert part in out, out


@pytest.mark.parametrize("shape", sorted(ALL_SHAPES))
def test_masking_is_idempotent(shape):
    url = ALL_SHAPES[shape][0]
    once = log_utils._redact_persistent_string(url)
    assert log_utils._redact_persistent_string(once) == once


def test_slack_mask_is_exactly_the_secret_segment():
    url = PATH_SHAPES["slack incoming webhook"][0]
    assert redact_url_credentials(url) == (
        "https://hooks.slack.com/services/" + TEAM_ID + "/" + BOT_ID + "/" + REDACTED
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/services/api/v1/status",
        "https://example.com/services/" + TEAM_ID + "/overview",
        "https://example.com/services/team/bot/page",
        "https://example.com/workflows/" + TEAMS_HEX + "/triggers/manual/paths/invoke?api-version=1",
        "https://example.com/triggers/manual/run",
        "https://api.github.com/repos/org/repo/hooks/123456/deliveries",
        "https://github.com/org/repo/settings/hooks/123456",
        "https://docs.example.com/hooks/getting-started",
        "https://docs.example.com/hooks/catch",
        "https://example.com/api/webhook",
        "https://example.com/api/webhook/",
        "https://example.com/webhook/status",
        "https://example.com/with/keyboard/layout",
        "https://example.com/docs/IncomingWebhook",
    ],
)
def test_ordinary_urls_keep_their_path(url):
    assert redact_url_credentials(url) == url
    assert redact_text_url_credentials("GET " + url + " ok") == "GET " + url + " ok"


# (build, repeats): each input is built from a repeat count, so the same shape
# is measured at two sizes; the count given is the one this guard always used.
_ADVERSARIAL = [
    (lambda r: "https://h/services/" + ("T" + "A" * 9 + "/") * r, 20_000),
    (lambda r: "https://h/" + "hooks/" * r + "a" * 20, 30_000),
    (lambda r: "https://h/hooks/" + "a" * r, 200_000),
    (lambda r: "https://h/" + "IncomingWebhook/" * r, 12_000),
    (lambda r: "https://h/workflows/" + (TEAM_ID + "/" + APP_ID + "/") * r, 8_000),
    (lambda r: "https://h/" + "with/key/" * r, 20_000),
    (lambda r: "https://h/" + "api/webhook/" * r, 15_000),
    (lambda r: "https://h/hooks/catch/" * r, 9_000),
]


@pytest.mark.parametrize("build, repeats", _ADVERSARIAL, ids=range(len(_ADVERSARIAL)))
def test_path_rule_is_linear_on_adversarial_input(build, repeats):
    # Bead eskiw: CPU-time growth from a quarter of the input to all of it,
    # not a 2 s wall-clock bound that a loaded runner can cross.
    def call(r):
        text = build(r)
        return lambda: (
            redact_url_credentials(text),
            obfuscate_url(text),
            log_utils._redact_persistent_string(text),
        )

    assert_linear_growth(call, repeats, label=build(2))
