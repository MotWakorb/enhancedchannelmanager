"""Cancelled Dispatcharr requests must give their pool slot back (GH #1074, xc5l9).

httpcore guards its connection clean-up with an anyio shield, and anyio's
shield only blocks anyio's own cancellation. A plain asyncio cancellation
(``asyncio.wait_for``, ``asyncio.timeout``, ``Task.cancel()``) that lands while
httpcore is releasing a connection interrupts that release, and the connection
stays marked active for good. Once every slot is held that way, each request
fails with ``PoolTimeout`` until ECM restarts.

These tests use a real httpcore pool held to one or two connections and a
loopback HTTP server, so a lost slot is visible as a ``PoolTimeout`` on the
next request. No recorded payloads, no live Dispatcharr.
"""

import asyncio
import random
from contextlib import asynccontextmanager

import httpx
import pytest

import dispatcharr_client
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from security.stream_outbound import SSRFPinnedTransport


# How many event-loop steps apart the two cancellations land. The window in
# which a plain asyncio cancellation breaks httpcore's clean-up is a couple of
# steps wide, and where it sits depends on the call path, so each test sweeps
# a range rather than betting on one offset.
_CANCEL_GAPS = range(0, 8)
_ROUNDS_PER_GAP = 3
# Loop steps a call gets, once its response headers are read, to read the
# stalled body's first bytes (already in the socket) and block for the rest.
# Extra steps are harmless: nothing else arrives until the call is cancelled.
_BODY_READ_STEPS = 50


async def _serve(reader, writer):
    """Minimal HTTP/1.1 server: /slowbody/ starts a body then stalls, else ``{}``."""
    _HANDLERS.add(asyncio.current_task())
    try:
        while True:
            line = await reader.readline()
            if not line:
                return
            path = line.split()[1].decode().split("?")[0]
            while (await reader.readline()) not in (b"\r\n", b""):
                pass
            if path.endswith("/slowbody/"):
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 100000\r\n\r\n[" + b" " * 16
                )
                await writer.drain()
                await asyncio.sleep(3600)
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 2\r\n\r\n{}"
                )
                await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        _HANDLERS.discard(asyncio.current_task())
        writer.close()


_HANDLERS: set = set()
# The event the client's response hook sets once a call has read its response
# headers, so a test can cancel a request known to be reading its body rather
# than guessing a delay.
_HEADERS_READ: dict = {}


async def _on_response(response):
    headers_read = _HEADERS_READ.get("event")
    if headers_read is not None:
        headers_read.set()


@pytest.fixture(autouse=True)
async def _no_leftovers():
    """Fail a test that leaves a child exchange or a server handler running."""
    _HEADERS_READ.clear()
    yield
    for _ in range(50):
        if not dispatcharr_client._BACKGROUND_TASKS and not _HANDLERS:
            break
        await asyncio.sleep(0.01)
    assert not dispatcharr_client._BACKGROUND_TASKS, "child exchanges still running after the test"
    assert not _HANDLERS, "loopback server handlers still running after the test"
    _HEADERS_READ.clear()


@asynccontextmanager
async def _loopback_client(max_connections: int):
    server = await asyncio.start_server(_serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = DispatcharrClient(DispatcharrSettings(
        url=f"http://127.0.0.1:{port}",
        auth_method="api_key",
        dispatcharr_api_key="synthetic-pool-key",
    ))
    await client._client.aclose()
    # Built on the pinned transport the client uses (bead 8mpbh), so the
    # cancellation paths and the prune are exercised through it.
    limits = httpx.Limits(max_connections=max_connections, max_keepalive_connections=1)
    client._client = httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, pool=0.5),
        transport=SSRFPinnedTransport(
            inner_factory=lambda: httpx.AsyncHTTPTransport(limits=limits, trust_env=False),
        ),
        trust_env=False,
        event_hooks={"response": [_on_response]},
    )
    try:
        yield client
    finally:
        await client.close()
        server.close()
        for handler in list(_HANDLERS):
            handler.cancel()
        await server.wait_closed()


def _active_connections(client: DispatcharrClient) -> int:
    pool = dispatcharr_client._pool_of(client._client)
    return sum(1 for conn in pool.connections if not conn.is_idle() and not conn.is_closed())


def _start_reading_call(make_call) -> asyncio.Task:
    _HEADERS_READ["event"] = asyncio.Event()
    return asyncio.create_task(make_call())


async def _until_reading_body(task: asyncio.Task) -> None:
    """Wait until ``task`` has read its response headers and first body bytes.

    No tight wall-clock bound: a 2 s timeout here was what a starved runner
    hit (bead h0tnb). The call's own httpx timeouts end the wait; a call that
    ends first, e.g. with ``PoolTimeout`` behind a stranded slot, fails the
    test with its own error. The 60 s bound is only a hang guard, far above
    those 5 s timeouts, and cancels the call before failing.
    """
    headers_read = asyncio.ensure_future(_HEADERS_READ["event"].wait())
    try:
        done, _ = await asyncio.wait(
            {headers_read, task}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        headers_read.cancel()
    if not done:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail(f"no response headers and no end to the call after 60 s: {task!r}")
    if not _HEADERS_READ["event"].is_set():
        pytest.fail(f"the call ended before its response headers arrived: {task!r}")
    for _ in range(_BODY_READ_STEPS):
        await asyncio.sleep(0)


async def _drain_exchanges() -> None:
    """Wait for every child exchange (and clean-up it spawned) to be reaped.

    Polls the set rather than awaiting its tasks: the reaper is what empties
    it, and nothing here adds callbacks to the tasks it watches. The 30 s
    bound is only a hang guard, far above any call's own 5 s httpx timeouts;
    the wait itself ends as soon as the exchanges do.
    """
    loop = asyncio.get_running_loop()
    give_up = loop.time() + 30
    steps = 0
    while dispatcharr_client._BACKGROUND_TASKS:
        assert loop.time() < give_up, f"child exchanges never finished: {dispatcharr_client._BACKGROUND_TASKS}"
        steps += 1
        await asyncio.sleep(0 if steps < 100 else 0.005)


async def _cancel_twice(client: DispatcharrClient, make_call, gap: int) -> None:
    """Start a call, let it reach the stalled body, then cancel it twice.

    The slot must be free once the call's clean-up has finished: checked each
    round, before the next call queues for it.
    """
    task = _start_reading_call(make_call)
    await _until_reading_body(task)
    task.cancel()
    for _ in range(gap):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _drain_exchanges()
    assert _active_connections(client) == 0, "the cancelled call stranded its pool slot"


async def _settle() -> None:
    # Clean-up the cancelled call kicked off may still be finishing.
    for _ in range(20):
        await asyncio.sleep(0)
    await _drain_exchanges()


async def _assert_pool_serves(client: DispatcharrClient) -> None:
    assert _active_connections(client) == 0
    response = await client._request("GET", "/api/core/version/")
    assert response.status_code == 200


@pytest.mark.parametrize("gap", _CANCEL_GAPS)
async def test_repeated_cancellation_of_request_does_not_strand_pool_slot(gap):
    async with _loopback_client(max_connections=1) as client:
        for _ in range(_ROUNDS_PER_GAP):
            await _cancel_twice(client, lambda: client._request("GET", "/api/slowbody/"), gap)
        await _settle()
        await _assert_pool_serves(client)


@pytest.mark.parametrize("gap", _CANCEL_GAPS)
async def test_repeated_cancellation_of_bounded_epg_read_does_not_strand_pool_slot(gap):
    async with _loopback_client(max_connections=1) as client:
        for _ in range(_ROUNDS_PER_GAP):
            await _cancel_twice(
                client,
                lambda: client._get_json_bounded(
                    "/api/slowbody/", params={}, max_bytes=1_000_000
                ),
                gap,
            )
        await _settle()
        await _assert_pool_serves(client)


@pytest.mark.parametrize("gap", _CANCEL_GAPS)
async def test_repeated_cancellation_of_readiness_ping_does_not_strand_pool_slot(gap):
    async with _loopback_client(max_connections=1) as client:
        client.base_url = client.base_url + "/api/slowbody/"
        for _ in range(_ROUNDS_PER_GAP):
            await _cancel_twice(client, client.ping, gap)
        client.base_url = client.base_url.removesuffix("/api/slowbody/")
        await _settle()
        await _assert_pool_serves(client)


async def test_wait_for_timeouts_on_many_requests_leave_pool_size_unchanged():
    """Mass wait_for cancellation (the Black Screen Scan pattern) keeps every slot."""
    async with _loopback_client(max_connections=2) as client:
        calls = [
            asyncio.wait_for(client._request("GET", "/api/slowbody/"), timeout=0.05)
            for _ in range(10)
        ]
        results = await asyncio.gather(*calls, return_exceptions=True)
        assert all(isinstance(r, asyncio.TimeoutError) for r in results)
        await _settle()
        await _assert_pool_serves(client)
        # Both slots still usable at once.
        both = await asyncio.gather(
            client._request("GET", "/api/core/version/"),
            client._request("GET", "/api/core/version/"),
        )
        assert [r.status_code for r in both] == [200, 200]


@pytest.mark.parametrize("gap", _CANCEL_GAPS)
async def test_cancelling_a_holder_and_a_queued_request_together_leaves_no_orphan(gap):
    """The holder's clean-up hands its slot to the queued request as a fresh,
    not-yet-connected connection; cancelling that request before it runs must
    not leave the connection holding the slot (found by a full-file run)."""
    async with _loopback_client(max_connections=1) as client:
        for _ in range(_ROUNDS_PER_GAP):
            holder = _start_reading_call(lambda: client._request("GET", "/api/slowbody/"))
            await _until_reading_body(holder)
            queued = asyncio.create_task(client._request("GET", "/api/core/version/"))
            for _ in range(5):
                await asyncio.sleep(0)
            holder.cancel()
            for _ in range(gap):
                await asyncio.sleep(0)
            queued.cancel()
            results = await asyncio.gather(holder, queued, return_exceptions=True)
            assert all(isinstance(r, asyncio.CancelledError) for r in results)
            await _settle()
        assert dispatcharr_client._pool_of(client._client).connections == []
        await _assert_pool_serves(client)


async def test_random_cancellations_and_truncated_bodies_keep_server_connections_bounded(monkeypatch):
    """Behavioural guard for the prune's ownership check: under waves of
    concurrent requests with random cancellations and truncated bodies, the
    server never sees many more connections than the pool limit, and the pool
    ends with no orphans. A prune that dropped connections still in use
    would let the pool open new ones on top of them without bound."""
    rng = random.Random(1074)
    max_connections = 3
    state = {"live": 0, "peak": 0}
    handlers: set = set()

    async def serve(reader, writer):
        handlers.add(asyncio.current_task())
        state["live"] += 1
        state["peak"] = max(state["peak"], state["live"])
        try:
            # A delay before serving widens the window a new connection
            # spends unconnected.
            await asyncio.sleep(rng.choice([0, 0.003, 0.01]))
            while True:
                line = await reader.readline()
                if not line:
                    return
                path = line.split()[1].decode()
                while (await reader.readline()) not in (b"\r\n", b""):
                    pass
                await asyncio.sleep(rng.choice([0, 0.001, 0.005, 0.02]))
                if "truncated" in path:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{")
                    await writer.drain()
                    return
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            state["live"] -= 1
            handlers.discard(asyncio.current_task())
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    client = DispatcharrClient(DispatcharrSettings(
        url=url, auth_method="api_key", dispatcharr_api_key="synthetic-pool-key",
    ))
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        timeout=httpx.Timeout(0.5, pool=0.5),
        limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=1),
        trust_env=False,
    )
    pool = dispatcharr_client._pool_of(client._client)

    async def one():
        path = "/api/truncated/" if rng.random() < 0.2 else "/api/core/version/"
        task = asyncio.create_task(client._request("GET", path))
        for _ in range(rng.randint(0, 12)):
            await asyncio.sleep(0)
        if rng.random() < 0.4:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    try:
        for _ in range(25):
            await asyncio.gather(*(one() for _ in range(8)))
        await _settle()
        assigned = {id(r.connection) for r in pool._requests if r.connection is not None}
        orphans = [
            c for c in pool._connections
            if c._connection is None and not c._connect_failed and id(c) not in assigned
        ]
        assert orphans == []
        # Sockets the pool has let go of close a little after it opens their
        # replacements, so the server can briefly see more than the limit.
        # Measured at a limit of 3: peak 5-6 over 25 runs with the prune as
        # shipped, 37 in 10 of 10 runs without its ownership check. 3x the
        # limit sits well clear of both.
        assert state["peak"] <= 3 * max_connections, f"peak={state['peak']}"
        await _assert_pool_serves(client)
    finally:
        await client.close()
        server.close()
        for handler in list(handlers):
            handler.cancel()
        await server.wait_closed()


async def test_prune_removes_only_never_used_connections_no_request_owns():
    """Pins the httpcore internals the prune relies on, so an upgrade that
    changes them fails here instead of silently disabling the prune."""
    async with _loopback_client(max_connections=2) as client:
        pool = dispatcharr_client._pool_of(client._client)
        import httpcore

        core_origin = httpcore.URL(client.base_url).origin
        orphan = pool.create_connection(core_origin)
        owned = pool.create_connection(core_origin)
        pool._connections.extend([orphan, owned])
        owner = httpcore._async.connection_pool.AsyncPoolRequest(
            httpcore.Request("GET", client.base_url + "/api/core/version/")
        )
        owner.assign_to_connection(owned)
        pool._requests.append(owner)

        assert dispatcharr_client._prune_orphaned_connections(client._client) == 1
        assert pool._connections == [owned]
        pool._requests.remove(owner)
        assert dispatcharr_client._prune_orphaned_connections(client._client) == 1
        assert pool._connections == []
        await _assert_pool_serves(client)


async def test_cancelled_caller_raises_promptly_while_cleanup_finishes():
    async with _loopback_client(max_connections=1) as client:
        task = asyncio.create_task(client._request("GET", "/api/slowbody/"))
        await asyncio.sleep(0.03)
        loop = asyncio.get_running_loop()
        started = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert loop.time() - started < 0.5
        await _settle()
        await _assert_pool_serves(client)
