"""The cross-instance sync client uses the shared pinned transport (bead xgp4y).

``tasks.dbas_sync_client`` used its own ``_PinnedSSRFTransport``. It ran
``validate_outbound_url`` (a blocking ``getaddrinfo``) on the event loop for
every request to Dispatcharr-B, with no retry for a transient lookup failure,
so one ``EAI_AGAIN`` failed the cycle. It also built its socket layer without
the client's pool limits, disabled the client's pool self-heal (a swapped
transport cannot be rebuilt), and its redirect branch read a ``from_url``
extension httpx never sets.

Now the remote client is an ordinary ``DispatcharrClient`` built with the
target's TLS setting, so it gets ``security.stream_outbound.SSRFPinnedTransport``
like the local one: the lookup runs off the loop with bounded retries, the pool
limits apply, self-heal can rebuild it, and every SSRF refusal still holds.

No real DNS and no real socket (``tests/_outbound_pin_harness.py``).
"""
from __future__ import annotations

import socket
import threading

import httpx
import pytest

import dispatcharr_client
from cloud_storage.crypto import encrypt_credentials, reset_key_cache
from export_models import SyncTarget
from security.ssrf import OutboundRefusedError, SSRFError
from security.stream_outbound import SSRFPinnedTransport
from tasks.dbas_sync_client import make_remote_client
from tests._outbound_pin_harness import (  # noqa: F401 -- mode, socket_guard and sockets are fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)

API_KEY = "synthetic-xgp4y-remote-key-51c0"
PUBLIC_IP = "93.184.216.34"
HOST = "dispatcharr-b.example.com"


@pytest.fixture(autouse=True)
def _fresh_crypto_key():
    reset_key_cache()
    yield
    reset_key_cache()


def _target(test_session, *, base_url: str = f"https://{HOST}", insecure: bool = False) -> SyncTarget:
    target = SyncTarget(
        name="sync-b-xgp4y",
        base_url=base_url,
        credentials=encrypt_credentials({"auth_method": "api_key", "api_key": API_KEY}),
        enabled=True,
        insecure=insecure,
    )
    test_session.add(target)
    test_session.commit()
    test_session.refresh(target)
    return target


@pytest.mark.asyncio
async def test_the_remote_client_is_built_on_the_shared_pinned_transport(
    test_session, monkeypatch, sockets, mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = await make_remote_client(_target(test_session))
    try:
        assert isinstance(client._client._transport, SSRFPinnedTransport)
        # The client owns what it built, so pool self-heal can rebuild it.
        assert client._owned_client is client._client
        assert await client.get_channel_groups() == []
    finally:
        await client.close()

    (request,) = sockets.requests
    assert str(request.url) == f"https://{PUBLIC_IP}/api/channels/groups/"
    assert request.extensions["sni_hostname"] == HOST
    assert request.headers["Host"] == HOST
    assert request.headers["X-API-Key"] == API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize("insecure", [False, True], ids=["verified", "insecure"])
async def test_tls_verification_and_pool_limits_reach_the_socket_layer(
    test_session, monkeypatch, sockets, mode, insecure,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = await make_remote_client(_target(test_session, insecure=insecure))
    try:
        await client.get_channel_groups()
    finally:
        await client.close()

    assert sockets.built, "no socket-layer transport was built"
    for kwargs in sockets.built:
        assert kwargs.get("verify", True) is (not insecure)
        assert kwargs.get("limits") is dispatcharr_client._POOL_LIMITS


@pytest.mark.asyncio
async def test_a_self_heal_rebuild_keeps_the_targets_tls_setting(
    test_session, monkeypatch, sockets, mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = await make_remote_client(_target(test_session, insecure=True))
    try:
        rebuilt = client._build_http_client()
        try:
            await rebuilt.get(f"https://{HOST}/api/x/")
        finally:
            await rebuilt.aclose()
    finally:
        await client.close()

    assert [kwargs.get("verify", True) for kwargs in sockets.built] == [False] * len(sockets.built)


@pytest.mark.asyncio
@pytest.mark.parametrize("ssrf_mode,denied", [
    ("lan_friendly", "169.254.169.254"),
    ("public_only", "169.254.169.254"),
    ("public_only", "127.0.0.1"),
    ("public_only", "10.0.0.5"),
    ("public_only", "172.18.0.5"),
])
async def test_a_rebind_between_requests_is_refused_before_any_socket(
    test_session, monkeypatch, sockets, mode, ssrf_mode, denied,
):
    mode.value = ssrf_mode
    # Construct-time check, first request, then the name answers a denied address.
    install_resolver(monkeypatch, [PUBLIC_IP], [PUBLIC_IP], [denied])
    client = await make_remote_client(_target(test_session))
    try:
        await client.get_channel_groups()
        with pytest.raises(OutboundRefusedError):
            await client.get_channel_groups()
    finally:
        await client.close()

    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.parametrize("base_url", [
    "http://169.254.169.254/latest",
    "http://127.0.0.1:9191",
])
@pytest.mark.asyncio
async def test_a_denied_base_url_is_still_refused_when_the_client_is_built(
    test_session, mode, base_url,
):
    mode.value = "public_only"
    with pytest.raises(SSRFError):
        await make_remote_client(_target(test_session, base_url=base_url))


@pytest.mark.asyncio
async def test_a_redirect_to_the_metadata_address_is_not_followed(
    test_session, monkeypatch, sockets, mode,
):
    install_resolver(monkeypatch, [PUBLIC_IP])
    sockets.body.update(status=302, value="", headers={"Location": "http://169.254.169.254/latest/meta-data/"})
    client = await make_remote_client(_target(test_session))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_channel_groups()
    finally:
        await client.close()

    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_a_transient_lookup_failure_is_retried(test_session, monkeypatch, sockets, mode):
    resolver = install_resolver(
        monkeypatch,
        [PUBLIC_IP],  # construct-time check
        socket.gaierror(socket.EAI_AGAIN, "synthetic transient failure"),
        [PUBLIC_IP],
    )
    client = await make_remote_client(_target(test_session))
    try:
        assert await client.get_channel_groups() == []
    finally:
        await client.close()

    assert len(resolver.lookups) == 3
    assert [r.url.host for r in sockets.requests] == [PUBLIC_IP]


@pytest.mark.asyncio
async def test_the_per_request_lookup_runs_off_the_event_loop(
    test_session, monkeypatch, sockets, mode,
):
    resolver = install_resolver(monkeypatch, [PUBLIC_IP])
    threads: list[threading.Thread] = []
    real_call = resolver.__call__

    def recording(host, port):
        threads.append(threading.current_thread())
        return real_call(host, port)

    monkeypatch.setattr("security.ssrf._resolve", recording)
    client = await make_remote_client(_target(test_session))
    loop_thread = threading.current_thread()
    try:
        await client.get_channel_groups()
    finally:
        await client.close()

    # threads[0] is the construct-time check, threads[1] the request's lookup.
    # Since bead wepg0 both run in a worker thread.
    assert len(threads) == 2
    assert all(thread is not loop_thread for thread in threads)
