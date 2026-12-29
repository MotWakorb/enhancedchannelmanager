"""The sync client's construct-time base-URL check runs off the event loop (bead wepg0).

``tasks.dbas_sync_client.make_remote_client`` checks the target's ``base_url``
once when it builds the client, before the per-request check in
``SSRFPinnedTransport`` (bead xgp4y). That construct-time check called
``security.ssrf.validate_outbound_url`` directly: a blocking ``getaddrinfo`` on
the event loop once per sync cycle, and no retry for a transient lookup
failure, so one ``EAI_AGAIN`` failed the cycle the transport would have
retried.

Now ``make_remote_client`` is a coroutine and the check goes through
``security.stream_outbound.validate_outbound_target``: the lookup runs on the
outbound lookup pool, a transient failure gets the transport's own bounded
retries (``DNS_RETRY_DELAYS``), and every refusal still raises before a client
exists.

No real DNS and no real socket (``tests/_outbound_pin_harness.py``).
"""
from __future__ import annotations

import asyncio
import inspect
import socket
import threading

import pytest

from cloud_storage.crypto import encrypt_credentials, reset_key_cache
from export_models import SyncTarget
from security import stream_outbound
from security.ssrf import DNSResolutionError, SSRFError
from tasks import dbas_sync_client
from tasks.dbas_sync_client import make_remote_client
from tests._outbound_pin_harness import (  # noqa: F401 -- mode, socket_guard and sockets are fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)

API_KEY = "synthetic-wepg0-remote-key-7d21"
PUBLIC_IP = "93.184.216.34"
HOST = "dispatcharr-b.example.com"
TRANSIENT = socket.gaierror(socket.EAI_AGAIN, "synthetic transient failure")


@pytest.fixture(autouse=True)
def _fresh_crypto_key():
    reset_key_cache()
    yield
    reset_key_cache()


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))


@pytest.fixture
def built(monkeypatch):
    """Every DispatcharrClient the factory constructs."""
    clients: list = []
    real = dbas_sync_client.DispatcharrClient

    def recording(*args, **kwargs):
        client = real(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(dbas_sync_client, "DispatcharrClient", recording)
    return clients


def _target(test_session, *, base_url: str = f"https://{HOST}") -> SyncTarget:
    target = SyncTarget(
        name="sync-b-wepg0",
        base_url=base_url,
        credentials=encrypt_credentials({"auth_method": "api_key", "api_key": API_KEY}),
        enabled=True,
        insecure=False,
    )
    test_session.add(target)
    test_session.commit()
    test_session.refresh(target)
    return target


def test_make_remote_client_is_a_coroutine_function():
    assert inspect.iscoroutinefunction(make_remote_client)


@pytest.mark.asyncio
async def test_the_construct_time_lookup_runs_on_the_lookup_pool(test_session, monkeypatch, mode):
    resolver = install_resolver(monkeypatch, [PUBLIC_IP])
    threads: list[threading.Thread] = []

    def recording(host, port):
        threads.append(threading.current_thread())
        return resolver(host, port)

    monkeypatch.setattr("security.ssrf._resolve", recording)
    client = await make_remote_client(_target(test_session))
    await client.close()

    (thread,) = threads
    assert thread is not threading.current_thread()
    assert thread.name.startswith("ecm-outbound-lookup")


@pytest.mark.asyncio
async def test_the_loop_keeps_running_during_a_slow_construct_time_lookup(
    test_session, monkeypatch, mode,
):
    """The lookup waits for a release only the event loop can give.

    On the loop, the lookup would block it, the releasing task could not run,
    and the wait would end at its catastrophic timeout instead.
    """
    release = threading.Event()
    waited: list[bool] = []

    def slow(host, port):
        waited.append(release.wait(timeout=5))
        return install_resolver(monkeypatch, [PUBLIC_IP])(host, port)

    async def releaser():
        await asyncio.sleep(0.01)
        release.set()

    monkeypatch.setattr("security.ssrf._resolve", slow)
    task = asyncio.create_task(releaser())
    client = await make_remote_client(_target(test_session))
    await client.close()
    await task

    assert waited == [True]


@pytest.mark.asyncio
async def test_a_transient_construct_time_lookup_failure_is_retried(
    test_session, monkeypatch, mode, no_backoff, built,
):
    resolver = install_resolver(monkeypatch, TRANSIENT, [PUBLIC_IP])
    client = await make_remote_client(_target(test_session))
    await client.close()

    assert resolver.lookups == [HOST, HOST]
    assert built == [client]


@pytest.mark.asyncio
async def test_a_lookup_that_stays_transient_fails_closed_after_the_bounded_retries(
    test_session, monkeypatch, mode, no_backoff, built,
):
    resolver = install_resolver(monkeypatch, TRANSIENT)
    with pytest.raises(DNSResolutionError):
        await make_remote_client(_target(test_session))

    assert len(resolver.lookups) == 1 + len(stream_outbound.DNS_RETRY_DELAYS)
    assert built == []


@pytest.mark.asyncio
async def test_a_name_that_does_not_exist_is_not_retried(
    test_session, monkeypatch, mode, no_backoff, built,
):
    resolver = install_resolver(
        monkeypatch, socket.gaierror(socket.EAI_NONAME, "synthetic: no such name"),
    )
    with pytest.raises(SSRFError):
        await make_remote_client(_target(test_session))

    assert resolver.lookups == [HOST]
    assert built == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ssrf_mode,base_url,answer", [
    ("lan_friendly", "http://169.254.169.254/latest", None),
    ("public_only", "http://169.254.169.254/latest", None),
    ("public_only", "http://127.0.0.1:9191", None),
    ("public_only", "http://10.0.0.5:9191", None),
    ("lan_friendly", f"https://{HOST}", "169.254.169.254"),
    ("public_only", f"https://{HOST}", "192.168.1.9"),
    ("public_only", f"https://{HOST}", "::1"),
], ids=[
    "metadata-lan", "metadata-public", "loopback-public", "private-public",
    "name-to-metadata", "name-to-private-public", "name-to-v6-loopback",
])
async def test_every_construct_time_refusal_still_holds(
    test_session, monkeypatch, mode, built, ssrf_mode, base_url, answer,
):
    mode.value = ssrf_mode
    install_resolver(monkeypatch, [answer or PUBLIC_IP])
    with pytest.raises(SSRFError):
        await make_remote_client(_target(test_session, base_url=base_url))

    assert built == []
