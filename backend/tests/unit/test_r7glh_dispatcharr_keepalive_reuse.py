"""Concurrent Dispatcharr requests reuse pooled connections (bead r7glh).

The client's pool allowed 20 connections but kept only 5 alive between
requests, so at 20-way concurrency 15 of every 20 connections were closed on
release and reopened on the next request: about one TCP connection per request
(measured in 8mpbh: ~4000 connections for 4000 requests). The pool now keeps
alive as many connections as it may open.

The proof is a count, not a timing: a loopback server counts the TCP
connections it accepts while the real client (its own pool, through the pinned
transport, as production builds it) sends several rounds of 20 concurrent
requests. The server answers a round only once all 20 are in flight, so every
round needs 20 connections at once. No live Dispatcharr.
"""
import asyncio

import pytest

import dispatcharr_client
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient

CONCURRENCY = 20
ROUNDS = 4


class _CountingServer:
    """HTTP/1.1 keep-alive server that counts accepted connections."""

    def __init__(self, concurrency: int):
        self.accepted = 0
        self.requests = 0
        self._concurrency = concurrency
        self._waiting = 0
        self._release = asyncio.Event()
        self._handlers: set = set()

    async def serve(self, reader, writer):
        self.accepted += 1
        self._handlers.add(asyncio.current_task())
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                while (await reader.readline()) not in (b"\r\n", b""):
                    pass
                self.requests += 1
                await self._barrier()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 2\r\n\r\n[]"
                )
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._handlers.discard(asyncio.current_task())
            writer.close()

    async def _barrier(self) -> None:
        """Hold each request until a whole round is in flight at once."""
        release = self._release
        self._waiting += 1
        if self._waiting == self._concurrency:
            self._waiting = 0
            self._release = asyncio.Event()
            release.set()
        await release.wait()

    def cancel_handlers(self) -> None:
        for handler in list(self._handlers):
            handler.cancel()


@pytest.mark.asyncio
async def test_the_pool_keeps_alive_every_connection_it_may_open():
    limits = dispatcharr_client._POOL_LIMITS
    assert limits.max_keepalive_connections == limits.max_connections == CONCURRENCY


@pytest.mark.asyncio
async def test_concurrent_rounds_reuse_their_connections():
    counting = _CountingServer(CONCURRENCY)
    server = await asyncio.start_server(counting.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = DispatcharrClient(DispatcharrSettings(
        url=f"http://127.0.0.1:{port}",
        auth_method="api_key",
        dispatcharr_api_key="synthetic-r7glh-pool-key",
    ))
    try:
        for _ in range(ROUNDS):
            # Catastrophic bound only: a round that cannot get 20 connections
            # at once would otherwise wait on the barrier forever.
            responses = await asyncio.wait_for(
                asyncio.gather(*(
                    client._request("GET", "/api/channels/groups/") for _ in range(CONCURRENCY)
                )),
                timeout=30,
            )
            assert [r.status_code for r in responses] == [200] * CONCURRENCY
    finally:
        await client.close()
        server.close()
        counting.cancel_handlers()
        await server.wait_closed()

    assert counting.requests == ROUNDS * CONCURRENCY
    # The first round opens 20; later rounds reuse them. With 5 kept alive,
    # each later round reopened 15 (65 in all for 4 rounds).
    assert counting.accepted == CONCURRENCY
