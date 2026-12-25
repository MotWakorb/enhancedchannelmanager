"""Bead ytst7: ``open_smtp`` names the client in EHLO without a DNS lookup.

``smtplib.SMTP`` given no ``local_hostname`` calls ``socket.getfqdn()`` and,
when that has no dot, ``socket.gethostbyname(socket.gethostname())``. Both
are lookups: in a container whose host name is not in ``/etc/hosts`` and
whose resolver is slow or unreachable, every send waited out the resolver
timeout (5 s on musl) before EHLO.

``open_smtp`` now passes the identity itself, chosen without DNS: the host
name when it is already a fully qualified name, else the RFC 5321 address
literal of the connection's local address, else ``[127.0.0.1]``.

The connection tests drive a real ``smtplib`` client over a socket pair; the
SSRF lookup is patched, and every resolver call ``smtplib`` could make is a
tripwire.
"""
from __future__ import annotations

import socket
import threading

import pytest

from security import smtp_outbound, ssrf
from tests.conftest import patch_ssrf_dns

HOST = "mail.ytst7.example.test"
PUBLIC = "93.184.216.34"


class _ScriptedServer:
    """One end of a socket pair that answers 250 and records each line."""

    def __init__(self):
        self.client_end, self._server_end = socket.socketpair()
        self.lines: list[str] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        stream = self._server_end.makefile("rwb")
        stream.write(b"220 scripted ready\r\n")
        stream.flush()
        for line in stream:
            text = line.decode().strip()
            self.lines.append(text)
            if text.upper() == "QUIT":
                stream.write(b"221 bye\r\n")
                stream.flush()
                break
            stream.write(b"250 ok\r\n")
            stream.flush()
        self._server_end.close()

    def close(self):
        self.client_end.close()
        self._thread.join(timeout=5)


@pytest.fixture
def lookups(monkeypatch):
    """Record any resolver call smtplib could make for its EHLO name."""
    calls: list[str] = []

    def tripwire(name):
        def call(*args, **kwargs):
            calls.append(name)
            raise AssertionError("smtplib called socket.%s" % name)
        return call

    for name in ("getfqdn", "gethostbyname", "gethostbyaddr"):
        monkeypatch.setattr(socket, name, tripwire(name))
    return calls


@pytest.fixture
def scripted(monkeypatch):
    servers: list[_ScriptedServer] = []

    def start():
        server = _ScriptedServer()
        servers.append(server)
        monkeypatch.setattr(
            "smtplib.socket.create_connection",
            lambda address, timeout=None, source_address=None: server.client_end,
        )
        return server

    yield start
    for server in servers:
        server.close()


class _PlainContext:
    check_hostname = True

    def wrap_socket(self, sock, server_hostname=None, **kwargs):
        return sock  # the scripted server speaks plain text


@pytest.fixture
def lan_friendly(monkeypatch):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: ssrf.SSRFMode.LAN_FRIENDLY)


@pytest.mark.parametrize("use_ssl,port", [(False, 587), (True, 465)])
def test_open_smtp_never_looks_up_its_own_name(
    lan_friendly, scripted, lookups, monkeypatch, use_ssl, port
):
    server = scripted()
    monkeypatch.setattr(socket, "gethostname", lambda: "3f2a9c1b7d04")
    monkeypatch.setattr(smtp_outbound.ssl, "create_default_context", _PlainContext)

    with patch_ssrf_dns(PUBLIC):
        client = smtp_outbound.open_smtp(HOST, port, use_ssl=use_ssl, timeout=5)
    client.ehlo()
    client.quit()

    assert lookups == []
    # A socket pair has no IP address, so the fallback literal is used.
    assert server.lines[0] == "ehlo [127.0.0.1]"


def test_open_smtp_uses_a_fully_qualified_host_name_as_is(lan_friendly, scripted, lookups, monkeypatch):
    server = scripted()
    monkeypatch.setattr(socket, "gethostname", lambda: "ecm.home.example.test")

    with patch_ssrf_dns(PUBLIC):
        client = smtp_outbound.open_smtp(HOST, 587, use_ssl=False, timeout=5)
    client.ehlo()
    client.quit()

    assert lookups == []
    assert server.lines[0] == "ehlo ecm.home.example.test"


class _Sock:
    def __init__(self, local):
        self._local = local

    def getsockname(self):
        if isinstance(self._local, BaseException):
            raise self._local
        return self._local


@pytest.mark.parametrize("hostname,local,expected", [
    ("ecm.home.example.test", ("172.18.0.5", 40000), "ecm.home.example.test"),
    ("3f2a9c1b7d04", ("172.18.0.5", 40000), "[172.18.0.5]"),
    ("3f2a9c1b7d04", ("fd00::5", 40000, 0, 0), "[IPv6:fd00::5]"),
    ("3f2a9c1b7d04", ("fe80::1%eth0", 40000, 0, 2), "[IPv6:fe80::1]"),
    ("bad_name.example.test", ("10.0.0.7", 40000), "[10.0.0.7]"),
    ("trailing.example.", ("10.0.0.7", 40000), "[10.0.0.7]"),
    ("3f2a9c1b7d04", "", "[127.0.0.1]"),
    ("3f2a9c1b7d04", OSError("not connected"), "[127.0.0.1]"),
    ("3f2a9c1b7d04", ("not-an-address", 1), "[127.0.0.1]"),
])
def test_ehlo_name(monkeypatch, hostname, local, expected):
    monkeypatch.setattr(socket, "gethostname", lambda: hostname)
    assert smtp_outbound.ehlo_name(_Sock(local)) == expected


def test_ehlo_name_survives_an_unreadable_host_name(monkeypatch):
    def broken():
        raise OSError("no uname")

    monkeypatch.setattr(socket, "gethostname", broken)
    assert smtp_outbound.ehlo_name(_Sock(("10.0.0.7", 1))) == "[10.0.0.7]"


def test_ehlo_name_with_no_socket_is_the_fallback(monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "3f2a9c1b7d04")
    assert smtp_outbound.ehlo_name(None) == "[127.0.0.1]"
