"""Self-heal for a Dispatcharr connection pool that stopped serving (GH #1074, xc5l9).

After ``POOL_SELF_HEAL_THRESHOLD`` pool timeouts in a row the client swaps in a
fresh httpx client. Requests already running finish on the old one, which is
closed once they drain. Synthetic transports and a loopback server only.
"""

import asyncio
import logging
import random

import httpx
import pytest

import dispatcharr_client
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from security.stream_outbound import SSRFPinnedTransport


_API_KEY = "synthetic-self-heal-key"
_URL = "http://self-heal.synthetic.invalid"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(dispatcharr_client, "_monotonic", fake)
    monkeypatch.setattr(dispatcharr_client, "POOL_SELF_HEAL_THRESHOLD", 3)
    monkeypatch.setattr(dispatcharr_client, "POOL_SELF_HEAL_COOLDOWN_SECONDS", 300.0)
    return fake


@pytest.fixture(autouse=True)
async def _no_leftover_children():
    """Fail a test that leaves a child exchange or a pool close running."""
    yield
    for _ in range(50):
        if not dispatcharr_client._BACKGROUND_TASKS:
            break
        await asyncio.sleep(0.01)
    assert not dispatcharr_client._BACKGROUND_TASKS, "background tasks still running after the test"


class _Pools:
    """Builds one MockTransport-backed httpx client per (re)build and tags requests."""

    def __init__(self, handler):
        self.handler = handler
        self.built: list[httpx.AsyncClient] = []
        self.served_by: list[int] = []

    def build(self) -> httpx.AsyncClient:
        index = len(self.built)

        async def handle(request):
            self.served_by.append(index)
            return await self.handler(request, index, self.built[index])

        http = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        self.built.append(http)
        return http


def _make_client(monkeypatch, pools: _Pools, *, jwt=False) -> DispatcharrClient:
    monkeypatch.setattr(DispatcharrClient, "_build_http_client", lambda self: pools.build())
    if jwt:
        settings = DispatcharrSettings(
            url=_URL, auth_method="password", username="synthetic-user",
            password="synthetic-password",
        )
    else:
        settings = DispatcharrSettings(url=_URL, auth_method="api_key", dispatcharr_api_key=_API_KEY)
    return DispatcharrClient(settings)


async def _scripted(request, index, http):
    if request.url.path == "/fail/":
        raise httpx.PoolTimeout("synthetic pool timeout")
    if request.url.path == "/read-timeout/":
        raise httpx.ReadTimeout("synthetic read timeout")
    return httpx.Response(200, json={})


async def _fail(client, times):
    for _ in range(times):
        with pytest.raises(httpx.PoolTimeout):
            await client._request("GET", "/fail/")


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


def _heal_warnings(caplog):
    return [
        r for r in caplog.records
        if r.name == "dispatcharr_client" and r.levelno == logging.WARNING
        and "Connection pool stopped serving" in r.getMessage()
    ]


# ---------------------------------------------------------------------------
# Real pool: a stranded slot is repaired
# ---------------------------------------------------------------------------

async def _serve_ok(reader, writer):
    """Answers ``{}``; a path ``/api/delay/<ms>/`` answers after that delay."""
    try:
        while True:
            line = await reader.readline()
            if not line:
                return
            path = line.split()[1].decode()
            while (await reader.readline()) not in (b"\r\n", b""):
                pass
            if path.startswith("/api/delay/"):
                await asyncio.sleep(int(path.split("/")[3]) / 1000)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def test_pool_with_every_slot_stranded_recovers_after_threshold(monkeypatch, clock, caplog):
    server = await asyncio.start_server(_serve_ok, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(
        DispatcharrClient, "_build_http_client",
        lambda self: httpx.AsyncClient(
            timeout=httpx.Timeout(2.0, pool=0.05),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            trust_env=False,
        ),
    )
    client = DispatcharrClient(DispatcharrSettings(url=url, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    old = client._client
    # Strand the only slot the way a leak does: a response nobody ever closes.
    stranded = await old.send(old.build_request("GET", url + "/api/core/version/"), stream=True)
    try:
        with caplog.at_level(logging.WARNING, logger="dispatcharr_client"):
            for _ in range(3):
                with pytest.raises(httpx.PoolTimeout):
                    await client._request("GET", "/api/core/version/")
            response = await client._request("GET", "/api/core/version/")
        assert response.status_code == 200
        assert client._client is not old
        await _settle()
        assert old.is_closed
        warnings = _heal_warnings(caplog)
        assert len(warnings) == 1
        # The stranded connection is active with no request in flight: a leak.
        assert "1 active connection(s), 0 request(s) holding a connection, 0 waiting" in warnings[0].getMessage()
    finally:
        await stranded.aclose()
        await client.close()
        server.close()
        await server.wait_closed()


def _loopback_builder(monkeypatch, *, max_connections, read_timeout, pool_timeout):
    monkeypatch.setattr(
        DispatcharrClient, "_build_http_client",
        lambda self: httpx.AsyncClient(
            timeout=httpx.Timeout(read_timeout, connect=2.0, write=2.0, pool=pool_timeout),
            limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections),
            trust_env=False,
        ),
    )


async def test_leak_with_queued_requests_reports_more_active_than_holding(monkeypatch, clock, caplog):
    """Waiters hold leases too; the WARNING must not count them as holders."""
    server = await asyncio.start_server(_serve_ok, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    _loopback_builder(monkeypatch, max_connections=2, read_timeout=2.0, pool_timeout=1.0)
    client = DispatcharrClient(DispatcharrSettings(url=url, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    old = client._client
    stranded = [
        await old.send(old.build_request("GET", url + "/api/core/version/"), stream=True)
        for _ in range(2)
    ]
    waiters = [asyncio.create_task(client._request("GET", "/api/core/version/")) for _ in range(4)]
    try:
        await asyncio.sleep(0.05)
        with caplog.at_level(logging.WARNING, logger="dispatcharr_client"):
            client._self_heal_pool(clock.now)
        message = _heal_warnings(caplog)[0].getMessage()
        assert "2 active connection(s), 0 request(s) holding a connection, 4 waiting" in message
        results = await asyncio.gather(*waiters, return_exceptions=True)
        assert all(isinstance(r, httpx.PoolTimeout) for r in results)
    finally:
        for response in stranded:
            await response.aclose()
        await client.close()
        server.close()
        await server.wait_closed()


async def test_saturated_pool_swaps_when_threshold_waiters_give_up_before_any_holder_finishes(
    monkeypatch, clock, caplog
):
    """The documented residual case: 2 slow holders, 6 waiters. Five waiters
    time out before either holder finishes, so the pool is replaced, and the
    WARNING shows it was saturation (active == holding), not a leak."""
    monkeypatch.setattr(dispatcharr_client, "POOL_SELF_HEAL_THRESHOLD", 5)
    server = await asyncio.start_server(_serve_ok, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    _loopback_builder(monkeypatch, max_connections=2, read_timeout=0.8, pool_timeout=0.2)
    client = DispatcharrClient(DispatcharrSettings(url=url, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    first = client._client
    try:
        with caplog.at_level(logging.WARNING, logger="dispatcharr_client"):
            results = await asyncio.gather(
                *(client._request("GET", "/api/delay/2000/") for _ in range(8)),
                return_exceptions=True,
            )
        assert sum(isinstance(r, httpx.PoolTimeout) for r in results) == 6
        assert sum(isinstance(r, httpx.ReadTimeout) for r in results) == 2
        assert client._client is not first
        message = _heal_warnings(caplog)[0].getMessage()
        assert "2 active connection(s), 2 request(s) holding a connection" in message
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


async def test_exchange_finishing_after_its_caller_was_cancelled_resets_the_streak(monkeypatch, clock):
    import anyio

    gate = asyncio.Event()

    async def handler(request, index, http):
        if request.url.path == "/slow/":
            with anyio.CancelScope(shield=True):
                await gate.wait()
        return await _scripted(request, index, http)

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    slow = asyncio.create_task(client._request("GET", "/slow/"))
    await _settle()
    await _fail(client, 2)
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow
    assert client._pool_timeout_streak == 2
    gate.set()
    await _settle()
    assert client._pool_timeout_streak == 0
    assert pools.served_by == [0, 0, 0]
    await client.close()


# ---------------------------------------------------------------------------
# Threshold, window, cooldown
# ---------------------------------------------------------------------------

async def test_threshold_consecutive_pool_timeouts_swap_the_client(monkeypatch, clock):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    await _fail(client, 2)
    assert client._client is pools.built[0]
    await _fail(client, 1)
    assert client._client is pools.built[1]
    assert (await client._request("GET", "/ok/")).status_code == 200
    assert pools.served_by[-1] == 1
    await client.close()


async def test_success_between_pool_timeouts_resets_the_streak(monkeypatch, clock):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    await _fail(client, 2)
    assert (await client._request("GET", "/ok/")).status_code == 200
    await _fail(client, 2)
    assert client._client is pools.built[0]
    assert len(pools.built) == 1
    await _fail(client, 1)
    assert client._client is pools.built[1]
    await client.close()


async def test_sequential_pool_timeouts_far_apart_still_swap_a_stuck_pool(monkeypatch, clock):
    """Light traffic on a stuck pool: one PoolTimeout per 30s pool timeout."""
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    for _ in range(3):
        clock.now += 100.0
        await _fail(client, 1)
    assert client._client is pools.built[1]
    await client.close()


async def test_a_non_pool_failure_between_pool_timeouts_resets_the_streak(monkeypatch, clock):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    await _fail(client, 2)
    with pytest.raises(httpx.ReadTimeout):
        await client._request("GET", "/read-timeout/")
    await _fail(client, 2)
    assert client._client is pools.built[0]
    assert len(pools.built) == 1
    await client.close()


@pytest.mark.parametrize(
    "server_delay_ms,read_timeout,holder_error",
    [(2000, 0.6, httpx.ReadTimeout), (600, 2.0, None)],
    ids=["holders-read-timeout", "holders-slow-success"],
)
async def test_busy_but_healthy_pool_does_not_swap(monkeypatch, clock, server_delay_ms, read_timeout, holder_error):
    """Two slots, six callers per wave: four waiters time out on the pool
    before the two holders finish, wave after wave. The holders' outcome
    (slow success or read timeout) proves the pool is serving."""
    monkeypatch.setattr(dispatcharr_client, "POOL_SELF_HEAL_THRESHOLD", 5)
    server = await asyncio.start_server(_serve_ok, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setattr(
        DispatcharrClient, "_build_http_client",
        lambda self: httpx.AsyncClient(
            timeout=httpx.Timeout(read_timeout, connect=2.0, write=2.0, pool=0.2),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
            trust_env=False,
        ),
    )
    client = DispatcharrClient(DispatcharrSettings(url=url, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    first = client._client
    try:
        for _ in range(3):
            results = await asyncio.gather(
                *(client._request("GET", f"/api/delay/{server_delay_ms}/") for _ in range(6)),
                return_exceptions=True,
            )
            pool_timeouts = sum(isinstance(r, httpx.PoolTimeout) for r in results)
            holders = [r for r in results if not isinstance(r, httpx.PoolTimeout)]
            assert pool_timeouts == 4
            if holder_error is None:
                assert [r.status_code for r in holders] == [200, 200]
            else:
                assert all(isinstance(r, holder_error) for r in holders) and len(holders) == 2
        assert client._client is first
        assert client._last_pool_self_heal is None
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


async def test_cooldown_blocks_a_second_swap_until_it_expires(monkeypatch, clock, caplog):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    with caplog.at_level(logging.WARNING, logger="dispatcharr_client"):
        await _fail(client, 3)
        assert client._client is pools.built[1]
        clock.now += 10.0
        await _fail(client, 6)
        assert client._client is pools.built[1]
        assert len(pools.built) == 2
        clock.now += 300.0
        await _fail(client, 3)
        assert client._client is pools.built[2]
    assert len(_heal_warnings(caplog)) == 2
    await client.close()


async def test_swap_logs_one_warning_that_carries_no_url_or_credentials(monkeypatch, clock, caplog):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    with caplog.at_level(logging.DEBUG, logger="dispatcharr_client"):
        await _fail(client, 3)
    warnings = _heal_warnings(caplog)
    assert len(warnings) == 1
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert _API_KEY not in text
    assert "self-heal.synthetic.invalid" not in text
    await client.close()


# ---------------------------------------------------------------------------
# Swap safety: in-flight requests, concurrency, auth, close
# ---------------------------------------------------------------------------

async def test_in_flight_request_finishes_on_old_client_before_it_closes(monkeypatch, clock):
    gate = asyncio.Event()

    async def handler(request, index, http):
        if request.url.path == "/slow/":
            await gate.wait()
            assert not http.is_closed
        return await _scripted(request, index, http)

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    slow = asyncio.create_task(client._request("GET", "/slow/"))
    await _settle()
    await _fail(client, 3)
    old, new = pools.built
    assert client._client is new
    assert (await client._request("GET", "/ok/")).status_code == 200
    assert pools.served_by[-1] == 1
    await _settle()
    assert not old.is_closed
    gate.set()
    assert (await slow).status_code == 200
    await _settle()
    assert old.is_closed
    assert client._retired == {}
    assert client._leases == {}
    await client.close()


async def test_cancelled_caller_keeps_replaced_client_open_until_cleanup_finishes(monkeypatch, clock):
    """The lease belongs to the exchange, not the caller: a cancelled caller
    returns at once, but its clean-up still runs on the old client."""
    import anyio

    cleanup_gate = asyncio.Event()
    closed_during_cleanup = []

    async def handler(request, index, http):
        try:
            await asyncio.Event().wait()
        except BaseException:
            with anyio.CancelScope(shield=True):
                await cleanup_gate.wait()
                closed_during_cleanup.append(http.is_closed)
            raise

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    caller = asyncio.create_task(client._request("GET", "/slow/"))
    await _settle()
    client._self_heal_pool(clock.now)
    caller.cancel()
    # The caller must return without waiting for the clean-up; bounded so a
    # regression fails here instead of hanging on the gate.
    await asyncio.wait({caller}, timeout=1.0)
    if not caller.done():
        cleanup_gate.set()
        await asyncio.gather(caller, return_exceptions=True)
        pytest.fail("the cancelled caller waited for the exchange's clean-up")
    with pytest.raises(asyncio.CancelledError):
        await caller
    await _settle()
    assert not pools.built[0].is_closed
    cleanup_gate.set()
    await _settle()
    assert closed_during_cleanup == [False]
    assert pools.built[0].is_closed
    await client.close()


async def test_concurrent_requests_across_repeated_swaps_never_use_a_closed_client(monkeypatch, clock):
    monkeypatch.setattr(dispatcharr_client, "POOL_SELF_HEAL_COOLDOWN_SECONDS", 0.0)
    rng = random.Random(1074)
    used_closed = []

    async def handler(request, index, http):
        used_closed.append(http.is_closed)
        await asyncio.sleep(rng.uniform(0, 0.01))
        used_closed.append(http.is_closed)
        return httpx.Response(200, json={})

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    calls = []
    for wave in range(5):
        calls += [asyncio.create_task(client._request("GET", "/ok/")) for _ in range(12)]
        await asyncio.sleep(0.002)
        if wave < 4:
            clock.now += 1.0
            client._self_heal_pool(clock.now)
    responses = await asyncio.gather(*calls)
    await _settle()
    assert [r.status_code for r in responses] == [200] * 60
    assert len(pools.built) == 5
    assert set(pools.served_by) == {0, 1, 2, 3, 4}
    assert used_closed and not any(used_closed)
    assert all(http.is_closed for http in pools.built[:-1])
    assert client._retired == {}
    assert client._leases == {}
    await client.close()


async def test_swap_during_login_keeps_auth_state_and_does_not_deadlock(monkeypatch, clock):
    login_gate = asyncio.Event()
    refreshed = []

    async def handler(request, index, http):
        if request.url.path == "/api/accounts/token/":
            await login_gate.wait()
            return httpx.Response(200, json={"access": "synthetic-access-1", "refresh": "synthetic-refresh"})
        if request.url.path == "/api/accounts/token/refresh/":
            refreshed.append(index)
            return httpx.Response(200, json={"access": "synthetic-access-2"})
        if request.url.path == "/expired/" and request.headers["Authorization"] == "Bearer synthetic-access-1":
            return httpx.Response(401)
        return httpx.Response(200, json={"auth": request.headers["Authorization"]})

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools, jwt=True)
    first = asyncio.create_task(client._request("GET", "/ok/"))
    await _settle()
    assert client._auth_lock.locked()
    client._self_heal_pool(clock.now)
    login_gate.set()
    response = await asyncio.wait_for(first, 2)
    assert response.json() == {"auth": "Bearer synthetic-access-1"}
    assert client.access_token == "synthetic-access-1"
    assert client.refresh_token == "synthetic-refresh"
    # The login ran on the old client; the request after it on the new one.
    assert pools.served_by == [0, 1]
    response = await asyncio.wait_for(client._request("GET", "/expired/"), 2)
    assert response.json() == {"auth": "Bearer synthetic-access-2"}
    assert refreshed == [1]
    await _settle()
    assert pools.built[0].is_closed
    await client.close()


async def test_self_heal_rebuilds_with_the_configured_timeout_and_limits(clock):
    client = DispatcharrClient(DispatcharrSettings(url=_URL, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    client.access_token = "synthetic-kept-token"
    old = client._client
    client._self_heal_pool(clock.now)
    new = client._client
    assert new is not old
    assert new.timeout == old.timeout == httpx.Timeout(30.0)
    # The rebuilt client is pinned like the first one (bead 8mpbh), and the
    # limits reach the pool behind the pinning transport.
    assert isinstance(new._transport, SSRFPinnedTransport)
    pool = dispatcharr_client._pool_of(new)
    # Keep-alive equals the connection cap (bead r7glh).
    assert (pool._max_connections, pool._max_keepalive_connections, pool._keepalive_expiry) == (20, 20, 5.0)
    assert client.access_token == "synthetic-kept-token"
    assert client.base_url == _URL
    await _settle()
    assert old.is_closed
    await client.close()


@pytest.mark.parametrize("replaced", ["transport", "client"])
async def test_self_heal_never_drops_a_transport_or_client_set_after_construction(clock, replaced):
    """A pinned transport (the DBAS sync client's SSRF guard) must survive."""
    def pool_timeout(request):
        raise httpx.PoolTimeout("synthetic pool timeout")

    client = DispatcharrClient(DispatcharrSettings(url=_URL, auth_method="api_key", dispatcharr_api_key=_API_KEY))
    pinned = httpx.MockTransport(pool_timeout)
    if replaced == "transport":
        client._client._transport = pinned
    else:
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=pinned)
    current = client._client
    await _fail(client, 6)
    assert client._client is current
    assert client._client._transport is pinned
    await client.close()


async def test_close_also_closes_a_replaced_pool_still_draining(monkeypatch, clock):
    gate = asyncio.Event()

    async def handler(request, index, http):
        await gate.wait()
        return httpx.Response(200, json={})

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    slow = asyncio.create_task(client._request("GET", "/slow/"))
    await _settle()
    client._self_heal_pool(clock.now)
    await client.close()
    assert all(http.is_closed for http in pools.built)
    assert client._retired == {}
    gate.set()
    await asyncio.gather(slow, return_exceptions=True)


async def test_swap_attempted_while_close_runs_builds_no_new_pool(monkeypatch, clock):
    pools = _Pools(_scripted)
    client = _make_client(monkeypatch, pools)
    client._self_heal_pool(clock.now)
    await _settle()
    old_close_gate = asyncio.Event()
    live = pools.built[1]
    real_aclose = live.aclose

    async def slow_aclose():
        await old_close_gate.wait()
        await real_aclose()

    live.aclose = slow_aclose
    closing = asyncio.create_task(client.close())
    await _settle()
    assert not closing.done()
    clock.now += 10_000.0
    client._self_heal_pool(clock.now)
    old_close_gate.set()
    await closing
    assert len(pools.built) == 2
    assert all(http.is_closed for http in pools.built)


async def test_replaced_pool_is_force_closed_at_the_grace_ceiling(monkeypatch, clock, caplog):
    monkeypatch.setattr(dispatcharr_client, "RETIRED_CLIENT_GRACE_SECONDS", 0.05)
    gate = asyncio.Event()

    async def handler(request, index, http):
        await gate.wait()
        return httpx.Response(200, json={})

    pools = _Pools(handler)
    client = _make_client(monkeypatch, pools)
    slow = asyncio.create_task(client._request("GET", "/slow/"))
    await _settle()
    with caplog.at_level(logging.WARNING, logger="dispatcharr_client"):
        client._self_heal_pool(clock.now)
        await asyncio.sleep(0.1)
        await _settle()
    assert pools.built[0].is_closed
    assert any("still in flight" in r.getMessage() for r in caplog.records)
    gate.set()
    await asyncio.gather(slow, return_exceptions=True)
    await client.close()
