"""The pinned transport's lookup is bounded by the connect timeout (bead 2of26).

``SSRFPinnedTransport`` resolves the name itself, in a worker thread, before
httpcore connects, so httpcore's connect timeout no longer covers the lookup.
A slow or dead resolver then stalled every request (every Dispatcharr call,
stream probes, the webhook and the media clients) for up to three resolver
timeouts plus the backoff. These tests hold the whole check, all attempts and
backoff included, to the request's connect timeout, a default when it has
none, and the lookup threads to a bounded pool of their own.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import threading
import time

import httpx
import pytest

from security import ssrf
from security import stream_outbound
from security.ssrf import DNSResolutionError, SSRFMode
from security.stream_outbound import SSRFPinnedTransport, validate_outbound_target

PUBLIC_IP = "93.184.216.34"
# Generous slack over each budget: the point is "about the timeout", not the
# resolver's 5 s per attempt that the unbounded code waited out.
SLACK = 0.7


class SlowResolver:
    """A resolver that blocks until released, as a dead DNS server does."""

    def __init__(self):
        self.release = threading.Event()
        self.started = 0
        self.finished = 0
        self.threads: set[str] = set()
        self._lock = threading.Lock()

    def __call__(self, host, port):
        with self._lock:
            self.started += 1
            self.threads.add(threading.current_thread().name)
        try:
            self.release.wait(30)
            return [ipaddress.ip_address(PUBLIC_IP)]
        finally:
            with self._lock:
                self.finished += 1

    def drain(self):
        self.release.set()
        deadline = time.monotonic() + 10
        while self.finished < self.started and time.monotonic() < deadline:
            time.sleep(0.01)


@pytest.fixture
def slow_dns(monkeypatch):
    resolver = SlowResolver()
    monkeypatch.setattr(ssrf, "_resolve", resolver)
    yield resolver
    resolver.drain()


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, request=request)


def _client(connect, inner=None):
    timeout = httpx.Timeout(10.0, connect=connect) if connect is not None else None
    return httpx.AsyncClient(
        timeout=timeout,
        transport=SSRFPinnedTransport(
            inner=inner or httpx.MockTransport(_ok), mode=SSRFMode.LAN_FRIENDLY,
        ),
    )


async def test_a_resolver_slower_than_the_connect_timeout_fails_within_it(slow_dns):
    async with _client(connect=0.3) as client:
        started = time.monotonic()
        with pytest.raises(DNSResolutionError) as caught:
            await client.get("http://dispatcharr.test/api/")
        elapsed = time.monotonic() - started
    assert elapsed < 0.3 + SLACK
    # Fails closed as a name that could not be resolved, an ECM-side fault.
    assert caught.value.transient is True


async def test_transient_retries_stay_within_the_budget(monkeypatch):
    calls = []

    def again(host, port):
        calls.append(time.monotonic())
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(ssrf, "_resolve", again)
    # Backoff alone (0.8 s) is longer than the budget: it must be cut short.
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.4, 0.4))
    async with _client(connect=0.3) as client:
        started = time.monotonic()
        with pytest.raises(DNSResolutionError):
            await client.get("http://dispatcharr.test/api/")
        elapsed = time.monotonic() - started
    assert elapsed < 0.3 + SLACK
    assert len(calls) == 1  # the first backoff already runs past the deadline


async def test_a_transient_failure_inside_the_budget_is_still_retried(monkeypatch):
    calls = []

    def once_then_answer(host, port):
        calls.append(host)
        if len(calls) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [ipaddress.ip_address(PUBLIC_IP)]

    monkeypatch.setattr(ssrf, "_resolve", once_then_answer)
    async with _client(connect=5.0) as client:
        response = await client.get("http://dispatcharr.test/api/")
    assert response.status_code == 200
    assert len(calls) == 2


async def test_the_connect_gets_what_the_lookup_left_of_the_timeout(monkeypatch):
    def slowish(host, port):
        time.sleep(0.2)
        return [ipaddress.ip_address(PUBLIC_IP)]

    seen = {}

    def capture(request):
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, request=request)

    monkeypatch.setattr(ssrf, "_resolve", slowish)
    async with _client(connect=1.0, inner=httpx.MockTransport(capture)) as client:
        await client.get("http://dispatcharr.test/api/")
    # The lookup and the socket connect share one connect timeout, as they did
    # when httpcore looked the name up itself; the other timeouts are untouched.
    assert 0 < seen["connect"] <= 0.85
    assert seen["read"] == 10.0


async def test_a_request_without_a_connect_timeout_still_has_a_bound(slow_dns, monkeypatch):
    monkeypatch.setattr(stream_outbound, "DEFAULT_LOOKUP_TIMEOUT", 0.3)
    async with _client(connect=None) as client:
        started = time.monotonic()
        with pytest.raises(DNSResolutionError):
            await client.get("http://dispatcharr.test/api/")
    assert time.monotonic() - started < 0.3 + SLACK


async def test_validate_outbound_target_is_bounded(slow_dns):
    started = time.monotonic()
    with pytest.raises(DNSResolutionError):
        await validate_outbound_target(
            "http://dispatcharr.test:9191", SSRFMode.LAN_FRIENDLY, lookup_timeout=0.3,
        )
    assert time.monotonic() - started < 0.3 + SLACK


async def test_the_websocket_check_defaults_to_the_websocket_open_timeout():
    # websockets' own open_timeout is 10 s; the lookup before it gets the same.
    assert stream_outbound.DEFAULT_LOOKUP_TIMEOUT == 10.0


async def test_abandoned_lookups_hold_a_bounded_number_of_threads(slow_dns):
    # getaddrinfo cannot be interrupted, so a lookup abandoned at its deadline
    # keeps its thread. Three times the pool's size in concurrent requests
    # against a dead resolver: at most LOOKUP_WORKERS lookups ever start, all on
    # the lookup pool (not the loop's default executor, which other work
    # shares), and the queued rest are cancelled when their callers give up.
    workers = stream_outbound.LOOKUP_WORKERS
    async with _client(connect=0.3) as client:
        results = await asyncio.gather(
            *(client.get(f"http://n{i}.test/") for i in range(3 * workers)),
            return_exceptions=True,
        )
    assert all(isinstance(r, DNSResolutionError) for r in results)
    assert slow_dns.started <= workers
    assert all(name.startswith("ecm-outbound-lookup") for name in slow_dns.threads)
    # Once the resolver answers, the stuck threads finish and nothing else runs.
    slow_dns.drain()
    assert slow_dns.finished == slow_dns.started <= workers
