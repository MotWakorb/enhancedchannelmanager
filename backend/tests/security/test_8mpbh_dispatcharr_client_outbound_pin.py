"""Dispatcharr requests re-check the outbound policy on every connection (bead 8mpbh).

Before this bead the Dispatcharr client used a plain ``httpx.AsyncClient``. The
Dispatcharr URL was checked once, on Save or restore, by ``_sanitize_base_url``,
which lets a name that does not resolve through. httpx then resolved the name
again at connect time. A name that answered with a public address (or did not
answer) when it was saved, and answers ``169.254.169.254`` (or loopback / LAN
under ``public_only``) later, received the Dispatcharr password, API key or JWT:
DNS rebinding. Bead cl8z5 closed the same hole for Emby, Plex and Jellyfin.

Every Dispatcharr request now goes through
``security.stream_outbound.SSRFPinnedTransport``: one lookup under the live
``ssrf_outbound_mode``, every record checked, and the connection made to the
checked address, with the hostname kept for TLS SNI, certificate verification
and ``Host:``. The same holds for the Test Connection route, the Dispatcharr
login provider and the ``channel_stats`` WebSocket.

No test does real DNS (``tests/_outbound_pin_harness.py``). The keep-alive test
runs a server on 127.0.0.1 inside the test; nothing else opens a socket.
"""
from __future__ import annotations

import asyncio
import logging
import socket
from contextlib import asynccontextmanager

import httpx
import pytest

import dispatcharr_client
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from security.ssrf import OutboundRefusedError, SSRFError
from tests._outbound_pin_harness import (  # noqa: F401 -- mode, socket_guard and sockets are fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""

API_KEY = "synthetic-8mpbh-key+/=7Qx"
PASSWORD = "synthetic-8mpbh-pass+/=9Zy"
JWT = "eyJsynthetic8mpbh.access.token"
PUBLIC_IP = "93.184.216.34"
HOST = "dispatcharr.example.com"
REFUSED = (
    "Dispatcharr server address is refused by the outbound address policy, "
    "so no connection was made."
)
UNRESOLVED = (
    "Dispatcharr server address could not be resolved, so no connection was "
    "made. Check the address and DNS."
)


def _api_key_client(url: str = f"http://{HOST}:9191") -> DispatcharrClient:
    return DispatcharrClient(DispatcharrSettings(
        url=url, auth_method="api_key", dispatcharr_api_key=API_KEY,
    ))


def _password_client(url: str = f"http://{HOST}:9191") -> DispatcharrClient:
    return DispatcharrClient(DispatcharrSettings(
        url=url, auth_method="password", username="admin", password=PASSWORD,
    ))


# ---------------------------------------------------------------------------
# The REST client
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ssrf_mode,denied", [
    ("lan_friendly", "169.254.169.254"),
    ("public_only", "169.254.169.254"),
    ("public_only", "127.0.0.1"),
    ("public_only", "172.18.0.5"),
])
async def test_a_rebind_between_requests_is_refused_before_any_socket(
    monkeypatch, sockets, mode, ssrf_mode, denied,
):
    mode.value = ssrf_mode
    install_resolver(monkeypatch, [PUBLIC_IP], [denied])
    client = _api_key_client()
    try:
        await client.get_channel_groups()
        with pytest.raises(OutboundRefusedError) as caught:
            await client.get_channel_groups()
    finally:
        await client.close()

    assert str(caught.value) == REFUSED
    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_the_login_post_is_pinned_too(monkeypatch, caplog, sockets, mode):
    # The password goes out on the login POST: it must not reach a rebound name.
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, ["169.254.169.254"])
    client = _password_client()
    try:
        with pytest.raises(OutboundRefusedError) as caught:
            await client.get_channel_groups()
    finally:
        await client.close()

    assert str(caught.value) == REFUSED
    assert sockets.requests == []
    assert PASSWORD not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("errno", [socket.EAI_AGAIN, socket.EAI_NONAME], ids=["EAI_AGAIN", "EAI_NONAME"])
async def test_a_lookup_failure_at_connect_time_fails_closed(monkeypatch, sockets, mode, errno):
    resolver = install_resolver(monkeypatch, socket.gaierror(errno, "synthetic lookup failure"))
    client = _api_key_client()
    try:
        with pytest.raises(OutboundRefusedError) as caught:
            await client.get_channel_groups()
    finally:
        await client.close()

    assert str(caught.value) == UNRESOLVED
    assert caught.value.lookup_failed is True
    assert sockets.requests == []
    # The transport's own bounded retries for a transient failure; one lookup otherwise.
    assert len(resolver.lookups) == (3 if errno == socket.EAI_AGAIN else 1)


@pytest.mark.asyncio
async def test_a_docker_network_host_is_allowed_under_lan_friendly_and_pinned(
    monkeypatch, sockets, mode,
):
    # The usual deployment: a compose service name answering on a bridge network.
    install_resolver(monkeypatch, ["172.18.0.5"])
    client = _api_key_client("http://dispatcharr:9191")
    try:
        assert await client.get_channel_groups() == []
    finally:
        await client.close()

    (request,) = sockets.requests
    assert (request.url.scheme, request.url.host, request.url.port) == ("http", "172.18.0.5", 9191)
    assert request.headers["Host"] == "dispatcharr:9191"
    assert request.headers["X-API-Key"] == API_KEY


@pytest.mark.asyncio
async def test_https_connects_to_the_checked_address_and_keeps_the_hostname_for_tls(
    monkeypatch, sockets, mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = _api_key_client(f"https://{HOST}")
    try:
        await client.get_channel_groups()
    finally:
        await client.close()

    (request,) = sockets.requests
    # The default port is left implicit in the URL, as in the configured one.
    assert str(request.url) == f"https://{PUBLIC_IP}/api/channels/groups/"
    assert request.extensions["sni_hostname"] == HOST
    assert request.headers["Host"] == HOST
    assert sockets.built and all(kwargs.get("verify", True) is True for kwargs in sockets.built)


@pytest.mark.asyncio
async def test_the_pool_limits_reach_the_socket_layer(monkeypatch, sockets, mode):
    # httpx ignores AsyncClient(limits=...) once a transport is passed, so the
    # limits have to be given to the socket-layer transport itself.
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = _api_key_client()
    try:
        await client.get_channel_groups()
    finally:
        await client.close()

    limits = sockets.built[-1]["limits"]
    # Keep-alive equals the connection cap (bead r7glh).
    assert (limits.max_connections, limits.max_keepalive_connections, limits.keepalive_expiry) == (
        20, 20, 5.0,
    )


@pytest.mark.asyncio
async def test_a_mode_change_applies_to_the_next_request_of_a_live_client(
    monkeypatch, sockets, mode,
):
    install_resolver(monkeypatch, ["172.18.0.5"])
    client = _api_key_client("http://dispatcharr:9191")
    try:
        await client.get_channel_groups()
        mode.value = "public_only"
        with pytest.raises(OutboundRefusedError) as caught:
            await client.get_channel_groups()
    finally:
        await client.close()

    assert str(caught.value) == REFUSED
    assert [r.url.host for r in sockets.requests] == ["172.18.0.5"]


@pytest.mark.asyncio
async def test_a_mixed_answer_with_one_denied_record_is_refused(monkeypatch, sockets, mode):
    install_resolver(monkeypatch, [PUBLIC_IP, "169.254.169.254"])
    client = _api_key_client()
    try:
        with pytest.raises(OutboundRefusedError):
            await client.get_channel_groups()
    finally:
        await client.close()

    assert sockets.requests == []


@pytest.mark.asyncio
async def test_a_redirect_to_a_denied_address_is_not_followed(monkeypatch, sockets, mode):
    sockets.body.update(status=302, headers={"Location": "http://169.254.169.254/"})
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = _api_key_client()
    try:
        response = await client._request("GET", "/api/channels/groups/")
    finally:
        await client.close()

    assert response.status_code == 302
    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_a_refusal_logs_and_raises_without_secrets(monkeypatch, caplog, sockets, mode):
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, ["169.254.169.254"])
    client = DispatcharrClient(DispatcharrSettings(
        url=f"http://url-user:url-pass@{HOST}:9191", auth_method="password",
        username="admin", password=PASSWORD,
    ))
    client.access_token = JWT
    try:
        with pytest.raises(OutboundRefusedError) as caught:
            await client.get_channel_groups()
    finally:
        await client.close()

    assert sockets.requests == []
    for value in (PASSWORD, JWT, "url-pass", HOST, "169.254.169.254"):
        assert value not in str(caught.value)
    for value in (PASSWORD, JWT, "url-pass"):
        assert value not in caplog.text
    # The server log keeps the reason for the operator.
    assert "refused before connecting" in caplog.text


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried(monkeypatch, sockets, mode):
    # A policy refusal is not transient: one lookup, no backoff sleep, and no
    # token refresh or re-login spends a second request on it.
    sleeps: list[float] = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(dispatcharr_client, "_sleep", record_sleep)
    resolver = install_resolver(monkeypatch, ["169.254.169.254"])
    client = _password_client()
    client.access_token = JWT
    try:
        with pytest.raises(OutboundRefusedError):
            await client.get_channel_groups()
    finally:
        await client.close()

    assert len(resolver.lookups) == 1
    assert sleeps == []
    assert sockets.requests == []


def test_the_refusal_is_an_ssrf_error_and_not_a_transport_error():
    # SSRFError: the DBAS sync and the stream prober already classify that as
    # ECM's own policy. Not an httpx error: the retry classifiers for
    # transient network faults (debug bundle, stream probes) skip it.
    from routers.channel_pipeline import _is_retryable_upstream_error
    from security.stream_outbound import is_retryable_stream_failure
    from services.pipeline_write_plan import _failure_precludes_mutation

    error = OutboundRefusedError("Dispatcharr", SSRFError("Destination IP 169.254.169.254 is denied"))
    assert isinstance(error, SSRFError)
    assert not isinstance(error, httpx.HTTPError)
    assert not _is_retryable_upstream_error(error)
    assert not is_retryable_stream_failure(error)
    # No socket was opened, so nothing can have reached Dispatcharr.
    assert _failure_precludes_mutation(error)


def test_a_router_reports_the_refusal_as_a_bad_gateway_with_the_fixed_text():
    from dispatcharr_client import upstream_http_exception

    mapped = upstream_http_exception(
        OutboundRefusedError("Dispatcharr", SSRFError("Destination IP 169.254.169.254 is denied"))
    )
    assert (mapped.status_code, mapped.detail) == (502, REFUSED)


@pytest.mark.asyncio
async def test_the_pool_diagnostics_see_through_the_pinned_transport():
    # The cancellation-leak prune and the self-heal log read the httpcore pool.
    client = _api_key_client()
    try:
        assert dispatcharr_client._pool_occupancy(client._client) == (0, 0)
        assert dispatcharr_client._prune_orphaned_connections(client._client) == 0
        assert dispatcharr_client._pool_of(client._client) is client._client._transport._inner._pool
    finally:
        await client.close()


@asynccontextmanager
async def _keepalive_server():
    """A loopback HTTP/1.1 server that counts TCP connections and records Host."""
    state = {"connections": 0, "hosts": []}

    async def handle(reader, writer):
        state["connections"] += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                for line in head.decode("latin-1").split("\r\n"):
                    if line.lower().startswith("host:"):
                        state["hosts"].append(line.split(":", 1)[1].strip())
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 2\r\n\r\n[]"
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], state
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_keep_alive_reuses_one_connection_across_pinned_requests(monkeypatch, mode):
    # Real sockets, loopback only: the name is looked up per request, but the
    # pooled connection to the checked address is reused.
    resolver = install_resolver(monkeypatch, ["127.0.0.1"])
    async with _keepalive_server() as (port, state):
        client = _api_key_client(f"http://dispatcharr:{port}")
        try:
            for _ in range(5):
                assert await client.get_channel_groups() == []
        finally:
            await client.close()

    assert len(resolver.lookups) == 5
    assert state["connections"] == 1
    assert state["hosts"] == [f"dispatcharr:{port}"] * 5


# ---------------------------------------------------------------------------
# Test Connection (POST /api/settings/test)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [
    {"auth_method": "api_key", "api_key": API_KEY},
    {"auth_method": "password", "username": "admin", "password": PASSWORD},
], ids=["api_key", "password"])
@pytest.mark.parametrize("connect_answer,expected", [
    (["169.254.169.254"], REFUSED),
    (socket.gaierror(socket.EAI_NONAME, "synthetic"), UNRESOLVED),
], ids=["rebound", "unresolved"])
async def test_test_connection_reports_a_connect_time_refusal(
    monkeypatch, caplog, async_client, sockets, mode, auth, connect_answer, expected,
):
    caplog.set_level(logging.DEBUG)
    # The Save-time check sees a public answer; the connect-time lookup does not.
    install_resolver(monkeypatch, [PUBLIC_IP], connect_answer)
    response = await async_client.post(
        "/api/settings/test", json={"url": f"http://{HOST}:9191", **auth},
    )

    assert response.json() == {"success": False, "message": expected}
    assert sockets.requests == []
    for value in (API_KEY, PASSWORD):
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_test_connection_connects_to_the_checked_address(
    monkeypatch, async_client, sockets, mode,
):
    sockets.body["value"] = '{"id": 1}'
    install_resolver(monkeypatch, ["172.18.0.5"])
    response = await async_client.post(
        "/api/settings/test",
        json={"url": "http://dispatcharr:9191", "auth_method": "api_key", "api_key": API_KEY},
    )

    assert response.json()["success"] is True
    first = sockets.requests[0]
    assert (first.url.host, first.headers["Host"]) == ("172.18.0.5", "dispatcharr:9191")
    assert all(r.url.host == "172.18.0.5" for r in sockets.requests)


# ---------------------------------------------------------------------------
# Dispatcharr login provider (auth/providers/dispatcharr.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_login_provider_is_pinned(monkeypatch, caplog, sockets, mode):
    from auth.providers.dispatcharr import DispatcharrClient as AuthClient
    from auth.providers.dispatcharr import DispatcharrConnectionError

    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, ["169.254.169.254"])
    async with AuthClient(base_url=f"http://{HOST}:9191") as client:
        with pytest.raises(DispatcharrConnectionError) as caught:
            await client.authenticate("viewer", PASSWORD)

    assert str(caught.value) == REFUSED
    assert sockets.requests == []
    assert PASSWORD not in caplog.text


@pytest.mark.asyncio
async def test_the_login_provider_connects_to_the_checked_address(monkeypatch, sockets, mode):
    from auth.providers.dispatcharr import DispatcharrClient as AuthClient

    sockets.body["value"] = '{"access": "a", "id": 7, "username": "viewer"}'
    install_resolver(monkeypatch, ["172.18.0.5"])
    async with AuthClient(base_url="http://dispatcharr:9191") as client:
        result = await client.authenticate("viewer", PASSWORD)

    assert result.username == "viewer"
    assert sockets.requests and all(
        (r.url.host, r.headers["Host"]) == ("172.18.0.5", "dispatcharr:9191")
        for r in sockets.requests
    )


# ---------------------------------------------------------------------------
# The channel_stats WebSocket (channel_stats_subscriber.py)
# ---------------------------------------------------------------------------


class _Connect:
    """Records what the subscriber asks the WebSocket library to connect to."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))

        @asynccontextmanager
        async def opened():
            class _Socket:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    raise StopAsyncIteration

                async def close(self):
                    return None

            yield _Socket()

        return opened()


def _subscriber(url: str, connect: _Connect):
    from unittest.mock import AsyncMock, MagicMock

    from channel_stats_subscriber import ChannelStatsSubscriber

    client = MagicMock()
    client.base_url = url
    client.access_token = JWT
    client._refresh_access_token = AsyncMock()
    return ChannelStatsSubscriber(client, MagicMock(), connect_factory=connect)


@pytest.mark.asyncio
async def test_the_websocket_is_refused_before_connecting_to_a_rebound_name(
    monkeypatch, caplog, mode,
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr("security.stream_outbound.DNS_RETRY_DELAYS", (0.0, 0.0))
    install_resolver(monkeypatch, ["169.254.169.254"])
    connect = _Connect()
    sub = _subscriber(f"http://{HOST}:9191", connect)

    with pytest.raises(OutboundRefusedError) as caught:
        await sub._connect_and_read()

    assert str(caught.value) == REFUSED
    assert connect.calls == []
    assert JWT not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("base,scheme,port", [
    ("http://dispatcharr:9191", "ws", 9191),
    ("https://dispatcharr", "wss", 443),
])
async def test_the_websocket_connects_to_the_checked_address(monkeypatch, mode, base, scheme, port):
    install_resolver(monkeypatch, ["172.18.0.5"])
    connect = _Connect()
    sub = _subscriber(base, connect)

    await sub._connect_and_read()

    ((url, kwargs),) = connect.calls
    # The URL keeps the name (Host header, SNI and certificate check); the
    # socket goes to the checked address, and no proxy is put in between.
    assert url.startswith(f"{scheme}://dispatcharr")
    assert (kwargs["host"], kwargs["port"], kwargs["proxy"]) == ("172.18.0.5", port, None)


@pytest.mark.asyncio
async def test_the_websocket_reaches_a_real_server_by_its_checked_address(monkeypatch, mode):
    # Real websockets client and server, loopback only (review S3). The fake
    # name resolves to 127.0.0.1 through the chokepoint; the server sees the
    # name in Host and the token in the path.
    from unittest.mock import AsyncMock, MagicMock

    from websockets.asyncio.server import serve

    from channel_stats_subscriber import ChannelStatsSubscriber

    seen = {}

    async def handler(connection):
        seen["host"] = connection.request.headers["Host"]
        seen["path"] = connection.request.path
        seen["peer"] = connection.remote_address[0]
        await connection.close()

    resolver = install_resolver(monkeypatch, ["127.0.0.1"])
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = MagicMock()
        client.base_url = f"http://dispatcharr-ws.test:{port}"
        client.access_token = JWT
        client._refresh_access_token = AsyncMock()
        sub = ChannelStatsSubscriber(client, MagicMock())
        await asyncio.wait_for(sub._connect_and_read(), 5)

    assert resolver.lookups == ["dispatcharr-ws.test"]
    assert seen == {
        "host": f"dispatcharr-ws.test:{port}",
        "path": f"/ws/?token={JWT}",
        "peer": "127.0.0.1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    ["169.254.169.254"], socket.gaierror(socket.EAI_NONAME, "synthetic"),
], ids=["refused", "unresolved"])
async def test_the_readiness_ping_reports_a_neutral_label(monkeypatch, sockets, mode, answer):
    # /api/health/ready is unauthenticated: a fixed label, no class name or address (review N3).
    from unittest.mock import patch
    from types import SimpleNamespace

    from routers import health

    install_resolver(monkeypatch, answer)
    client = _api_key_client()
    try:
        with patch("routers.health.get_settings", return_value=SimpleNamespace(url=client.base_url)), \
             patch("routers.health.get_client", return_value=client):
            result = await health._ping_dispatcharr()
    finally:
        await client.close()

    assert result == {"status": "fail", "detail": "refused before connecting"}
    assert sockets.requests == []


def test_the_socket_guard_refuses_a_non_loopback_connect(socket_guard):
    # The harness guard itself (review S4): a real connect to a documentation
    # address is refused before any packet is sent, and recorded.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(ConnectionRefusedError):
            probe.connect(("192.0.2.1", 9))
    finally:
        probe.close()
    assert socket_guard == [("192.0.2.1", 9)]
    socket_guard.clear()  # recorded as intended; do not fail this test at teardown
