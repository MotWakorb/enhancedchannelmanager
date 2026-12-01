"""Alert-method credentials are registered with the value-based log scrubber.

#1027 review finding 4. Since GH #1026 the Discord webhook URL and the
Telegram bot token live only in ``alert_methods.config`` rows, not in
``settings.json``. Settings values are registered with
``log_utils.register_sensitive_values`` when they load (``main.startup``,
``DispatcharrClient.__init__``), so a settings secret that reaches a log line
by any route (an exception, an upstream error body) is replaced with
``***REDACTED***``. The alert-method secrets were never registered, so the
same line carried them raw.

These register at load, create and update time. Each test has production
code write the log line (a Discord send logging a failed upstream body that
echoes the values) through the real persistent JSON handler (``ecm.log``)
and reads the file, and passes the same body through
``redact_log_diagnostic``, the other consumer of the registry. The test
itself never hands a credential to a logging call. The in-memory ring buffer is not a value-scrubbed
sink by design, so it is not asserted on here.
"""
import json
import logging

import pytest

import alert_methods
from alert_methods_discord import DiscordWebhookMethod
from alert_methods_ntfy import NtfyMethod
from alert_methods_smtp import SMTPMethod
from alert_methods_telegram import TelegramBotMethod
from models import AlertMethod

# Token-shaped values assembled from parts (docs/pytest_conventions.md).
WEBHOOK = "https://discord.com/api/webhooks/" + "4242/" + "scrubme" + "webhook"
WEBHOOK_2 = "https://discord.com/api/webhooks/" + "4343/" + "rotated" + "webhook"
BOT_TOKEN = "987654321:" + "AAEscrubme" + "bottoken01"
BOT_TOKEN_2 = "987654321:" + "AAErotated" + "bottoken02"
NTFY_TOKEN = "tk_" + "scrubme" + "ntfytoken"
SMTP_ROW_PASSWORD = "scrubme-" + "smtp-row-pass"
SMTP_SHARED_PASSWORD = "scrubme-" + "smtp-shared-pass"
REDACTED = "***REDACTED***"


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    for cls in (DiscordWebhookMethod, TelegramBotMethod, NtfyMethod, SMTPMethod):
        monkeypatch.setitem(alert_methods._method_registry, cls.method_type, cls)
    monkeypatch.setattr(alert_methods, "_manager", None)


@pytest.fixture
def log_text(tmp_path):
    """Root logger -> real persistent JSON file; returns a reader."""
    from log_utils import InterProcessRotatingJsonHandler, install_safe_logging
    from observability import JsonFormatter

    root = logging.getLogger()
    old_level, old_factory = root.level, logging.getLogRecordFactory()
    path = tmp_path / "logs" / "ecm.log"
    persistent = InterProcessRotatingJsonHandler(path, max_bytes=1_000_000, backup_count=1)
    persistent.setFormatter(JsonFormatter())
    root.addHandler(persistent)
    install_safe_logging()
    root.setLevel(logging.INFO)
    try:
        yield path.read_text
    finally:
        root.removeHandler(persistent)
        persistent.close()
        root.setLevel(old_level)
        logging.setLogRecordFactory(old_factory)


class _EchoingResponse:
    """An upstream 400 whose body echoes what the request carried."""

    status = 400
    headers: dict = {}

    def __init__(self, body):
        self._body = body

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _EchoingSession:
    def __init__(self, body):
        self._body = body

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *a, **k):
        return _EchoingResponse(self._body)


async def _log_and_read(log_text, monkeypatch, *values):
    """Have PRODUCTION code log ``values``, then read what reached the sinks.

    A Discord destination's send logs the upstream body of a failed post
    ("Failed with status ...: <body>"); here the upstream echoes the values,
    the realistic route by which a stored credential reaches a log line. The
    probe destination is built directly (not through ``create_method``), so
    its own URL is not what registers anything. Returns the persistent log
    and the diagnostic scrub (``redact_log_diagnostic``) of the same body.
    """
    from log_utils import redact_log_diagnostic

    body = "upstream echoed the destination: " + " | ".join(values)
    monkeypatch.setattr("aiohttp.ClientSession", _EchoingSession(body))
    probe = DiscordWebhookMethod(9999, "echo-probe", {"webhook_url": "https://discord.com/api/webhooks/1/probe"})
    assert await probe.send(alert_methods.AlertMessage(title="probe", message="probe")) is False
    return log_text(), redact_log_diagnostic(body)


def _assert_scrubbed(outputs, *secrets):
    for text in outputs:
        assert "upstream echoed the destination" in text, "the probe line must reach this sink"
        for secret in secrets:
            assert secret not in text, f"alert-method secret reached a log sink raw: {secret[:12]}..."
        assert REDACTED in text


def _insert(test_session, method_type, config, **extra):
    row = AlertMethod(
        name=method_type, method_type=method_type, enabled=True, config=json.dumps(config), **extra,
    )
    test_session.add(row)
    test_session.commit()
    return row.id


@pytest.mark.asyncio
async def test_secrets_are_registered_when_methods_load(async_client, test_session, log_text, monkeypatch):
    _insert(test_session, "discord", {"webhook_url": WEBHOOK})
    _insert(test_session, "telegram", {"bot_token": BOT_TOKEN, "chat_id": "-100777"})
    _insert(test_session, "ntfy", {
        "server_url": "https://ntfy.example.test", "topic": "ops", "access_token": NTFY_TOKEN,
    })
    _insert(test_session, "smtp", {"to_emails": ["ops@example.test"], "password": SMTP_ROW_PASSWORD})

    manager = alert_methods.AlertMethodManager()
    manager.load_methods()
    assert len(manager._methods) == 4

    outputs = await _log_and_read(log_text, monkeypatch, WEBHOOK, BOT_TOKEN, NTFY_TOKEN, SMTP_ROW_PASSWORD)
    _assert_scrubbed(outputs, WEBHOOK, BOT_TOKEN, NTFY_TOKEN, SMTP_ROW_PASSWORD)


@pytest.mark.asyncio
async def test_secrets_are_registered_when_methods_are_created(async_client, log_text, monkeypatch):
    for body in (
        {"name": "D", "method_type": "discord", "config": {"webhook_url": WEBHOOK}},
        {"name": "T", "method_type": "telegram", "config": {"bot_token": BOT_TOKEN, "chat_id": "-100777"}},
    ):
        response = await async_client.post("/api/alert-methods", json={**body, "enabled": True})
        assert response.status_code == 200, response.text

    outputs = await _log_and_read(log_text, monkeypatch, WEBHOOK, BOT_TOKEN)
    _assert_scrubbed(outputs, WEBHOOK, BOT_TOKEN)


@pytest.mark.asyncio
async def test_rotated_secrets_are_registered_when_methods_are_updated(async_client, log_text, monkeypatch):
    ids = {}
    for kind, body in (
        ("discord", {"name": "D", "method_type": "discord", "config": {"webhook_url": WEBHOOK}}),
        ("telegram", {"name": "T", "method_type": "telegram", "config": {"bot_token": BOT_TOKEN, "chat_id": "-1"}}),
    ):
        response = await async_client.post("/api/alert-methods", json={**body, "enabled": False})
        assert response.status_code == 200, response.text
        ids[kind] = response.json()["id"]

    # Disabled rows are not loaded by the manager; the update must still
    # register the new values.
    for kind, config in (("discord", {"webhook_url": WEBHOOK_2}), ("telegram", {"bot_token": BOT_TOKEN_2})):
        response = await async_client.patch(f"/api/alert-methods/{ids[kind]}", json={"config": config})
        assert response.status_code == 200, response.text

    outputs = await _log_and_read(log_text, monkeypatch, WEBHOOK_2, BOT_TOKEN_2)
    _assert_scrubbed(outputs, WEBHOOK_2, BOT_TOKEN_2)


@pytest.mark.asyncio
async def test_smtp_method_registers_the_shared_smtp_password(monkeypatch, log_text):
    """An SMTP row carries no password: it sends with the shared SMTP
    settings, so creating one registers ``settings.smtp_password``."""
    import config

    settings = config.get_settings()
    monkeypatch.setattr(settings, "smtp_password", SMTP_SHARED_PASSWORD)

    assert alert_methods.create_method("smtp", 1, "Email", {"to_emails": ["ops@example.test"]}) is not None

    outputs = await _log_and_read(log_text, monkeypatch, SMTP_SHARED_PASSWORD)
    _assert_scrubbed(outputs, SMTP_SHARED_PASSWORD)


@pytest.mark.asyncio
async def test_a_discord_display_name_is_not_treated_as_a_secret(log_text, monkeypatch):
    """``username`` on a Discord row is the post-as name ("ECM Alerts"), not
    a credential identity; registering it would redact ordinary log text."""
    alert_methods.create_method("discord", 1, "D", {"webhook_url": WEBHOOK, "username": "ECM Alerts"})

    persistent, diagnostic = await _log_and_read(log_text, monkeypatch, "ECM Alerts")
    assert "ECM Alerts" in persistent
    assert "ECM Alerts" in diagnostic
