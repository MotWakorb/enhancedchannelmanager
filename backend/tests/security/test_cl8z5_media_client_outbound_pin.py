"""The Emby, Plex and Jellyfin clients re-check the outbound policy on every request (bead cl8z5).

Before this bead the three clients used a plain ``httpx.AsyncClient``. Their
base URL was checked once, on Save or restore, by ``_sanitize_base_url``,
which lets a name that does not resolve through. httpx then resolved the name
again at connect time. A name that answered with a public address (or did not
answer) when it was saved, and answers ``169.254.169.254`` later, reached the
metadata service: DNS rebinding.

Each request now goes through ``security.stream_outbound.SSRFPinnedTransport``:
one lookup under the live ``ssrf_outbound_mode``, every record checked, and
the connection made to the checked address, with the hostname kept for TLS
SNI, certificate verification and ``Host:``.

No test does real DNS: ``security.ssrf._resolve`` is replaced by a scripted
resolver, and the socket layer (``httpx.AsyncHTTPTransport``) by a recorder,
so "no socket to the private address" is read off what the recorder saw. The
stubs live in ``tests/_outbound_pin_harness.py``, shared with bead 8mpbh.
"""
from __future__ import annotations

import asyncio
import logging
import socket
from types import SimpleNamespace

import pytest

from emby_client import EmbyClient, EmbyClientError
from jellyfin_client import JellyfinClient, JellyfinClientError
from plex_client import PlexClient, PlexClientError
from tests._outbound_pin_harness import (  # noqa: F401 -- mode, socket_guard and sockets are fixtures
    Resolver,
    install_resolver,
    mode,
    socket_guard,
    sockets,
)


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""

SECRET = "synthetic-cl8z5-key+/=7Qx"
PUBLIC_IP = "93.184.216.34"
HOST = "media.example.com"

CLIENTS = [
    pytest.param(EmbyClient, EmbyClientError, "Emby", "[]", id="emby"),
    pytest.param(PlexClient, PlexClientError, "Plex", "<MediaContainer/>", id="plex"),
    pytest.param(JellyfinClient, JellyfinClientError, "Jellyfin", "[]", id="jellyfin"),
]


def _refused(server: str) -> str:
    return (
        f"{server} server address is refused by the outbound address policy, "
        "so no connection was made."
    )


def _unresolved(server: str) -> str:
    return (
        f"{server} server address could not be resolved, so no connection was "
        "made. Check the address and DNS."
    )


def _resolver(monkeypatch, *answers) -> Resolver:
    return install_resolver(monkeypatch, *answers)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
@pytest.mark.parametrize("ssrf_mode,denied", [
    ("lan_friendly", "169.254.169.254"),
    ("public_only", "127.0.0.1"),
])
async def test_a_rebind_between_requests_is_refused_before_any_socket(
    monkeypatch, sockets, mode, client_type, error_type, server, payload, ssrf_mode, denied,
):
    mode.value = ssrf_mode
    sockets.body["value"] = payload
    _resolver(monkeypatch, [PUBLIC_IP], [denied])
    client = client_type(f"http://{HOST}:8096", SECRET)
    try:
        await client.get_sessions()
        with pytest.raises(error_type) as caught:
            await client.get_sessions()
    finally:
        await client.close()

    assert str(caught.value) == _refused(server)
    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
@pytest.mark.parametrize("errno", [socket.EAI_AGAIN, socket.EAI_NONAME], ids=["EAI_AGAIN", "EAI_NONAME"])
async def test_a_lookup_failure_at_connect_time_fails_closed(
    monkeypatch, sockets, mode, client_type, error_type, server, payload, errno,
):
    resolver = _resolver(monkeypatch, socket.gaierror(errno, "synthetic lookup failure"))
    client = client_type(f"http://{HOST}:8096", SECRET)
    try:
        with pytest.raises(error_type) as caught:
            await client.get_sessions()
    finally:
        await client.close()

    assert str(caught.value) == _unresolved(server)
    assert sockets.requests == []
    # A transient failure is retried before it is given up on; a permanent one is not.
    assert len(resolver.lookups) == (3 if errno == socket.EAI_AGAIN else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
async def test_https_connects_to_the_checked_address_and_keeps_the_hostname_for_tls(
    monkeypatch, sockets, mode, client_type, error_type, server, payload,
):
    sockets.body["value"] = payload
    _resolver(monkeypatch, [PUBLIC_IP])
    client = client_type(f"https://{HOST}:8920", SECRET)
    try:
        await client.get_sessions()
    finally:
        await client.close()

    (request,) = sockets.requests
    assert (request.url.scheme, request.url.host, request.url.port) == ("https", PUBLIC_IP, 8920)
    assert request.extensions["sni_hostname"] == HOST
    assert request.headers["Host"] == f"{HOST}:8920"
    # Certificate verification stays on, and is made against the hostname
    # (httpcore verifies against the SNI name, not the address dialled).
    assert sockets.built and all(kwargs.get("verify", True) is True for kwargs in sockets.built)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
async def test_a_mode_change_applies_to_the_next_request_of_a_live_client(
    monkeypatch, sockets, mode, client_type, error_type, server, payload,
):
    sockets.body["value"] = payload
    _resolver(monkeypatch, ["192.168.1.10"])
    client = client_type(f"http://{HOST}:8096", SECRET)
    try:
        await client.get_sessions()
        mode.value = "public_only"
        with pytest.raises(error_type) as caught:
            await client.get_sessions()
    finally:
        await client.close()

    assert str(caught.value) == _refused(server)
    assert [r.url.host for r in sockets.requests] == ["192.168.1.10"]


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
async def test_a_refusal_logs_and_raises_without_credentials(
    monkeypatch, caplog, sockets, mode, client_type, error_type, server, payload,
):
    caplog.set_level(logging.DEBUG)
    _resolver(monkeypatch, ["169.254.169.254"])
    client = client_type(f"http://url-user:url-pass@{HOST}:8096", SECRET)
    try:
        with pytest.raises(error_type) as caught:
            await client.get_sessions()
    finally:
        await client.close()

    assert sockets.requests == []
    for value in (SECRET, "url-pass"):
        assert value not in str(caught.value)
        assert value not in caplog.text
    # The server log keeps the reason for the operator (the log filter masks the address).
    assert "refused before connecting" in caplog.text
    assert f"Host '{HOST}' resolves to denied address" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
async def test_a_mixed_answer_with_one_denied_record_is_refused(
    monkeypatch, sockets, mode, client_type, error_type, server, payload,
):
    # The allowed record is not cherry-picked: one denied record refuses the request.
    _resolver(monkeypatch, [PUBLIC_IP, "169.254.169.254"])
    client = client_type(f"http://{HOST}:8096", SECRET)
    try:
        with pytest.raises(error_type) as caught:
            await client.get_sessions()
    finally:
        await client.close()

    assert str(caught.value) == _refused(server)
    assert sockets.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type,error_type,server,payload", CLIENTS)
async def test_a_redirect_to_a_denied_address_is_not_followed(
    monkeypatch, sockets, mode, client_type, error_type, server, payload,
):
    sockets.body.update(
        value=payload, status=302, headers={"Location": "http://169.254.169.254/"},
    )
    _resolver(monkeypatch, [PUBLIC_IP])
    client = client_type(f"http://{HOST}:8096", SECRET)
    try:
        await client.get_sessions()
    finally:
        await client.close()

    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_emby_logo_calls_are_pinned_too(monkeypatch, sockets, mode):
    _resolver(monkeypatch, [PUBLIC_IP], ["169.254.169.254"])
    client = EmbyClient(f"http://{HOST}:8096", SECRET)
    try:
        await client.get_livetv_channels()
        with pytest.raises(EmbyClientError) as caught:
            await client.delete_item_image("item-1", "Primary")
    finally:
        await client.close()

    assert str(caught.value) == _refused("Emby")
    assert [(r.method, r.url.host) for r in sockets.requests] == [("GET", PUBLIC_IP)]


@pytest.mark.asyncio
async def test_jellyfin_item_lookup_is_pinned_and_stays_best_effort(monkeypatch, sockets, mode):
    _resolver(monkeypatch, ["169.254.169.254"])
    client = JellyfinClient(f"http://{HOST}:8096", SECRET)
    try:
        assert await client.get_user_item("user-1", "item-1") is None
    finally:
        await client.close()

    assert sockets.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name,server", [("emby", "Emby"), ("plex", "Plex"), ("jellyfin", "Jellyfin")])
@pytest.mark.parametrize("connect_answer,expected", [
    (["169.254.169.254"], _refused),
    (socket.gaierror(socket.EAI_NONAME, "synthetic"), _unresolved),
], ids=["rebound", "unresolved"])
async def test_test_connection_reports_a_connect_time_refusal_by_server_name(
    monkeypatch, async_client, sockets, mode, name, server, connect_answer, expected,
):
    # The Save-time check sees a public answer; the connect-time lookup does not.
    _resolver(monkeypatch, [PUBLIC_IP], connect_answer)
    response = await async_client.post(
        f"/api/settings/{name}/test-connection",
        json={"base_url": f"http://{HOST}:8096", "token" if name == "plex" else "api_key": SECRET},
    )

    assert response.json() == {"ok": False, "error": expected(server)}
    assert sockets.requests == []


def test_clear_logos_failure_names_the_refusal():
    from routers.emby import _clear_logos_failure_detail
    from security.ssrf import SSRFError

    try:
        raise EmbyClientError(_refused("Emby")) from SSRFError("Destination IP 169.254.169.254 is denied")
    except EmbyClientError as exc:
        detail = _clear_logos_failure_detail(exc)

    assert detail == f"Clear Emby logos failed: {_refused('Emby')}"


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_answer,lookups,expected", [
    (["169.254.169.254"], 2, _refused),
    (socket.gaierror(socket.EAI_NONAME, "synthetic"), 2, _unresolved),
    # A transient failure is retried twice on the first delete, then the run stops.
    (socket.gaierror(socket.EAI_AGAIN, "synthetic"), 4, _unresolved),
], ids=["rebound", "unresolved", "transient"])
async def test_clear_logos_stops_at_the_first_refusal(
    monkeypatch, async_client, sockets, mode, connect_answer, lookups, expected,
):
    from unittest.mock import AsyncMock, patch

    sockets.body["value"] = (
        '{"Items": [{"Id": "a", "Name": "A"}, {"Id": "b", "Name": "B"}, '
        '{"Id": "c", "Name": "C"}]}'
    )
    resolver = _resolver(monkeypatch, [PUBLIC_IP], connect_answer)
    settings = SimpleNamespace(
        emby_enabled=True, emby_base_url=f"http://{HOST}:8096", emby_api_key=SECRET,
    )
    with patch("routers.emby.get_settings", return_value=settings), \
         patch("routers.emby.create_notification_internal", new=AsyncMock(return_value={"id": 1})), \
         patch("routers.emby.update_notification_internal", new=AsyncMock(return_value={"id": 1})) as update, \
         patch("routers.emby.delete_notifications_by_source_internal", new=AsyncMock(return_value=0)):
        response = await async_client.post(
            "/api/emby/clear-logos", json={"logo_types": ["Primary", "LogoLight"]},
        )
        job_id = response.json()["job_id"]
        for _ in range(200):
            body = (await async_client.get(f"/api/emby/clear-logos/{job_id}")).json()
            if body["status"] != "running":
                break
            await asyncio.sleep(0.01)

    detail = f"Clear Emby logos failed: {expected('Emby')}"
    assert body["status"] == "failed"
    assert body["error"] == detail
    # The listing, then the first delete; nothing after the refusal.
    assert len(resolver.lookups) == lookups
    assert [r.method for r in sockets.requests] == ["GET"]
    final = update.await_args_list[-1].kwargs
    assert (final["notification_type"], final["message"]) == ("error", detail)
