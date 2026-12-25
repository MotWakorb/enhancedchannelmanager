"""The SMTP host meets the outbound address policy (bead nnqqz).

Every other operator-configured destination went through ``security.ssrf``;
the SMTP host did not, so it could point at the cloud metadata address,
loopback or the LAN in any mode. Now:

* ``security.ssrf.validate_outbound_host`` applies the same policy to a host
  and port: the always-on denylist in every mode, the LAN band only under
  ``lan_friendly``;
* ``security.smtp_outbound.open_smtp`` checks before any socket and connects
  ``smtplib`` to the checked address, with the host name kept for TLS (SNI and
  the certificate check), for STARTTLS and for implicit TLS;
* the save, test-smtp, every send path and the settings restore refuse with
  fixed text that names no host or address;
* tightening the mode to public_only is refused while the SMTP server is on
  the LAN, as for Dispatcharr and the media servers (bead 8mpbh).

No real DNS (``security.ssrf._resolve`` is patched) and no real SMTP server:
the pinning tests drive a real ``smtplib`` client over a local socket pair.
"""
from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
from unittest.mock import MagicMock, patch

import pytest

import config
from security import smtp_outbound, ssrf
from tests.conftest import patch_ssrf_dns
from tests.routers.test_ivxuv_secret_destination_change import (
    _post,
    _store,
    real_settings,  # noqa: F401 - fixture
)

LAN = "192.168.1.25"
PUBLIC = "93.184.216.34"
METADATA = "169.254.169.254"
LOOPBACK = "127.0.0.1"
HOST = "mail.example.test"

FIXED_REFUSAL = "The SMTP host is refused by the outbound address policy; the ECM log has the reason."


def _assert_names_no_address(text: str) -> None:
    for value in (LAN, METADATA, LOOPBACK, HOST):
        assert value not in text


# ---------------------------------------------------------------------------
# security.ssrf.validate_outbound_host: the policy
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", list(ssrf.SSRFMode), ids=lambda m: m.value)
@pytest.mark.parametrize("address", [METADATA, "0.0.0.0", "fe80::1", "100.100.100.200"])
def test_the_always_on_denylist_is_refused_in_every_mode(mode, address):
    with pytest.raises(ssrf.SSRFError):
        ssrf.validate_outbound_host(address, 25, mode)


@pytest.mark.parametrize("mode", list(ssrf.SSRFMode), ids=lambda m: m.value)
def test_a_name_resolving_to_metadata_is_refused_in_every_mode(mode):
    with patch_ssrf_dns(PUBLIC, METADATA), pytest.raises(ssrf.SSRFError):
        ssrf.validate_outbound_host(HOST, 587, mode)


@pytest.mark.parametrize("address", [LAN, LOOPBACK, "::1", "[::1]", "10.0.0.2"])
def test_lan_and_loopback_are_refused_under_public_only(address):
    with pytest.raises(ssrf.SSRFError):
        ssrf.validate_outbound_host(address, 25, ssrf.SSRFMode.PUBLIC_ONLY)


@pytest.mark.parametrize("address,ip", [
    (LAN, LAN), (LOOPBACK, LOOPBACK), ("[::1]", "::1"), ("10.0.0.2", "10.0.0.2"),
])
def test_lan_and_loopback_are_allowed_under_lan_friendly(address, ip):
    target = ssrf.validate_outbound_host(address, 25, ssrf.SSRFMode.LAN_FRIENDLY)
    assert target.ip == ipaddress.ip_address(ip)


@pytest.mark.parametrize("mode", list(ssrf.SSRFMode), ids=lambda m: m.value)
def test_a_public_host_is_allowed_and_pinned_to_its_checked_address(mode):
    with patch_ssrf_dns(PUBLIC):
        target = ssrf.validate_outbound_host(HOST, 465, mode)
    assert (target.hostname, target.port, target.ip) == (HOST, 465, ipaddress.ip_address(PUBLIC))


def test_a_name_that_does_not_resolve_is_refused_at_connect_time():
    with pytest.raises(ssrf.DNSResolutionError):
        ssrf.validate_outbound_host("unknown.invalid", 25, ssrf.SSRFMode.LAN_FRIENDLY)


@pytest.mark.parametrize("host", [
    "mail.example.test:25", "mail.example.test/x", "user@mail.example.test",
    " mail.example.test", "mail example", "[mail.example.test]", "[]", "fe80::1%eth0",
])
def test_a_host_that_is_not_a_host_name_or_address_is_refused_by_name(host):
    with pytest.raises(ssrf.InvalidOutboundHostError):
        ssrf.validate_outbound_host(host, 25, ssrf.SSRFMode.LAN_FRIENDLY)


@pytest.mark.parametrize("port", [0, 65536, -1, True, "25"])
def test_a_port_that_is_not_a_tcp_port_is_refused(port):
    with pytest.raises(ssrf.InvalidOutboundPortError):
        ssrf.validate_outbound_host(PUBLIC, port, ssrf.SSRFMode.LAN_FRIENDLY)


# ---------------------------------------------------------------------------
# open_smtp: refused before any socket; pinned when allowed
# ---------------------------------------------------------------------------

@pytest.fixture
def public_only(monkeypatch):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: ssrf.SSRFMode.PUBLIC_ONLY)


@pytest.fixture
def lan_friendly(monkeypatch):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: ssrf.SSRFMode.LAN_FRIENDLY)


@pytest.mark.parametrize("use_ssl", [False, True], ids=["plain", "ssl"])
@pytest.mark.parametrize("address", [METADATA, LAN, LOOPBACK])
def test_open_smtp_refuses_before_constructing_a_client(public_only, use_ssl, address):
    with patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl, \
         pytest.raises(ssrf.SSRFError):
        smtp_outbound.open_smtp(address, 25, use_ssl=use_ssl, timeout=5)
    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


def test_open_smtp_fails_closed_on_a_name_that_does_not_resolve(lan_friendly):
    with patch("smtplib.SMTP") as smtp, pytest.raises(ssrf.DNSResolutionError):
        smtp_outbound.open_smtp("unknown.invalid", 25, use_ssl=False, timeout=5)
    smtp.assert_not_called()


class _ScriptedServer:
    """One end of a socket pair that answers SMTP commands from a script."""

    def __init__(self, replies: dict[str, bytes]):
        self.client_end, self._server_end = socket.socketpair()
        self._replies = replies
        self.commands: list[str] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        stream = self._server_end.makefile("rwb")
        stream.write(b"220 scripted ready\r\n")
        stream.flush()
        for line in stream:
            verb = line.decode().split(" ", 1)[0].strip().upper()
            self.commands.append(verb)
            stream.write(self._replies.get(verb, b"250 ok\r\n"))
            stream.flush()
            if verb in ("QUIT", "STARTTLS"):
                break
        self._server_end.close()

    def close(self):
        self.client_end.close()
        self._thread.join(timeout=5)


@pytest.fixture
def scripted(monkeypatch):
    """Route smtplib's connect to a scripted server; record the address dialled."""
    servers: list[_ScriptedServer] = []
    dialled: list[tuple] = []

    def start(replies=None):
        server = _ScriptedServer(replies or {})
        servers.append(server)

        def create_connection(address, timeout=None, source_address=None):
            dialled.append(address)
            return server.client_end

        monkeypatch.setattr("smtplib.socket.create_connection", create_connection)
        return server

    # These tests drive a real smtplib client, which looks up its own EHLO
    # name unless given one. open_smtp gives one (bead ytst7), so they rely
    # on that: the lookups are recorded and answer at once, and a regression
    # fails here by name instead of waiting on the resolver (bead bfj0o).
    lookups: list[str] = []

    def record(name, answer):
        def call(*args, **kwargs):
            lookups.append(name)
            return answer
        return call

    monkeypatch.setattr("smtplib.socket.getfqdn", record("getfqdn", "client.nnqqz.example.test"))
    monkeypatch.setattr("smtplib.socket.gethostbyname", record("gethostbyname", "127.0.0.1"))

    yield start, dialled
    for server in servers:
        server.close()
    assert lookups == [], "smtplib looked up its own name: %s" % lookups


def test_open_smtp_dials_the_checked_address_and_keeps_the_name_for_starttls(lan_friendly, scripted):
    start, dialled = scripted
    server_side = start({"EHLO": b"250-scripted\r\n250 STARTTLS\r\n", "STARTTLS": b"220 go ahead\r\n"})

    presented = []

    class _Stop(Exception):
        pass

    class RecordingContext:
        def wrap_socket(self, sock, server_hostname=None, **kwargs):
            presented.append(server_hostname)
            raise _Stop()

    with patch_ssrf_dns(PUBLIC):
        client = smtp_outbound.open_smtp(HOST, 587, use_ssl=False, timeout=5)
    assert dialled == [(PUBLIC, 587)]
    with pytest.raises(_Stop):
        client.starttls(context=RecordingContext())
    # SNI and the certificate check use the name the operator typed.
    assert presented == [HOST]
    assert "STARTTLS" in server_side.commands


def test_open_smtp_ssl_dials_the_checked_address_and_presents_the_name(lan_friendly, scripted, monkeypatch):
    start, dialled = scripted
    start()
    presented = []

    class PassThroughContext:
        check_hostname = True

        def wrap_socket(self, sock, server_hostname=None, **kwargs):
            presented.append(server_hostname)
            return sock  # the scripted server speaks plain text

    monkeypatch.setattr(smtp_outbound.ssl, "create_default_context", PassThroughContext)

    with patch_ssrf_dns(PUBLIC):
        client = smtp_outbound.open_smtp(HOST, 465, use_ssl=True, timeout=5)
    client.quit()

    assert dialled == [(PUBLIC, 465)]
    assert presented == [HOST]


def test_the_pinned_context_overrides_whatever_server_name_it_is_given():
    inner = MagicMock(spec=ssl.SSLContext)
    context = smtp_outbound._HostnamePinnedContext(inner, HOST)

    context.wrap_socket("sock", server_hostname=PUBLIC)

    inner.wrap_socket.assert_called_once_with("sock", server_hostname=HOST)
    assert context.check_hostname is inner.check_hostname


# ---------------------------------------------------------------------------
# Every send path refuses with no connection
# ---------------------------------------------------------------------------

def _smtp_settings(host: str) -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        smtp_host=host, smtp_port=587, smtp_from_email="ecm@example.test",
        smtp_user="relay@example.test", smtp_password="relay-" + "value",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [METADATA, LAN])
async def test_alert_email_send_digest_and_test_connection_refuse_without_connecting(public_only, address):
    from alert_methods import AlertMessage
    from alert_methods_smtp import SMTPMethod

    method = SMTPMethod(1, "Ops", {"to_emails": ["ops@example.test"]})
    message = AlertMessage(title="t", message="m", notification_type="info")
    with patch("alert_methods_smtp.get_settings", return_value=_smtp_settings(address)), \
         patch("smtplib.SMTP") as smtp:
        assert await method.send(message) is False
        assert await method.send_digest([message, message]) is False
        ok, text = await method.test_connection()
    smtp.assert_not_called()
    assert ok is False
    assert text == FIXED_REFUSAL
    _assert_names_no_address(text)


def test_digest_email_refuses_without_connecting(public_only):
    from tasks.m3u_digest import M3UDigestTask

    task = M3UDigestTask.__new__(M3UDigestTask)
    task.task_id = "m3u_digest"
    with patch("smtplib.SMTP") as smtp:
        sent = task._send_custom_email_with_config_sync(
            {"smtp_host": LAN, "smtp_port": 587, "from_email": "ecm@example.test"},
            ["ops@example.test"], "subject", "<p>x</p>", "x",
        )
    assert sent is False
    smtp.assert_not_called()


def test_password_reset_email_refuses_without_connecting(public_only):
    from auth import routes

    with patch.object(routes, "get_settings", return_value=_smtp_settings(METADATA)), \
         patch("smtplib.SMTP") as smtp:
        sent = routes.send_password_reset_email("user@example.test", "token", "https://ecm.example.test")
    assert sent is False
    smtp.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/settings/test-smtp and POST /api/settings
# ---------------------------------------------------------------------------

def _test_body(host: str) -> dict:
    return {
        "smtp_host": host, "smtp_port": 587, "smtp_user": "relay@example.test",
        "smtp_password": "typed-" + "value", "smtp_from_email": "ecm@example.test",
        "smtp_use_tls": True, "smtp_use_ssl": False, "to_email": "to@example.test",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [METADATA, LOOPBACK, LAN])
async def test_test_smtp_refuses_with_fixed_text(real_settings, async_client, address):
    _store(ssrf_outbound_mode="public_only")

    with patch("smtplib.SMTP") as smtp:
        response = await _post(_test_body(address), path="/api/settings/test-smtp")

    assert response.status_code == 200, response.text
    assert response.json() == {"success": False, "message": FIXED_REFUSAL}
    smtp.assert_not_called()


@pytest.mark.asyncio
async def test_test_smtp_reports_a_name_that_does_not_resolve(real_settings, async_client):
    with patch("smtplib.SMTP") as smtp:
        response = await _post(_test_body("unknown.invalid"), path="/api/settings/test-smtp")

    assert response.json()["success"] is False
    assert response.json()["message"] == (
        "The SMTP host could not be resolved, so no connection was made; check the address and DNS."
    )
    smtp.assert_not_called()


@pytest.mark.asyncio
async def test_test_smtp_connects_a_public_host_at_its_checked_address(real_settings, async_client):
    server = MagicMock()
    with patch_ssrf_dns(PUBLIC), patch("smtplib.SMTP", return_value=server) as smtp:
        response = await _post(_test_body(HOST), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    smtp.assert_called_once_with(
        PUBLIC, 587, timeout=10, local_hostname=smtp_outbound.FALLBACK_EHLO_NAME,
    )
    assert server._host == HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,address", [
    ("lan_friendly", METADATA), ("public_only", METADATA),
    ("public_only", LAN), ("public_only", LOOPBACK),
])
async def test_the_save_refuses_a_denied_smtp_host_and_writes_nothing(real_settings, mode, address):
    _store(ssrf_outbound_mode=mode)
    before = config.CONFIG_FILE.read_bytes()

    response = await _post({"smtp_host": address})

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == FIXED_REFUSAL
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [LAN, LOOPBACK, "unknown.invalid"])
async def test_the_save_stores_a_lan_host_under_lan_friendly_and_an_unresolved_name(real_settings, address):
    _store(ssrf_outbound_mode="lan_friendly")

    response = await _post({"smtp_host": address})

    assert response.status_code == 200, response.text
    assert config.get_settings().smtp_host == address


@pytest.mark.asyncio
async def test_the_save_does_not_recheck_an_unchanged_smtp_host(real_settings):
    _store(ssrf_outbound_mode="public_only", smtp_host=LAN)

    response = await _post({"smtp_host": LAN, "theme": "light"})

    assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# Settings restore: a refused SMTP host keeps the live host and password
# ---------------------------------------------------------------------------

def _restore(stored: dict, archived: dict):
    from routers.settings import check_restored_outbound_settings

    restored = {**stored, **archived}
    refused, notes = check_restored_outbound_settings(stored, restored, archived)
    return restored, refused, notes


@pytest.mark.parametrize("mode,address", [
    ("lan_friendly", METADATA), ("public_only", LAN), ("public_only", LOOPBACK),
])
def test_restore_keeps_the_live_smtp_host_and_password_for_a_refused_host(mode, address):
    stored = {
        "ssrf_outbound_mode": mode, "smtp_host": "mail.live.test",
        "smtp_password": "live-" + "value",
    }
    archived = {"smtp_host": address, "smtp_password": "archived-" + "value"}

    restored, refused, notes = _restore(stored, archived)

    assert refused == ["smtp_host"]
    assert restored["smtp_host"] == "mail.live.test"
    assert restored["smtp_password"] == "live-" + "value"
    assert notes == [
        "This backup's SMTP host was not restored: the address is refused by the outbound "
        "address policy; the ECM log has the reason. The restore kept the current SMTP host "
        "and did not take the backup's SMTP password. Check the address under Settings."
    ]
    _assert_names_no_address(notes[0])


@pytest.mark.parametrize("address", [LAN, "unknown.invalid"])
def test_restore_takes_an_allowed_or_unresolved_smtp_host(address):
    stored = {"ssrf_outbound_mode": "lan_friendly", "smtp_host": "mail.live.test"}

    restored, refused, notes = _restore(stored, {"smtp_host": address})

    assert (refused, notes) == ([], [])
    assert restored["smtp_host"] == address


def test_zip_restore_keeps_the_live_smtp_host_and_password_for_a_metadata_host(tmp_path, monkeypatch):
    """End to end through the legacy ZIP restore, the real settings file and cache."""
    from tests.routers.test_vbbhy_restore_secret_destination import (
        STORED_SECRET,
        _live_fields,
        _zip_restore,
    )

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "mcp" / "api-key")
    (tmp_path / "mcp").mkdir(mode=0o700)
    config.clear_settings_cache()
    try:
        restored, notices = _zip_restore(
            tmp_path, _live_fields("smtp_host", "smtp_password", "mail.stored.test"),
            update={"smtp_host": METADATA, "smtp_password": "archived-" + "value"},
        )
    finally:
        config.clear_settings_cache()

    assert restored["smtp_host"] == "mail.stored.test"
    assert restored["smtp_password"] == STORED_SECRET
    assert any(
        note.startswith("This backup's SMTP host was not restored: the address is refused")
        for note in notices
    ), notices


def test_restore_refuses_an_smtp_host_that_is_not_text():
    stored = {"ssrf_outbound_mode": "lan_friendly", "smtp_host": "mail.live.test"}

    restored, refused, _ = _restore(stored, {"smtp_host": 12345})

    assert refused == ["smtp_host"]
    assert restored["smtp_host"] == "mail.live.test"


# ---------------------------------------------------------------------------
# PATCH /api/settings/security: the SMTP server joins the lockout check
# ---------------------------------------------------------------------------

async def _patch_mode(async_client, settings, mode):
    saved = []
    with patch("routers.settings.get_settings", return_value=settings), \
         patch("routers.settings.save_settings", side_effect=saved.append), \
         patch("routers.settings.clear_settings_cache"):
        response = await async_client.patch(
            "/api/settings/security", json={"ssrf_outbound_mode": mode},
        )
    return response, saved


def _mode_settings(smtp_host: str, from_email: str = "ecm@example.test") -> config.DispatcharrSettings:
    return config.DispatcharrSettings(
        url=f"http://{PUBLIC}:9191", ssrf_outbound_mode="lan_friendly",
        smtp_host=smtp_host, smtp_from_email=from_email,
    )


@pytest.mark.asyncio
async def test_tightening_is_refused_while_the_smtp_server_is_on_the_lan(async_client):
    response, saved = await _patch_mode(async_client, _mode_settings(LAN), "public_only")

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Public internet only would block ECM from reaching the SMTP server: its saved "
        "address is on your local network. Change that address first."
    )
    assert saved == []
    assert LAN not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("settings_kwargs", [
    {"smtp_host": PUBLIC},
    {"smtp_host": LAN, "from_email": ""},  # email not configured: no connections
    {"smtp_host": "unknown.invalid"},      # unknown now: the send checks later
], ids=["public", "unconfigured", "unresolved"])
async def test_tightening_is_allowed_when_the_smtp_server_would_not_be_cut_off(async_client, settings_kwargs):
    response, saved = await _patch_mode(async_client, _mode_settings(**settings_kwargs), "public_only")

    assert response.status_code == 200, response.text
    assert len(saved) == 1
