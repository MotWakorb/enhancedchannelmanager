"""The Dropbox adapter goes through the SSRF chokepoint (bead nponj).

Before: the adapter called the ``dropbox`` SDK, which opens its own
connections through a ``requests`` session, so the outbound guard exempted it
and the provider stayed unsupported (bead jg3qf). Now every request goes
through ``security.stream_outbound.SSRFPinnedTransport`` (one lookup, every
record checked under the live mode, then a connection to the checked address
with the host name kept for TLS and ``Host:``). Every URL must be ``https`` on
``api.dropboxapi.com``, ``content.dropboxapi.com`` or ``api.dropbox.com`` on
the default port before any lookup, and redirects are not followed. So a
poisoned resolver cannot send the refresh token, the app secret or the bearer
token to a metadata or LAN address.

No real network: the resolver and the socket layer are stubbed
(``tests/_outbound_pin_harness.py``).
"""
from __future__ import annotations

import json
import logging
import socket
from urllib.parse import urlsplit

import pytest

from cloud_storage import dropbox_adapter
from cloud_storage.dropbox_adapter import DropboxAdapter
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)

DROPBOX_IP = "162.125.6.18"
METADATA = "169.254.169.254"
REFUSED = (
    "The Dropbox endpoint is refused by the outbound address policy; "
    "the ECM log has the reason"
)
UNRESOLVED = (
    "The Dropbox endpoint could not be resolved, so no connection was made; "
    "check the address and DNS"
)
CREDS = {
    "refresh_token": "synthetic-refresh-token",
    "app_key": "synthetic-app-key",
    "app_secret": "synthetic-app-secret",
}
BODY = json.dumps({
    "access_token": "synthetic-issued-token",
    "name": {"display_name": "Synthetic Owner"},
    "email": "owner@example.invalid",
    "entries": [{".tag": "file", "name": "a.zip"}],
    "has_more": False,
    "cursor": "c",
})


def _adapter(**creds):
    return DropboxAdapter(creds or dict(CREDS))


def _artifact(tmp_path):
    path = tmp_path / "a.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 32)
    return path


@pytest.mark.asyncio
async def test_upload_connects_to_the_checked_address_with_the_host_preserved(
    monkeypatch, mode, sockets, tmp_path,
):
    resolver = install_resolver(monkeypatch, [DROPBOX_IP])
    sockets.body["value"] = BODY

    result = await _adapter().upload(_artifact(tmp_path), "backups/a.zip")

    assert result.success is True, result.error
    assert resolver.lookups == ["api.dropboxapi.com", "content.dropboxapi.com"]
    assert [r.url.host for r in sockets.requests] == [DROPBOX_IP, DROPBOX_IP]
    assert [r.headers["Host"] for r in sockets.requests] == [
        "api.dropboxapi.com", "content.dropboxapi.com",
    ]
    assert [r.extensions["sni_hostname"] for r in sockets.requests] == [
        "api.dropboxapi.com", "content.dropboxapi.com",
    ]
    # TLS is always verified: the adapter never builds an unverified socket layer.
    assert all(kwargs.get("verify", True) is True for kwargs in sockets.built)


@pytest.mark.asyncio
async def test_the_insecure_flag_does_not_turn_off_tls_verification(
    monkeypatch, mode, sockets,
):
    install_resolver(monkeypatch, [DROPBOX_IP])
    sockets.body["value"] = BODY

    result = await _adapter(access_token="synthetic-token", insecure=True).test_connection()

    assert result.success is True, result.message
    assert sockets.built and all(kwargs.get("verify", True) is True for kwargs in sockets.built)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["upload", "test_connection", "delete", "list_files"])
@pytest.mark.parametrize("mode_value", ["lan_friendly", "public_only"])
async def test_a_poisoned_lookup_is_refused_before_any_socket(
    monkeypatch, mode, sockets, tmp_path, caplog, operation, mode_value,
):
    mode.value = mode_value
    install_resolver(monkeypatch, [METADATA])
    adapter = _adapter()

    with caplog.at_level(logging.DEBUG):
        if operation == "upload":
            result = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
            assert result.success is False
            assert result.error == REFUSED
        elif operation == "test_connection":
            result = await adapter.test_connection()
            assert result.success is False
            assert result.message == REFUSED
        elif operation == "delete":
            deleted = await adapter.delete("backups/a.zip")
            assert deleted is False
        else:
            listed = await adapter.list_files("backups")
            assert listed == []

    assert sockets.requests == []
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "refused by the outbound address policy" in logged
    for secret in CREDS.values():
        assert secret not in logged


@pytest.mark.asyncio
async def test_a_lan_answer_is_refused_under_public_only(monkeypatch, mode, sockets):
    mode.value = "public_only"
    install_resolver(monkeypatch, ["10.0.0.5"])
    result = await _adapter(access_token="synthetic-token").test_connection()
    assert result.message == REFUSED
    assert sockets.requests == []


@pytest.mark.asyncio
async def test_a_failed_lookup_says_so(monkeypatch, mode, sockets):
    install_resolver(monkeypatch, socket.gaierror(socket.EAI_NONAME, "no such name"))
    result = await _adapter().test_connection()
    assert result.message == UNRESOLVED
    assert sockets.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["upload", "test_connection", "list_files"])
async def test_a_redirect_is_not_followed(monkeypatch, mode, sockets, tmp_path, operation):
    install_resolver(monkeypatch, [DROPBOX_IP])
    sockets.body.update(status=302, headers={"Location": f"http://{METADATA}/latest/meta-data/"})
    adapter = _adapter(access_token="synthetic-token")

    if operation == "upload":
        result = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
        assert result.success is False
    elif operation == "test_connection":
        result = await adapter.test_connection()
        assert result.success is False
    else:
        listed = await adapter.list_files("backups")
        assert listed == []

    assert len(sockets.requests) == 1
    assert all(urlsplit(str(r.url)).hostname != METADATA for r in sockets.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,value", [
    ("API_BASE", "https://api.dropboxapi.com.attacker.example/2"),
    ("API_BASE", "http://api.dropboxapi.com/2"),
    ("API_BASE", "https://api.dropboxapi.com:8443/2"),
    ("API_BASE", "https://user@api.dropboxapi.com/2"),
    ("CONTENT_BASE", "https://notify.dropboxapi.com/2"),
    ("TOKEN_URL", "https://login.attacker.example/oauth2/token"),
])
async def test_only_the_fixed_dropbox_hosts_are_reached(
    monkeypatch, mode, sockets, tmp_path, attribute, value,
):
    """A URL off the three fixed https hosts is refused before any lookup."""
    resolver = install_resolver(monkeypatch, [DROPBOX_IP])
    sockets.body["value"] = BODY
    monkeypatch.setattr(dropbox_adapter, attribute, value)
    adapter = _adapter()

    uploaded = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
    tested = await adapter.test_connection()

    refused = [uploaded.error, tested.message]
    assert REFUSED in refused
    host = urlsplit(value).hostname
    assert host not in resolver.lookups or host in dropbox_adapter._ALLOWED_HOSTS
    assert all(urlsplit(str(r.url)).port in (None, 443) for r in sockets.requests)
    assert all(r.url.scheme == "https" for r in sockets.requests)
    assert all(r.headers["Host"] in dropbox_adapter._ALLOWED_HOSTS for r in sockets.requests)


def test_the_allowed_hosts_are_exactly_the_three_dropbox_api_hosts():
    assert dropbox_adapter._ALLOWED_HOSTS == frozenset({
        "api.dropboxapi.com", "content.dropboxapi.com", "api.dropbox.com",
    })
    for url in (dropbox_adapter.API_BASE, dropbox_adapter.CONTENT_BASE, dropbox_adapter.TOKEN_URL):
        assert urlsplit(url).scheme == "https"
        assert urlsplit(url).hostname in dropbox_adapter._ALLOWED_HOSTS


@pytest.mark.parametrize("url", [
    "https://api.dropboxapi.com/2/files/upload",
    "https://content.dropboxapi.com/2/files/upload",
    "https://api.dropbox.com/oauth2/token",
    "https://API.DROPBOXAPI.COM/2/x",
])
def test_checked_url_accepts_the_fixed_hosts(url):
    assert dropbox_adapter._checked_url(url) == url


@pytest.mark.parametrize("url", [
    "http://api.dropboxapi.com/2/x",
    "https://api.dropboxapi.com:444/2/x",
    "https://api.dropboxapi.com:notaport/2/x",
    "https://u:p@api.dropboxapi.com/2/x",
    "https://www.dropbox.com/2/x",
    "https://169.254.169.254/latest/meta-data/",
    "https:///2/x",
])
def test_checked_url_refuses_anything_else(url):
    from cloud_storage.upload_security import SSRFError

    with pytest.raises(SSRFError):
        dropbox_adapter._checked_url(url)
