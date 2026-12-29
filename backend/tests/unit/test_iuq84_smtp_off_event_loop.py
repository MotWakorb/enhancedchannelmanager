"""SMTP connects, STARTTLS, login and send run off the event loop (bead iuq84).

``smtplib`` blocks. The alert email send, its digest and its connection test,
the Settings test-smtp endpoint and the password-reset email ran it on the
event loop, so a slow or unreachable SMTP server stalled every request for up
to the connect timeout. Each path now hands the blocking part to a worker
thread. The M3U digest already did; it is pinned here as well.

Each test replaces the connect with one that signals it has started, then
waits for the event loop to set a gate. A coroutine running next to the send
sets the gate once the connect has started, which it can only do while the
loop is free. On the loop, the connect blocks the loop, the gate is never set,
and the wait gives up after ``GATE_TIMEOUT`` and records that.
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

import pytest

import config

GATE_TIMEOUT = 2.0


class _SlowConnect:
    """An ``open_smtp`` stand-in that blocks until the loop sets the gate."""

    def __init__(self):
        self.started = threading.Event()
        self.gate = threading.Event()
        self.released: list[bool] = []
        self.server = MagicMock()

    def __call__(self, *_args, **_kwargs):
        self.started.set()
        self.released.append(self.gate.wait(timeout=GATE_TIMEOUT))
        return self.server

    async def open_gate(self):
        # Yield to the loop until the connect has started (bounded, so a send
        # that never connects fails on ``released`` instead of hanging).
        for _ in range(int(GATE_TIMEOUT * 2 / 0.005)):
            if self.started.is_set():
                break
            await asyncio.sleep(0.005)
        self.gate.set()


def _settings() -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        smtp_host="smtp.iuq84.example.test", smtp_port=587,
        smtp_from_email="ecm@iuq84.example.test",
        smtp_user="relay@iuq84.example.test", smtp_password="iuq84-relay-" + "value",
    )


async def _run_beside_the_gate(slow: _SlowConnect, send):
    result, _ = await asyncio.gather(send(), slow.open_gate())
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["send", "send_digest", "test_connection"])
async def test_alert_email_paths_leave_the_loop_free(call):
    from alert_methods import AlertMessage
    from alert_methods_smtp import SMTPMethod

    slow = _SlowConnect()
    method = SMTPMethod(1, "Ops", {"to_emails": ["ops@iuq84.example.test"]})
    message = AlertMessage(title="t", message="m", notification_type="info")
    calls = {
        "send": lambda: method.send(message),
        "send_digest": lambda: method.send_digest([message, message]),
        "test_connection": method.test_connection,
    }
    with patch("alert_methods_smtp.get_settings", return_value=_settings()), \
            patch("alert_methods_smtp.open_smtp", slow):
        result = await _run_beside_the_gate(slow, calls[call])

    assert slow.released and all(slow.released), "the SMTP connect ran on the event loop"
    assert result if call != "test_connection" else result[0]
    assert slow.server.sendmail.called
    assert slow.server.quit.called


@pytest.mark.asyncio
async def test_settings_test_smtp_leaves_the_loop_free():
    from routers import settings as settings_router
    from security import ssrf

    slow = _SlowConnect()
    request = settings_router.SMTPTestRequest(
        smtp_host="smtp.iuq84.example.test", smtp_port=587,
        smtp_user="relay@iuq84.example.test", smtp_password="iuq84-typed-" + "value",
        smtp_from_email="ecm@iuq84.example.test", to_email="ops@iuq84.example.test",
    )

    async def checked(_host, _port):
        return MagicMock(spec=ssrf.ResolvedTarget)

    with patch("security.stream_outbound.validate_outbound_host_target", checked), \
            patch("security.smtp_outbound.open_smtp", slow), \
            patch.object(settings_router, "get_settings", return_value=_settings()):
        result = await _run_beside_the_gate(
            slow, lambda: settings_router.test_smtp_connection(request),
        )

    assert slow.released and all(slow.released), "the SMTP connect ran on the event loop"
    assert result["success"] is True
    assert slow.server.sendmail.called and slow.server.quit.called


@pytest.mark.asyncio
async def test_the_password_reset_route_sends_off_the_loop(async_client, test_session):
    from auth import routes
    from auth.password import hash_password
    from models import User

    user = User(
        username="iuq84-user", email="iuq84-user@example.com",
        password_hash=hash_password("iuq84-user-" + "password"),
        auth_provider="local", is_admin=False, is_active=True,
    )
    test_session.add(user)
    test_session.commit()

    slow = _SlowConnect()

    def send(*_args):
        slow(*_args)
        return True

    with patch.object(routes, "send_password_reset_email", side_effect=send):
        response, _ = await asyncio.gather(
            async_client.post("/api/auth/forgot-password", json={"email": user.email}),
            slow.open_gate(),
        )

    assert response.status_code == 200
    assert slow.released and all(slow.released), "the reset email was sent on the event loop"


def test_the_m3u_digest_send_runs_in_a_worker_thread():
    from tasks.m3u_digest import M3UDigestTask

    task = M3UDigestTask.__new__(M3UDigestTask)
    task.task_id = "m3u_digest"
    slow = _SlowConnect()

    async def run():
        with patch("security.smtp_outbound.open_smtp", slow):
            return await _run_beside_the_gate(
                slow,
                lambda: task._send_custom_email_with_config(
                    {"smtp_host": "smtp.iuq84.example.test", "smtp_port": 587,
                     "from_email": "ecm@iuq84.example.test"},
                    ["ops@iuq84.example.test"], "subject", "<p>x</p>", "x",
                ),
            )

    assert asyncio.run(run()) is True
    assert slow.released and all(slow.released)
