"""The OneDrive adapter goes through the SSRF chokepoint (bead 73dgw).

Before: it built plain ``httpx.AsyncClient`` objects, so ``graph.microsoft.com``
and ``login.microsoftonline.com`` were resolved and connected to by httpx with
no check, and ``tests/test_ssrf_chokepoint_guard.py`` exempted the module. Its
hosts are fixed Microsoft names, so the exemption was not an operator-supplied
SSRF hole, but a poisoned resolver could still send the client credentials and
the bearer token to ``169.254.169.254`` or a LAN address.

Now every request goes through ``security.stream_outbound.SSRFPinnedTransport``
(one lookup, every record checked under the live mode, then a connection to the
checked address), every URL must be ``https`` on one of the two fixed hosts
before any lookup, and redirects are not followed. The adapter downloads
nothing: ``webUrl`` from an upload is stored for display and never fetched.

No real network: the resolver and the socket layer are stubbed
(``tests/_outbound_pin_harness.py``).
"""
from __future__ import annotations

import json
import socket
from urllib.parse import urlsplit

import pytest

from cloud_storage import onedrive_adapter
from cloud_storage.onedrive_adapter import OneDriveAdapter
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)

MS_IP = "20.190.151.68"
METADATA = "169.254.169.254"
REFUSED = (
    "The OneDrive endpoint is refused by the outbound address policy; "
    "the ECM log has the reason"
)
UNRESOLVED = (
    "The OneDrive endpoint could not be resolved, so no connection was made; "
    "check the address and DNS"
)
GRAPH_BODY = json.dumps({
    "access_token": "synthetic-graph-token",
    "name": "Backups",
    "webUrl": "https://contoso-my.sharepoint.com/personal/x/backups/a.zip",
    "value": [{"name": "a.zip"}],
})


def _adapter(token=None):
    adapter = OneDriveAdapter({
        "client_id": "cid", "client_secret": "synthetic-client-secret",
        "tenant_id": "contoso.onmicrosoft.com", "drive_id": "b!synthetic-drive",
        "folder_path": "/ecm",
    })
    adapter._token = token
    return adapter


def _artifact(tmp_path):
    path = tmp_path / "a.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 32)
    return path


@pytest.mark.asyncio
async def test_upload_connects_to_the_checked_address_with_the_host_preserved(
    monkeypatch, mode, sockets, tmp_path,
):
    resolver = install_resolver(monkeypatch, [MS_IP])
    sockets.body["value"] = GRAPH_BODY

    result = await _adapter().upload(_artifact(tmp_path), "backups/a.zip")

    assert result.success is True, result.error
    assert resolver.lookups == ["login.microsoftonline.com", "graph.microsoft.com"]
    assert [r.url.host for r in sockets.requests] == [MS_IP, MS_IP]
    assert [r.headers["Host"] for r in sockets.requests] == [
        "login.microsoftonline.com", "graph.microsoft.com",
    ]
    assert [r.extensions["sni_hostname"] for r in sockets.requests] == [
        "login.microsoftonline.com", "graph.microsoft.com",
    ]
    # The returned webUrl is stored, never fetched.
    assert len(sockets.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["upload", "test_connection"])
@pytest.mark.parametrize("mode_value", ["lan_friendly", "public_only"])
async def test_a_poisoned_lookup_is_refused_before_any_socket(
    monkeypatch, mode, sockets, tmp_path, operation, mode_value,
):
    mode.value = mode_value
    install_resolver(monkeypatch, [METADATA])
    adapter = _adapter()

    if operation == "upload":
        result = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
        text = result.error
    else:
        result = await adapter.test_connection()
        text = result.message

    assert result.success is False
    assert text == REFUSED
    assert sockets.requests == []


@pytest.mark.asyncio
async def test_a_lan_answer_is_refused_under_public_only(monkeypatch, mode, sockets):
    mode.value = "public_only"
    install_resolver(monkeypatch, ["10.0.0.5"])
    result = await _adapter().test_connection()
    assert result.message == REFUSED
    assert sockets.requests == []


@pytest.mark.asyncio
async def test_a_failed_lookup_says_so(monkeypatch, mode, sockets):
    install_resolver(monkeypatch, socket.gaierror(socket.EAI_NONAME, "no such name"))
    result = await _adapter().test_connection()
    assert result.message == UNRESOLVED
    assert sockets.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "list_files"])
async def test_delete_and_list_are_refused_before_any_socket(
    monkeypatch, mode, sockets, operation,
):
    install_resolver(monkeypatch, [METADATA])
    adapter = _adapter(token="synthetic-graph-token")
    if operation == "delete":
        deleted = await adapter.delete("backups/a.zip")
        assert deleted is False
    else:
        listed = await adapter.list_files()
        assert listed == []
    assert sockets.requests == []


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed(monkeypatch, mode, sockets, tmp_path):
    install_resolver(monkeypatch, [MS_IP])
    sockets.body.update(status=302, headers={"Location": f"http://{METADATA}/latest/meta-data/"})

    result = await _adapter(token="synthetic-graph-token").upload(
        _artifact(tmp_path), "backups/a.zip",
    )

    assert result.success is False
    assert len(sockets.requests) == 1
    assert all(urlsplit(str(r.url)).hostname != METADATA for r in sockets.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,value", [
    ("GRAPH_BASE", "https://graph.microsoft.com.attacker.example/v1.0"),
    ("GRAPH_BASE", "http://graph.microsoft.com/v1.0"),
    ("GRAPH_BASE", "https://graph.microsoft.com:8443/v1.0"),
    ("TOKEN_URL", "https://login.attacker.example/{tenant_id}/oauth2/v2.0/token"),
])
async def test_only_the_fixed_microsoft_hosts_are_reached(
    monkeypatch, mode, sockets, tmp_path, attribute, value,
):
    """A URL off the two fixed https hosts is refused before any lookup."""
    resolver = install_resolver(monkeypatch, [MS_IP])
    sockets.body["value"] = GRAPH_BODY
    monkeypatch.setattr(onedrive_adapter, attribute, value)

    result = await _adapter().upload(_artifact(tmp_path), "backups/a.zip")

    assert result.success is False
    assert result.error == REFUSED
    host = urlsplit(value).hostname
    assert host not in resolver.lookups
    assert all(r.headers["Host"] != host for r in sockets.requests)
