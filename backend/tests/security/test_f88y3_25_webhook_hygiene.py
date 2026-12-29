"""Generic webhook hygiene: the Low/Info review findings of 8hatb Part 2 and
its confirmation reviews (bead enhancedchannelmanager-f88y3.25).

Each test names its finding number from the bead. Findings fixed elsewhere
before this bead are pinned here too, so they cannot come back silently:
(1) ``AlertMessage`` scrubs title, message, source and metadata when it is
built, so the webhook document and the Discord embed carry scrubbed text;
(3) ``100.100.100.200`` is an always-on SSRF denial (bead v4ed6); and (8) a
refused destination's 400 names no host or address (bead 54kos).

Credential fixtures are angle-bracket placeholders or synthetic values
(docs/pytest_conventions.md); none is a real credential.
"""
from __future__ import annotations

import json

import httpx
import pytest

import alert_methods
import alert_methods_webhook
from alert_methods import AlertMessage
from alert_methods_discord import DiscordWebhookMethod
from alert_methods_webhook import (
    MAX_DIGEST_EVENTS,
    MAX_RESPONSE_BYTES,
    MAX_TEXT_LENGTH,
    WebhookMethod,
    build_payload,
    derive_subject,
)
from credential_sentinel import REDACTION_SENTINEL, webhook_header_value_is_secret
from models import AlertMethod
from routers import backup as backup_mod
from security import ssrf
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from tests.conftest import patch_ssrf_dns
from tests.dbas.test_8hatb_webhook_backup_restore import _journal, _journal_configs

PASSWORD = "Qv7Lm2Xr" + "Tz4pWk"
CREDENTIAL_URL = f"http://ops:{PASSWORD}@provider-hyg.invalid/get.php?password={PASSWORD}"
URL = "https://hooks.example.com/api/webhook/<synthetic-hook-id>"
MASK = "********"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _webhook_registered(monkeypatch):
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)


def _message(**overrides) -> AlertMessage:
    values = dict(
        title=f"Refresh failed for {CREDENTIAL_URL}",
        message=f"Could not fetch {CREDENTIAL_URL} now\nretrying later",
        notification_type="error",
        alert_category="m3u_refresh",
    )
    values.update(overrides)
    return AlertMessage(**values)


def _assert_no_password(text: str) -> None:
    assert PASSWORD not in text
    # No 4-character piece of it either (a cut credential).
    assert not any(PASSWORD[i:i + 4] in text for i in range(len(PASSWORD) - 3)), text


# ---------------------------------------------------------------------------
# (1) title and message are scrubbed like metadata, here and in Discord
# ---------------------------------------------------------------------------
def test_webhook_title_and_message_are_scrubbed():
    payload = build_payload(_message(), version="x")
    _assert_no_password(json.dumps(payload))
    assert payload["message"].endswith("retrying later")


async def test_webhook_digest_events_scrub_title_message_and_nested_metadata(monkeypatch):
    """(1), and L-1: a nested digest event's metadata loses a password key
    and URL userinfo."""
    method = WebhookMethod(1, "hook", {"webhook_url": URL})
    sent = []

    async def capture(payload):
        sent.append(payload)
        return True

    monkeypatch.setattr(method, "_post", capture)
    nested = {"password": PASSWORD, "playlist": CREDENTIAL_URL, "account_id": 3}
    assert await method.send_digest([_message(metadata=nested), _message(metadata=nested)])
    body = json.dumps(sent[0])
    _assert_no_password(body)
    event = sent[0]["metadata"]["events"][0]
    assert event["metadata"]["password"] == REDACTION_SENTINEL
    assert event["metadata"]["account_id"] == 3


def test_discord_embed_scrubs_title_description_footer_and_fields():
    method = DiscordWebhookMethod(1, "discord", {"webhook_url": "https://discord.com/api/webhooks/1/x"})
    embed = method._build_embed(_message(source=CREDENTIAL_URL, metadata={"playlist": CREDENTIAL_URL}))
    _assert_no_password(json.dumps(embed))
    assert "retrying later" in embed["description"]


# ---------------------------------------------------------------------------
# (2) proxy-forwarding headers are refused
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", [
    "X-Forwarded-For", "x-forwarded-proto", "X-Forwarded-Host", "Forwarded", "X-Real-IP",
])
def test_forwarding_headers_are_refused(name):
    ok, error = WebhookMethod.check_shape({"webhook_url": URL, "headers": {name: "127.0.0.1"}})
    assert ok is False
    assert "cannot be set" in error


def test_an_ordinary_x_header_is_still_allowed():
    assert WebhookMethod.check_shape({"webhook_url": URL, "headers": {"X-Forward-To": "ops"}}) == (True, "")


# ---------------------------------------------------------------------------
# (3) the Alibaba metadata address, already an always-on denial (v4ed6)
# ---------------------------------------------------------------------------
def test_alibaba_metadata_address_is_refused_in_lan_mode():
    with patch_ssrf_dns("100.100.100.200"), pytest.raises(ssrf.SSRFError):
        ssrf.validate_outbound_url("https://metadata.example.com/x", SSRFMode.LAN_FRIENDLY)
    # The rest of 100.64/10 (Tailscale) stays a LAN address.
    with patch_ssrf_dns("100.101.1.2"):
        ssrf.validate_outbound_url("https://tailnet.example.com/x", SSRFMode.LAN_FRIENDLY)


# ---------------------------------------------------------------------------
# (5) one User-Agent, whatever case the operator's header uses
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["user-agent", "User-Agent", "USER-AGENT"])
def test_an_operator_user_agent_replaces_ecm_own(name):
    method = WebhookMethod(1, "hook", {"webhook_url": URL, "headers": {name: "Receiver/1"}})
    headers = method._headers()
    agents = [key for key in headers if key.lower() == "user-agent"]
    assert agents == [name]
    assert headers[name] == "Receiver/1"


def test_ecm_user_agent_when_the_operator_sets_none():
    headers = WebhookMethod(1, "hook", {"webhook_url": URL})._headers()
    assert headers["User-Agent"].startswith("EnhancedChannelManager/")


# ---------------------------------------------------------------------------
# (6) the response read stops at the cap
# ---------------------------------------------------------------------------
async def test_the_response_read_consumes_at_most_the_cap_plus_one_source_chunk(monkeypatch):
    pulled = []

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(10_000):  # a 1 MB body in 100-byte pieces
                pulled.append(100)
                yield b"x" * 100

    def handler(request):
        return httpx.Response(200, stream=_Body())

    monkeypatch.setattr(
        alert_methods_webhook, "_transport",
        lambda: SSRFPinnedTransport(inner=httpx.MockTransport(handler), mode=SSRFMode.LAN_FRIENDLY),
    )
    method = WebhookMethod(1, "hook", {"webhook_url": URL})
    with patch_ssrf_dns(PUBLIC_IP):
        sent = await method.send(_message(title="t", message="m"))
    assert sent is True
    assert MAX_RESPONSE_BYTES <= sum(pulled) < MAX_RESPONSE_BYTES + 100


# ---------------------------------------------------------------------------
# (7) a ZIP restore never hands a local webhook's URL to another type
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("archived_type", ["discord", None])
def test_zip_restore_gives_no_webhook_url_to_another_type(tmp_path, archived_type):
    live = _journal(tmp_path / "live.db", [(1, "webhook", {"webhook_url": URL})])
    prior = backup_mod._capture_existing_alert_method_configs(live)
    restored = _journal(tmp_path / "restored.db", [(1, archived_type, {"webhook_url": REDACTION_SENTINEL})])
    backup_mod._merge_alert_method_creds_after_restore(prior, restored)
    assert _journal_configs(restored)[1]["webhook_url"] == REDACTION_SENTINEL


def test_zip_restore_still_merges_the_same_type(tmp_path):
    discord_url = "https://discord.com/api/webhooks/1/<synthetic>"
    live = _journal(tmp_path / "live.db", [(1, "discord", {"webhook_url": discord_url})])
    prior = backup_mod._capture_existing_alert_method_configs(live)
    restored = _journal(tmp_path / "restored.db", [(1, "discord", {"webhook_url": REDACTION_SENTINEL})])
    backup_mod._merge_alert_method_creds_after_restore(prior, restored)
    assert _journal_configs(restored)[1]["webhook_url"] == discord_url


# ---------------------------------------------------------------------------
# (8) and (11): the update route
# ---------------------------------------------------------------------------
def _row(session, config):
    row = AlertMethod(
        name="Home Assistant", method_type="webhook", enabled=True,
        config=json.dumps(config), notify_info=False, notify_success=True,
        notify_warning=True, notify_error=True,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _forms() -> set:
    import log_utils

    return set(log_utils.get_registered_sensitive_value_forms())


async def test_a_masked_url_refusal_names_no_stored_host_or_address(async_client, test_session):
    host = "stored-host-f88y325.example.com"
    row = _row(test_session, {"webhook_url": f"https://{host}/in"})
    with patch_ssrf_dns("169.254.169.254"):
        response = await async_client.patch(
            f"/api/alert-methods/{row.id}", json={"config": {"webhook_url": MASK}},
        )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert host not in detail and "169.254" not in detail
    assert "outbound address policy" in detail


async def test_the_update_route_registers_a_header_only_after_a_valid_save(async_client, test_session):
    refused_bearer = "Bearer <synthetic-f88y325-refused>"
    saved_bearer = "Bearer <synthetic-f88y325-saved>"
    row = _row(test_session, {"webhook_url": URL})
    with patch_ssrf_dns("169.254.169.254"):
        response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
            "config": {"webhook_url": "https://refused.example.com/x",
                       "headers": {"Authorization": refused_bearer}},
        })
    assert response.status_code == 400
    assert refused_bearer not in _forms()
    with patch_ssrf_dns(PUBLIC_IP):
        response = await async_client.patch(f"/api/alert-methods/{row.id}", json={
            "config": {"webhook_url": URL, "headers": {"Authorization": saved_bearer}},
        })
    assert response.status_code == 200, response.text
    assert saved_bearer in _forms()


# ---------------------------------------------------------------------------
# (9) and (10): which header values the log scrubber registers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("name", "value", "registered"), [
    ("X-Monkey", "1", False),          # a name match alone, value too short
    ("X-Token-Type", "v2", False),
    ("Authorization", "abc", False),
    ("Authorization", "Bearer x", True),
    ("X-Pass", "hunter", True),         # new name parts
    ("X-Api", "abcd", True),
    ("X-Client-Id", "client-7", True),
    ("Priority", "4", False),
    ("Tags", "a" * 16, True),           # any name, 16 characters or more
])
def test_header_value_harvest(name, value, registered):
    assert webhook_header_value_is_secret(name, value) is registered


# ---------------------------------------------------------------------------
# L-2, L-3, I-1, I-2: subject and text bounds
# ---------------------------------------------------------------------------
def test_derive_subject_scrubs_a_string_id():
    source, entity_id = derive_subject("m3u_refresh", {"account_id": CREDENTIAL_URL})
    assert source is None
    _assert_no_password(entity_id)


async def test_the_digest_subject_counts_alerts_past_the_event_cap(monkeypatch):
    method = WebhookMethod(1, "hook", {"webhook_url": URL})
    sent = []

    async def capture(payload):
        sent.append(payload)
        return True

    monkeypatch.setattr(method, "_post", capture)
    same = {"account_id": 3, "account_name": "Provider"}
    messages = [_message(title="t", message="m", metadata=same) for _ in range(MAX_DIGEST_EVENTS)]
    assert await method.send_digest(messages)
    assert (sent[-1]["source"], sent[-1]["entity_id"]) == ("Provider", "3")

    other = _message(title="t", message="m", metadata={"account_id": 4, "account_name": "Other"})
    assert await method.send_digest(messages + [other])
    assert (sent[-1]["source"], sent[-1]["entity_id"]) == (None, None)
    assert len(sent[-1]["metadata"]["events"]) == MAX_DIGEST_EVENTS
    assert sent[-1]["metadata"]["events_omitted"] == 1


def test_an_integer_too_large_to_render_never_breaks_the_payload():
    huge = 10 ** 5000
    payload = build_payload(_message(title="t", message="m", metadata={"task_id": huge, "n": huge}),
                            category="task_results", version="x")
    assert payload["entity_id"] is None
    assert payload["metadata"]["n"] is None
    json.dumps(payload)


def test_long_text_is_cut_after_the_scrub():
    # The credential URL straddles the cut: a cut-first scrub would publish
    # part of the password.
    text = "x" * (MAX_TEXT_LENGTH - 30) + " " + CREDENTIAL_URL + " " + "y" * 200
    payload = build_payload(_message(title=text, message=text, metadata={"note": text}),
                            version="x")
    for value in (payload["title"], payload["message"], payload["metadata"]["note"]):
        assert len(value) <= MAX_TEXT_LENGTH
        _assert_no_password(value)
    assert payload["title"].endswith("…")


# ---------------------------------------------------------------------------
# L-4: the scrubber keeps the case of letters glued to a URL scheme
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("prefix", ["See", "X", "note*", "a" * 100])
def test_scrubbing_keeps_the_case_of_glued_text(prefix):
    import log_utils
    import obfuscate

    text = f"{prefix}HTTP://ops:{PASSWORD}@provider-hyg.invalid/x"
    for scrub in (log_utils.redact_stored_credentials, log_utils._redact_persistent_string,
                  obfuscate.obfuscate_text):
        out = scrub(text)
        _assert_no_password(out)
        assert out.startswith(f"{prefix}HTTP://"), (scrub.__name__, out)
