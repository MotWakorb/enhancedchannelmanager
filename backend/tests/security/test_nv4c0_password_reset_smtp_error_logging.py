"""The password-reset email logs SMTP failures scrubbed (bead nv4c0).

``send_password_reset_email`` logged ``SMTPAuthenticationError`` and every other
``SMTPException`` with ``%s`` of the raw exception. A server reply can quote the
login it rejected, the relay password, or a URL with credentials in it; an
``SMTPRecipientsRefused`` names the address the reset was for. The message now
loses the relay password, the login, the recipient and URL credentials before
it is logged, and a refused recipient is logged by its reply codes only. The
record itself is checked, not a log sink, so the sinks' own sweep of
registered values cannot make these pass.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

import logging
import smtplib
from unittest.mock import patch

import pytest

import config

RELAY_PASSWORD = "nv4c0-Relay&Pw9K"
RECIPIENT = "nv4c0.subscriber@example.test"
URL_SECRET = "nv4c0UrlPw7Q"


def _settings() -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        smtp_host="smtp.example.test", smtp_port=587, smtp_from_email="ecm@example.test",
        smtp_user="relay@example.test", smtp_password=RELAY_PASSWORD, smtp_use_tls=False,
    )


class _FailingServer:
    def __init__(self, error: BaseException, at: str):
        self._error = error
        self._at = at

    def starttls(self, **_kwargs):
        return None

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


REPLY = (
    f"5.7.8 login relay@example.test password {RELAY_PASSWORD} rejected; "
    f"see http://relayuser:{URL_SECRET}@smtp.example.test/help"
).encode()


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPAuthenticationError(535, REPLY),
        smtplib.SMTPResponseException(554, REPLY),
        smtplib.SMTPDataError(554, REPLY),
    ],
    ids=["authentication", "response", "data"],
)
def test_an_smtp_reply_is_scrubbed_before_it_is_logged(error, caplog):
    at = "login" if isinstance(error, smtplib.SMTPAuthenticationError) else "sendmail"
    logged = _send(error, at, caplog)
    assert "SMTP" in logged
    assert RELAY_PASSWORD not in logged
    assert "relay@example.test" not in logged
    assert URL_SECRET not in logged


def test_a_refused_recipient_is_logged_without_its_address(caplog):
    error = smtplib.SMTPRecipientsRefused({RECIPIENT: (550, f"5.1.1 <{RECIPIENT}> unknown".encode())})
    logged = _send(error, "sendmail", caplog)
    assert "550" in logged
    assert RECIPIENT not in logged


def test_an_unexpected_error_is_scrubbed_before_it_is_logged(caplog):
    logged = _send(RuntimeError(f"relay said {RELAY_PASSWORD}"), "login", caplog)
    assert "RuntimeError" in logged
    assert RELAY_PASSWORD not in logged
    assert all(record.exc_info is None for record in caplog.records if record.name == "auth.routes")
