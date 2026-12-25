"""SMTP failures are logged by reply code, without addresses or reply text (bead v6i92).

The Settings SMTP test and the alert email paths logged SMTP exceptions with
``redact_exception_text``, which removes credentials but keeps everything
else: ``SMTPRecipientsRefused`` is keyed by the recipient addresses, and a
server's reply text can quote the recipient, the sender or the login it
rejected. The Settings test also logged the recipient on success, at INFO.
Each now logs a refusal as its exception type and reply code
(``security.smtp_outbound.smtp_failure_log_text``), as the password-reset path
does since 0.18.2-0279, and the success line names no address.
"""
from __future__ import annotations

import logging
import smtplib
from unittest.mock import MagicMock, patch

import pytest

import config
from security.smtp_outbound import smtp_failure_log_text

RECIPIENT = "ops-v6i92@example.com"
SENDER = "ecm-v6i92@example.com"
LOGIN = "relay-v6i92@example.com"
REPLY_TEXT = "5.1.1 mailbox unavailable for"
ADDRESSES = (RECIPIENT, SENDER, LOGIN)


def _refused_recipient() -> smtplib.SMTPRecipientsRefused:
    return smtplib.SMTPRecipientsRefused({RECIPIENT: (550, f"{REPLY_TEXT} <{RECIPIENT}>".encode())})


def _refused_sender() -> smtplib.SMTPSenderRefused:
    return smtplib.SMTPSenderRefused(553, f"5.7.1 {SENDER} not owned by {LOGIN}".encode(), SENDER)


def _refused_login() -> smtplib.SMTPAuthenticationError:
    return smtplib.SMTPAuthenticationError(535, f"5.7.8 {LOGIN} rejected".encode())


def _assert_clean(caplog, *, code: str) -> None:
    lines = [r.getMessage() for r in caplog.records]
    assert lines, "nothing was logged"
    for line in lines:
        for value in ADDRESSES:
            assert value not in line, line
        assert REPLY_TEXT not in line and "not owned by" not in line and "rejected" not in line, line
    assert any(f"reply {code}" in line for line in lines), lines


# --- the helper --------------------------------------------------------------

@pytest.mark.parametrize("error, expected", [
    (_refused_recipient(), "SMTPRecipientsRefused: the server refused 1 recipient (reply 550)"),
    (_refused_sender(), "SMTPSenderRefused (reply 553)"),
    (_refused_login(), "SMTPAuthenticationError (reply 535)"),
    (smtplib.SMTPDataError(554, b"5.6.0 message for ops@example.com refused"), "SMTPDataError (reply 554)"),
])
def test_a_refusal_is_its_type_and_reply_code(error, expected):
    assert smtp_failure_log_text(error) == expected


def test_several_refused_recipients_give_each_code_once():
    error = smtplib.SMTPRecipientsRefused({
        "a@example.com": (550, b"no"), "b@example.com": (550, b"no"), "c@example.com": (452, b"full"),
    })
    assert smtp_failure_log_text(error) == (
        "SMTPRecipientsRefused: the server refused 3 recipients (reply 452, 550)"
    )


@pytest.mark.parametrize("error", [
    smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
    TimeoutError("timed out"),
    RuntimeError("anything"),
])
def test_an_error_without_a_reply_is_left_to_the_caller(error):
    assert smtp_failure_log_text(error) is None


def test_a_malformed_refusal_still_logs_its_type():
    error = smtplib.SMTPRecipientsRefused(None)
    assert smtp_failure_log_text(error) == "SMTPRecipientsRefused (reply unavailable)"


# --- the Settings SMTP test ---------------------------------------------------

def _settings_request():
    from routers import settings as settings_router

    return settings_router.SMTPTestRequest(
        smtp_host="smtp.v6i92.example.test", smtp_port=587,
        smtp_user=LOGIN, smtp_password="v6i92-typed-" + "value",
        smtp_from_email=SENDER, to_email=RECIPIENT,
    )


async def _run_settings_test(server):
    from routers import settings as settings_router
    from security import ssrf

    async def checked(_host, _port):
        return MagicMock(spec=ssrf.ResolvedTarget)

    stored = config.DispatcharrSettings(smtp_host="smtp.v6i92.example.test", smtp_port=587)
    with patch("security.stream_outbound.validate_outbound_host_target", checked), \
            patch("security.smtp_outbound.open_smtp", return_value=server), \
            patch.object(settings_router, "get_settings", return_value=stored):
        return await settings_router.test_smtp_connection(_settings_request())


@pytest.mark.asyncio
async def test_the_settings_test_success_line_names_no_recipient(caplog):
    with caplog.at_level(logging.DEBUG):
        result = await _run_settings_test(MagicMock())

    assert result["success"] is True
    assert any("SMTP test email sent successfully" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if RECIPIENT in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("step, error, code", [
    ("sendmail", _refused_recipient(), "550"),
    ("login", _refused_login(), "535"),
    ("sendmail", _refused_sender(), "553"),
], ids=["recipient", "login", "sender"])
async def test_the_settings_test_logs_a_refusal_by_reply_code(caplog, step, error, code):
    server = MagicMock()
    getattr(server, step).side_effect = error
    with caplog.at_level(logging.DEBUG):
        result = await _run_settings_test(server)

    assert result["success"] is False
    _assert_clean(caplog, code=code)


# --- the alert email paths -------------------------------------------------------

SMTP_CONFIG = {
    "smtp_host": "smtp.v6i92.example.test", "smtp_port": 587,
    "from_email": SENDER, "from_name": "ECM",
    "use_tls": False, "use_ssl": False,
    "smtp_user": LOGIN, "smtp_password": "v6i92-relay-" + "value",
}


async def _run_alert(call, server):
    from alert_methods import AlertMessage
    from alert_methods_smtp import SMTPMethod

    method = SMTPMethod(1, "Ops", {"to_emails": [RECIPIENT]})
    message = AlertMessage(title="t", message="m", notification_type="info")
    calls = {
        "send": lambda: method.send(message),
        "send_digest": lambda: method.send_digest([message, message]),
        "test_connection": method.test_connection,
    }
    with patch.object(SMTPMethod, "_get_smtp_config", return_value=dict(SMTP_CONFIG)), \
            patch("alert_methods_smtp.open_smtp", return_value=server):
        return await calls[call]()


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["send", "send_digest"])
@pytest.mark.parametrize("step, error, code", [
    ("sendmail", _refused_recipient(), "550"),
    ("sendmail", _refused_sender(), "553"),
    ("login", _refused_login(), "535"),
], ids=["recipient", "sender", "login"])
async def test_an_alert_email_logs_a_refusal_by_reply_code(caplog, call, step, error, code):
    server = MagicMock()
    getattr(server, step).side_effect = error
    with caplog.at_level(logging.DEBUG):
        sent = await _run_alert(call, server)
    assert sent is False

    _assert_clean(caplog, code=code)


@pytest.mark.asyncio
async def test_the_alert_connection_test_logs_a_refusal_by_reply_code(caplog):
    server = MagicMock()
    server.login.side_effect = smtplib.SMTPHeloError(501, f"5.5.4 {LOGIN} rejected".encode())
    with caplog.at_level(logging.DEBUG):
        ok, _detail = await _run_alert("test_connection", server)

    assert ok is False
    _assert_clean(caplog, code="501")


# --- the M3U digest -------------------------------------------------------------

def test_the_m3u_digest_logs_a_refusal_by_reply_code(caplog):
    from tasks.m3u_digest import M3UDigestTask

    task = M3UDigestTask.__new__(M3UDigestTask)
    task.task_id = "m3u_digest"
    server = MagicMock()
    server.sendmail.side_effect = _refused_recipient()
    with patch("security.smtp_outbound.open_smtp", return_value=server), \
            caplog.at_level(logging.DEBUG):
        ok = task._send_custom_email_with_config_sync(
            dict(SMTP_CONFIG), [RECIPIENT], "subject", "<p>x</p>", "x",
        )

    assert ok is False
    _assert_clean(caplog, code="550")
