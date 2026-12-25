"""The email alert method, the digest email and alert dispatch log exceptions scrubbed.

Bead enhancedchannelmanager-f88y3.30. These sites passed the raw exception as
a log argument, several through ``logger.exception``, which also attaches the
raw traceback. Every sink scrubs since f88y3.29, so nothing reached a log in
the clear, but the record itself carried the raw text: a sink that does not
scrub (a test's ``caplog``, a handler added later, ``Handler.handleError``
printing the arguments to stderr) would show it. They now log
``redact_exception_text(e)`` (message only) or ``redact_exception(e)`` (the
scrubbed chain, for the ``logger.exception`` sites), like the other alert
methods do, and attach no raw ``exc_info``.

An SMTP server's reply, a SQLAlchemy error's parameters and an alert
method's error can all echo a credential, so the exception text here holds a
password, a webhook URL and a bot token. They are built from patterned parts
(docs/pytest_conventions.md).
"""
import json
import logging
import smtplib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import alert_methods
from alert_methods import AlertMessage, AlertMethodManager
from alert_methods_smtp import SMTPMethod
from services import notification_service
from tasks.m3u_digest import M3UDigestTask

# Bead nnqqz: the SMTP host is checked, and must resolve, before smtplib connects.
pytestmark = pytest.mark.usefixtures("smtp_host_resolves")

PASSWORD_SECRET = "Sm" * 6 + "30"
WEBHOOK_SECRET = "Dg" * 17 + "-" + "Wh" * 16
WEBHOOK_URL = "https://discord.com/api/webhooks/" + "3" * 18 + "/" + WEBHOOK_SECRET
BOT_SECRET = "Al" * 9 + "Rt" * 9
BOT_TOKEN = "300300300:" + BOT_SECRET
SECRETS = (PASSWORD_SECRET, WEBHOOK_SECRET, BOT_SECRET)
LEAKY = "password=%s hook=%s bot=%s" % (PASSWORD_SECRET, WEBHOOK_URL, BOT_TOKEN)

SMTP_CONFIG = {
    "smtp_host": "smtp.example",
    "smtp_port": 587,
    "from_email": "ecm@example.com",
    "from_name": "ECM",
    "use_tls": False,
    "use_ssl": False,
    "smtp_user": "",
    "smtp_password": "",
}


def _records(caplog, marker: str) -> list:
    found = [r for r in caplog.records if marker in r.getMessage()]
    assert found, "nothing logged containing %r" % marker
    return found


def _assert_scrubbed(caplog, marker: str, *, keeps: str) -> None:
    for record in _records(caplog, marker):
        message = record.getMessage()
        assert [s for s in SECRETS if s in message] == [], message
        assert record.exc_info is None, "raw traceback attached"
        # Still useful: the scrubbed exception text is in the line.
        assert keeps in message, message


def _message(title="f88y3-30"):
    return AlertMessage(title=title, message="body", notification_type="error")


# --- SMTP alert method --------------------------------------------------------


@pytest.mark.parametrize(
    "error, marker, keeps",
    [
        # Bead v6i92: a server refusal is logged by its reply code only.
        (
            smtplib.SMTPAuthenticationError(535, ("denied " + LEAKY).encode()),
            "Authentication failed", "reply 535",
        ),
        (smtplib.SMTPException("refused " + LEAKY), "SMTP error", "password="),
        (RuntimeError("broke " + LEAKY), "Unexpected error", "password="),
    ],
    ids=["auth", "smtp", "unexpected"],
)
async def test_smtp_send_failure_logs_scrubbed(caplog, error, marker, keeps):
    method = SMTPMethod(30, "f88y3-30-smtp", {"to_emails": ["ops@example.com"]})
    with patch.object(SMTPMethod, "_get_smtp_config", return_value=dict(SMTP_CONFIG)), \
         patch("alert_methods_smtp.smtplib.SMTP", side_effect=error), \
         caplog.at_level(logging.DEBUG):
        assert await method.send(_message()) is False

    _assert_scrubbed(caplog, marker, keeps=keeps)


async def test_smtp_digest_failure_logs_scrubbed(caplog):
    method = SMTPMethod(30, "f88y3-30-smtp", {"to_emails": ["ops@example.com"]})
    with patch.object(SMTPMethod, "_get_smtp_config", return_value=dict(SMTP_CONFIG)), \
         patch("alert_methods_smtp.smtplib.SMTP", side_effect=RuntimeError("broke " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        assert await method.send_digest([_message("a"), _message("b")]) is False

    _assert_scrubbed(caplog, "Failed to send digest", keeps="RuntimeError")


async def test_smtp_connection_test_failure_logs_scrubbed(caplog):
    method = SMTPMethod(30, "f88y3-30-smtp", {"to_emails": ["ops@example.com"]})
    with patch.object(SMTPMethod, "_get_smtp_config", return_value=dict(SMTP_CONFIG)), \
         patch("alert_methods_smtp.smtplib.SMTP", side_effect=RuntimeError("broke " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        ok, _detail = await method.test_connection()

    assert ok is False
    _assert_scrubbed(caplog, "Connection test", keeps="password=")


# --- M3U digest email ---------------------------------------------------------


def test_digest_smtp_send_failure_logs_scrubbed(caplog):
    with patch("smtplib.SMTP", side_effect=smtplib.SMTPException("refused " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        ok = M3UDigestTask()._send_custom_email_with_config_sync(
            dict(SMTP_CONFIG), ["ops@example.com"], "subject", "<p>x</p>", "x",
        )

    assert ok is False
    _assert_scrubbed(caplog, "SMTP error", keeps="password=")


async def test_digest_email_fallback_failure_logs_scrubbed(caplog):
    settings = SimpleNamespace(is_smtp_configured=lambda: False)
    with patch("config.get_settings", return_value=settings), \
         patch("alert_methods.get_alert_manager", side_effect=RuntimeError("broke " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        ok = await M3UDigestTask()._send_digest_email(["ops@example.com"], "s", "<p>x</p>", "x")

    assert ok is False
    _assert_scrubbed(caplog, "Failed to send digest email", keeps="password=")


# --- alert dispatch -------------------------------------------------------------


def _session_returning(rows):
    session = MagicMock()
    session.query.return_value.all.return_value = rows
    return session


def test_alert_method_load_failure_logs_scrubbed(caplog):
    row = SimpleNamespace(
        id=30, name="f88y3-30-row", method_type="discord", enabled=True,
        config=json.dumps({"webhook_url": "https://discord.com/api/webhooks/1/x"}),
    )
    with patch("database.get_session", return_value=_session_returning([row])), \
         patch("alert_methods.create_method", side_effect=RuntimeError("broke " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        AlertMethodManager().load_methods()

    _assert_scrubbed(caplog, "Error loading method", keeps="password=")


def test_alert_methods_load_failure_logs_scrubbed(caplog):
    session = MagicMock()
    session.query.side_effect = RuntimeError("db broke " + LEAKY)
    with patch("database.get_session", return_value=session), caplog.at_level(logging.DEBUG):
        AlertMethodManager().load_methods()

    _assert_scrubbed(caplog, "Error loading alert methods", keeps="password=")


async def test_scheduled_flush_failure_logs_scrubbed(caplog):
    manager = AlertMethodManager(digest_window_seconds=0)
    with patch.object(manager, "_flush_buffer", AsyncMock(side_effect=RuntimeError("broke " + LEAKY))), \
         caplog.at_level(logging.DEBUG):
        await manager._schedule_flush()

    _assert_scrubbed(caplog, "Error in scheduled flush", keeps="password=")


# --- notification service -------------------------------------------------------


def _raising_session(**side_effects):
    session = MagicMock()
    for name, error in side_effects.items():
        getattr(session, name).side_effect = error
    return session


def test_task_alert_config_failure_logs_scrubbed(caplog):
    with patch.object(notification_service, "get_session", side_effect=RuntimeError("db " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        assert notification_service.task_start_alerts_enabled("f88y3-30") is False

    _assert_scrubbed(caplog, "Failed to read alert config", keeps="password=")


async def test_create_notification_failure_logs_scrubbed(caplog):
    session = _raising_session(add=RuntimeError("insert " + LEAKY))
    with patch.object(notification_service, "get_session", return_value=session), \
         caplog.at_level(logging.DEBUG):
        result = await notification_service.create_notification_internal(
            message="m", notification_type="info", send_alerts=False,
        )

    assert result is None
    _assert_scrubbed(caplog, "Failed to create notification", keeps="RuntimeError")


async def test_update_notification_failure_logs_scrubbed(caplog):
    session = _raising_session(query=RuntimeError("update " + LEAKY))
    with patch.object(notification_service, "get_session", return_value=session), \
         caplog.at_level(logging.DEBUG):
        assert await notification_service.update_notification_internal(30, message="m") is None

    _assert_scrubbed(caplog, "Failed to update notification", keeps="RuntimeError")


async def test_delete_notifications_failure_logs_scrubbed(caplog):
    session = _raising_session(query=RuntimeError("delete " + LEAKY))
    with patch.object(notification_service, "get_session", return_value=session), \
         caplog.at_level(logging.DEBUG):
        assert await notification_service.delete_notifications_by_source_internal("f88y3-30") == 0

    _assert_scrubbed(caplog, "Failed to delete notifications", keeps="RuntimeError")


async def test_dispatch_method_lookup_failure_logs_scrubbed(caplog):
    with patch.object(notification_service, "get_session", side_effect=RuntimeError("db " + LEAKY)), \
         caplog.at_level(logging.DEBUG):
        await notification_service._dispatch_to_alert_channels(
            title="t", message="m", notification_type="error", source="f88y3-30", metadata=None,
        )

    _assert_scrubbed(caplog, "Failed to read enabled alert methods", keeps="password=")


async def test_dispatch_queue_failure_logs_scrubbed(caplog):
    session = MagicMock()
    session.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(method_type="discord"),
    ]
    with patch.object(notification_service, "get_session", return_value=session), \
         patch.object(alert_methods, "send_alert", AsyncMock(side_effect=RuntimeError("queue " + LEAKY))), \
         caplog.at_level(logging.DEBUG):
        await notification_service._dispatch_to_alert_channels(
            title="t", message="m", notification_type="error", source="f88y3-30", metadata=None,
        )

    _assert_scrubbed(caplog, "Failed to queue alert methods", keeps="password=")
