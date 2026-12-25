"""Every SMTP send closes its connection, whatever fails (bead kvrpd).

The M3U digest called ``server.quit()`` only after a successful send, so a
failed STARTTLS, login or send left the connection open. The other send paths
quit in a ``finally``, but ``SMTP.quit`` closes the socket only when the server
answers QUIT, and an exception from it replaced the send's own error. Every
path now ends the session with ``security.smtp_outbound.close_smtp``.
"""
from __future__ import annotations

import smtplib
from unittest.mock import MagicMock, patch

import pytest

from security import smtp_outbound

CONFIG = {
    "smtp_host": "smtp.kvrpd.example.test",
    "smtp_port": 587,
    "from_email": "ecm@kvrpd.example.test",
    "use_tls": True,
    "use_ssl": False,
    "smtp_user": "relay@kvrpd.example.test",
    "smtp_password": "kvrpd-relay-" + "value",
}


def _server(**failures) -> MagicMock:
    server = MagicMock(spec=smtplib.SMTP)
    for name, error in failures.items():
        getattr(server, name).side_effect = error
    return server


def _send_digest(server) -> bool:
    from tasks.m3u_digest import M3UDigestTask

    task = M3UDigestTask.__new__(M3UDigestTask)
    task.task_id = "m3u_digest"
    with patch("security.smtp_outbound.open_smtp", return_value=server):
        return task._send_custom_email_with_config_sync(
            dict(CONFIG), ["ops@kvrpd.example.test"], "subject", "<p>x</p>", "x",
        )


def _closed(server) -> bool:
    return server.quit.called or server.close.called


@pytest.mark.parametrize("step, error", [
    ("starttls", smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")),
    ("login", smtplib.SMTPAuthenticationError(535, b"5.7.8 rejected")),
    ("sendmail", smtplib.SMTPDataError(554, b"5.6.0 rejected")),
    ("sendmail", OSError("connection reset")),
], ids=["starttls", "login", "sendmail", "socket"])
def test_the_m3u_digest_closes_the_connection_when_a_step_fails(step, error):
    server = _server(**{step: error})

    assert _send_digest(server) is False
    assert _closed(server)


def test_the_m3u_digest_still_closes_after_a_successful_send():
    server = _server()

    assert _send_digest(server) is True
    assert server.quit.called


def test_a_failed_quit_still_closes_the_socket_and_does_not_mask_the_error():
    server = _server(
        login=smtplib.SMTPAuthenticationError(535, b"5.7.8 rejected"),
        quit=smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
    )

    assert _send_digest(server) is False
    assert server.close.called


def test_close_smtp_never_raises():
    server = _server(quit=OSError("broken pipe"), close=OSError("bad file descriptor"))

    smtp_outbound.close_smtp(server)

    assert server.quit.called and server.close.called


def test_close_smtp_quits_politely_when_it_can():
    server = _server()

    smtp_outbound.close_smtp(server)

    server.quit.assert_called_once()
    server.close.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["send", "send_digest", "test_connection"])
async def test_the_alert_email_paths_close_when_quit_fails(call, smtp_host_resolves):
    """The alert paths quit in a finally; a failed QUIT now closes the socket."""
    from alert_methods import AlertMessage
    from alert_methods_smtp import SMTPMethod

    server = _server(
        login=smtplib.SMTPAuthenticationError(535, b"5.7.8 rejected"),
        quit=smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
    )
    method = SMTPMethod(1, "Ops", {"to_emails": ["ops@kvrpd.example.test"]})
    message = AlertMessage(title="t", message="m", notification_type="info")
    smtp_config = {
        "smtp_host": CONFIG["smtp_host"], "smtp_port": 587,
        "from_email": CONFIG["from_email"], "from_name": "ECM",
        "use_tls": False, "use_ssl": False,
        "smtp_user": CONFIG["smtp_user"], "smtp_password": CONFIG["smtp_password"],
    }
    calls = {
        "send": lambda: method.send(message),
        "send_digest": lambda: method.send_digest([message, message]),
        "test_connection": method.test_connection,
    }
    with patch.object(SMTPMethod, "_get_smtp_config", return_value=smtp_config), \
            patch("alert_methods_smtp.open_smtp", return_value=server):
        result = await calls[call]()

    assert (result[0] if call == "test_connection" else result) is False
    assert server.close.called
