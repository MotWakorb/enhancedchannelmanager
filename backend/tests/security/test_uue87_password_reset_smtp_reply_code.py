"""The password-reset email logs an SMTP refusal by type and reply code only
(bead enhancedchannelmanager-uue87, following v6i92).

nv4c0 scrubbed the relay password, the login and the recipient out of the
server's reply before the reset path logged it, but the rest of the reply
text was still logged, and a reply can quote anything the server saw. The
settings test, alert and digest paths log only the exception type and reply
code (``security.smtp_outbound.smtp_failure_log_text``); the reset path now
does the same for authentication and protocol errors. An SMTP error that
carries no reply keeps its scrubbed message.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

import logging
import smtplib
from unittest.mock import patch

import pytest

import config

RECIPIENT = "uue87.subscriber@example.test"
REPLY_MARKER = "uue87-reply-text-marker"


def _settings() -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        smtp_host="smtp.example.test", smtp_port=587, smtp_from_email="ecm@example.test",
        smtp_user="relay@example.test", smtp_password="uue87-Relay-Pw", smtp_use_tls=False,
    )


class _FailingServer:
    def __init__(self, error: BaseException, at: str):
        self._error = error
        self._at = at

    def login(self, *_args):
        if self._at == "login":
            raise self._error

    def sendmail(self, *_args):
        if self._at == "sendmail":
            raise self._error

    def quit(self):
        return None


def _send(error: BaseException, at: str, caplog) -> str:
    from auth import routes

    caplog.set_level(logging.DEBUG, logger="auth.routes")
    with patch.object(routes, "get_settings", return_value=_settings()), \
         patch.object(routes, "open_smtp", return_value=_FailingServer(error, at)):
        sent = routes.send_password_reset_email(RECIPIENT, "token", "https://ecm.example.test")
    assert sent is False
    return "\n".join(record.getMessage() for record in caplog.records if record.name == "auth.routes")


@pytest.mark.parametrize(
    ("error", "at", "type_name", "code"),
    [
        (smtplib.SMTPAuthenticationError(535, f"5.7.8 {REPLY_MARKER}".encode()),
         "login", "SMTPAuthenticationError", "535"),
        (smtplib.SMTPDataError(554, f"5.6.0 {REPLY_MARKER}".encode()),
         "sendmail", "SMTPDataError", "554"),
        (smtplib.SMTPSenderRefused(553, f"5.1.8 {REPLY_MARKER}".encode(), "ecm@example.test"),
         "sendmail", "SMTPSenderRefused", "553"),
    ],
    ids=["authentication", "data", "sender-refused"],
)
def test_a_refusal_is_logged_by_type_and_reply_code_without_its_text(
    error, at, type_name, code, caplog,
):
    logged = _send(error, at, caplog)
    assert type_name in logged
    assert code in logged
    assert REPLY_MARKER not in logged
    assert "ecm@example.test" not in logged


def test_a_refused_recipient_is_logged_by_reply_code(caplog):
    error = smtplib.SMTPRecipientsRefused({RECIPIENT: (550, f"5.1.1 {REPLY_MARKER}".encode())})
    logged = _send(error, "sendmail", caplog)
    assert "550" in logged
    assert REPLY_MARKER not in logged
    assert RECIPIENT not in logged


def test_an_smtp_error_without_a_reply_keeps_its_scrubbed_message(caplog):
    logged = _send(smtplib.SMTPServerDisconnected("uue87 connection closed"), "sendmail", caplog)
    assert "uue87 connection closed" in logged
