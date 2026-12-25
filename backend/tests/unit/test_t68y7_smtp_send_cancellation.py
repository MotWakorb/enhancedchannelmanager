"""A cancelled SMTP send stops its worker thread promptly and sends nothing after (bead t68y7).

Since bead iuq84 every SMTP send runs ``smtplib`` in a worker thread.
Cancelling the task that awaits it did not stop the thread: it ran on, through
login and the send, until the socket timeout (10 or 30 seconds). Each send now
runs through ``security.smtp_outbound.run_smtp_in_thread``, which on
cancellation shuts the connection's socket down (blocked I/O fails at once)
and stops the worker before its next step.

The tests drive a real ``smtplib`` client, connected through ``open_smtp``'s
pinned connect, to a scripted server on a socket pair that stops answering at
a chosen command. No real DNS (neither the SSRF chokepoint's lookup nor
smtplib's ``getfqdn`` for EHLO) and no real SMTP server.
"""
from __future__ import annotations

import asyncio
import functools
import socket
import threading
from unittest.mock import MagicMock, patch

import pytest

import config
from security import smtp_outbound
from security.smtp_outbound import SMTPCancelScope, SMTPSendCancelled
from tests.conftest import patch_ssrf_dns

PUBLIC = "93.184.216.34"
HOST = "smtp.t68y7.example.test"
USER = "relay@t68y7.example.test"
PASSWORD = "t68y7-relay-" + "value"
RECIPIENT = "ops@t68y7.example.test"
SENDER = "ecm@t68y7.example.test"
# Well under the 10 s / 30 s socket timeouts the worker used to run to.
PROMPT = 3.0


class _StallingServer:
    """One end of a socket pair: speaks SMTP, then stops answering at ``stall_on``."""

    def __init__(self, stall_on: str | None):
        self.client_end, self._server_end = socket.socketpair()
        self._stall_on = stall_on
        self.commands: list[str] = []
        self.stalled = threading.Event()
        self.client_gone = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        stream = self._server_end.makefile("rwb")
        try:
            stream.write(b"220 stalling ready\r\n")
            stream.flush()
            for line in stream:
                verb = line.decode(errors="replace").split(" ", 1)[0].strip().upper()
                self.commands.append(verb)
                if verb == self._stall_on:
                    self.stalled.set()
                    stream.read()  # no answer; returns when the client goes away
                    break
                if verb == "EHLO":
                    stream.write(b"250-stalling\r\n250 AUTH PLAIN\r\n")
                elif verb == "AUTH":
                    stream.write(b"235 ok\r\n")
                elif verb == "DATA":
                    stream.write(b"354 go ahead\r\n")
                    stream.flush()
                    for body in stream:
                        if body in (b".\r\n", b".\n"):
                            break
                    stream.write(b"250 queued\r\n")
                elif verb == "QUIT":
                    stream.write(b"221 bye\r\n")
                    stream.flush()
                    break
                else:
                    stream.write(b"250 ok\r\n")
                stream.flush()
        except OSError:
            pass
        finally:
            self.client_gone.set()
            self._server_end.close()

    def close(self):
        self.client_end.close()
        self._thread.join(timeout=5)


@pytest.fixture
def stalling(monkeypatch):
    """Route smtplib's connect to a stalling server, under a public DNS answer."""
    servers: list[_StallingServer] = []

    def start(stall_on: str | None) -> _StallingServer:
        server = _StallingServer(stall_on)
        servers.append(server)

        def create_connection(address, timeout=None, source_address=None):
            # As the real one does: without it a worker that is never stopped
            # would block forever instead of running to the socket timeout.
            server.client_end.settimeout(timeout)
            return server.client_end

        monkeypatch.setattr("smtplib.socket.create_connection", create_connection)
        return server

    # smtplib.SMTP() given no local_hostname names itself in EHLO with
    # socket.getfqdn(), a real lookup: where the host's own name is not in
    # /etc/hosts and DNS is unreachable (Alpine under `docker run --network
    # none`), musl waits out its 5 s resolver timeout, and the send never
    # reached the stall in the 5 s the tests allow. open_smtp now passes its
    # own name (bead ytst7), so these tests rely on that; the lookups are
    # recorded, and answer at once, so a regression fails here, by name,
    # instead of stalling (bead bfj0o).
    lookups: list[str] = []

    def record(name, answer):
        def call(*args, **kwargs):
            lookups.append(name)
            return answer
        return call

    monkeypatch.setattr("smtplib.socket.getfqdn", record("getfqdn", "client.t68y7.example.test"))
    monkeypatch.setattr("smtplib.socket.gethostbyname", record("gethostbyname", "127.0.0.1"))

    with patch_ssrf_dns(PUBLIC):
        yield start
    for server in servers:
        server.close()
    assert lookups == [], "smtplib looked up its own name: %s" % lookups


@pytest.fixture
def worker_finished(monkeypatch):
    """Set once an SMTP worker (a function handed an SMTPCancelScope) returns."""
    finished = threading.Event()
    real = asyncio.to_thread

    async def to_thread(func, *args, **kwargs):
        if not (args and isinstance(args[0], SMTPCancelScope)):
            return await real(func, *args, **kwargs)

        def run(*inner_args, **inner_kwargs):
            try:
                return func(*inner_args, **inner_kwargs)
            finally:
                finished.set()

        return await real(run, *args, **kwargs)

    monkeypatch.setattr(smtp_outbound.asyncio, "to_thread", to_thread)
    return finished


def _smtp_config() -> dict:
    return {
        "smtp_host": HOST, "smtp_port": 587, "from_email": SENDER, "from_name": "ECM",
        "use_tls": False, "use_ssl": False, "smtp_user": USER, "smtp_password": PASSWORD,
    }


def _stored_settings() -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        smtp_host=HOST, smtp_port=587, smtp_from_email=SENDER,
        smtp_user=USER, smtp_password=PASSWORD, smtp_use_tls=False,
    )


def _send(path: str):
    """A coroutine factory for one SMTP send path, and the patches it needs."""
    if path.startswith("alert"):
        from alert_methods import AlertMessage
        from alert_methods_smtp import SMTPMethod

        method = SMTPMethod(1, "Ops", {"to_emails": [RECIPIENT]})
        message = AlertMessage(title="t", message="m", notification_type="info")
        calls = {
            "alert_send": lambda: method.send(message),
            "alert_digest": lambda: method.send_digest([message, message]),
            "alert_test": method.test_connection,
        }
        return calls[path], [patch.object(SMTPMethod, "_get_smtp_config", return_value=_smtp_config())]
    if path == "settings_test":
        from routers import settings as settings_router

        request = settings_router.SMTPTestRequest(
            smtp_host=HOST, smtp_port=587, smtp_user=USER, smtp_password=PASSWORD,
            smtp_from_email=SENDER, to_email=RECIPIENT, smtp_use_tls=False,
        )
        return (
            lambda: settings_router.test_smtp_connection(request),
            [patch.object(settings_router, "get_settings", return_value=_stored_settings())],
        )
    if path == "m3u_digest":
        from tasks.m3u_digest import M3UDigestTask

        task = M3UDigestTask.__new__(M3UDigestTask)
        task.task_id = "m3u_digest"
        return (
            lambda: task._send_custom_email_with_config(
                _smtp_config(), [RECIPIENT], "subject", "<p>x</p>", "x",
            ),
            [],
        )
    if path == "password_reset":
        from auth import routes

        # As forgot_password calls it: three arguments, and the sender picks
        # up the worker's scope (current_smtp_scope).
        def send(_scope):
            return routes.send_password_reset_email(RECIPIENT, "token", "https://ecm.example.test")

        return (
            functools.partial(smtp_outbound.run_smtp_in_thread, send),
            [patch.object(routes, "get_settings", return_value=_stored_settings())],
        )
    raise AssertionError(path)


PATHS = ["alert_send", "alert_digest", "alert_test", "settings_test", "m3u_digest", "password_reset"]


def _task_state(task: asyncio.Task) -> str:
    """How a send task stands, for a failure message: running, or how it ended."""
    if not task.done():
        return "the send is still running"
    if task.cancelled():
        return "the send was cancelled"
    error = task.exception()
    if error is not None:
        return f"the send failed first: {error!r}"
    return f"the send returned {task.result()!r} without stalling"


async def _cancel_while_stalled(path: str, server: _StallingServer) -> None:
    factory, patches = _send(path)
    for p in patches:
        p.start()
    try:
        task = asyncio.create_task(factory())
        stalled = await asyncio.to_thread(server.stalled.wait, 5)
        if not stalled:
            # Report what the send did instead: an exception it raised before
            # the stall would otherwise go unseen.
            state = _task_state(task)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pytest.fail(
                f"the send never reached the stall ({state}); "
                f"server saw commands {server.commands}"
            )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_cancelling_a_send_blocked_in_login_stops_its_worker_promptly(
    path, stalling, worker_finished,
):
    server = stalling("AUTH")

    await _cancel_while_stalled(path, server)

    finished = await asyncio.to_thread(worker_finished.wait, PROMPT)
    assert finished, "the SMTP worker thread kept running after the send was cancelled"
    client_gone = await asyncio.to_thread(server.client_gone.wait, PROMPT)
    assert client_gone
    assert "MAIL" not in server.commands and "DATA" not in server.commands


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["alert_send", "settings_test", "m3u_digest"])
async def test_cancelling_a_send_blocked_in_mail_from_delivers_nothing(
    path, stalling, worker_finished,
):
    server = stalling("MAIL")

    await _cancel_while_stalled(path, server)

    finished = await asyncio.to_thread(worker_finished.wait, PROMPT)
    assert finished
    assert "DATA" not in server.commands and "RCPT" not in server.commands


@pytest.mark.asyncio
async def test_an_uncancelled_send_still_delivers(stalling):
    server = stalling(None)
    factory, patches = _send("alert_send")
    for p in patches:
        p.start()
    try:
        sent = await factory()
        assert sent is True
    finally:
        for p in patches:
            p.stop()
    assert {"EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"} <= set(server.commands)


# --- the scope ----------------------------------------------------------------

def test_no_step_starts_after_a_cancellation():
    scope = SMTPCancelScope()
    scope.checkpoint()
    scope.cancel()

    with pytest.raises(SMTPSendCancelled):
        scope.checkpoint()


def test_a_connection_that_opens_after_the_cancellation_is_closed_unused():
    """A cancellation during the connect takes effect when it returns."""
    scope = SMTPCancelScope()
    scope.cancel()
    server = MagicMock()

    with pytest.raises(SMTPSendCancelled):
        scope.attach(server)

    assert server.quit.called or server.close.called
    server.sendmail.assert_not_called()
    server.login.assert_not_called()


def test_cancel_shuts_the_socket_down_without_closing_it():
    """Blocked I/O on the socket fails at once; the worker still owns the close."""
    scope = SMTPCancelScope()
    client, peer = socket.socketpair()
    try:
        server = MagicMock()
        server.sock = client
        scope.attach(server)

        scope.cancel()

        assert peer.recv(16) == b""  # the peer sees the connection end
        assert client.fileno() != -1  # not closed under the worker
    finally:
        client.close()
        peer.close()


def test_cancel_before_any_connection_is_harmless():
    scope = SMTPCancelScope()
    scope.cancel()
    assert scope.cancelled


@pytest.mark.asyncio
async def test_run_smtp_in_thread_returns_the_worker_result_and_exposes_its_scope():
    def work(scope):
        return smtp_outbound.current_smtp_scope() is scope and not scope.cancelled

    result = await smtp_outbound.run_smtp_in_thread(work)
    assert result is True
    assert smtp_outbound.current_smtp_scope() is None
