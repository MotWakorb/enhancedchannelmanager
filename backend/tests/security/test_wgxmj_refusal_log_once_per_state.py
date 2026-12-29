"""A Dispatcharr outbound refusal is logged once per run, per source (bead wgxmj).

While the outbound address policy refused the Dispatcharr address, every
attempt logged a WARNING: the REST client on each request (the bandwidth poll
asks every few seconds), and the ``channel_stats`` WebSocket on each reconnect,
twice (the refusal, then the loop's generic connection error). Now each source
logs the first refusal of a run at WARNING with the chokepoint's reason, the
repeats at DEBUG, and an INFO line when the run ends (a REST request succeeds,
or a WebSocket connect passes the policy). The REST client and the WebSocket keep separate state, so one does not hide the
other's first warning.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

import asyncio
import logging
import re

import pytest

from security.ssrf import OutboundRefusedError
from tests._outbound_pin_harness import (  # noqa: F401 -- mode, socket_guard and sockets are fixtures
    install_resolver,
    mode,
    socket_guard,
    sockets,
)
from tests.security.test_8mpbh_dispatcharr_client_outbound_pin import (
    HOST,
    PUBLIC_IP,
    _api_key_client,
    _Connect,
    _subscriber,
)

DENIED = "169.254.169.254"
LAN = "172.18.0.5"


@pytest.fixture(autouse=True)
def _no_socket_leaves_the_host(socket_guard):
    """Every test here fails on a real connection to a non-loopback address."""


@pytest.fixture(autouse=True)
def _no_dns_retry_wait(monkeypatch):
    monkeypatch.setattr("security.stream_outbound.DNS_RETRY_DELAYS", (0.0, 0.0))


def _refusal_lines(caplog, logger_name: str) -> list[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == logger_name and "refused" in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_the_rest_client_warns_once_per_run_of_refusals(monkeypatch, caplog, sockets, mode):
    caplog.set_level(logging.DEBUG, logger="dispatcharr_client")
    install_resolver(monkeypatch, [DENIED], [DENIED], [DENIED], [PUBLIC_IP], [DENIED])
    client = _api_key_client()
    try:
        for _ in range(3):
            with pytest.raises(OutboundRefusedError):
                await client.get_channel_groups()
        await client.get_channel_groups()
        with pytest.raises(OutboundRefusedError):
            await client.get_channel_groups()
    finally:
        await client.close()

    levels = [level for level, _ in _refusal_lines(caplog, "dispatcharr_client")]
    assert levels == ["WARNING", "DEBUG", "DEBUG", "INFO", "WARNING"]
    warning = _refusal_lines(caplog, "dispatcharr_client")[0][1]
    assert "refused before connecting" in warning
    # The chokepoint's reason (host and refusal) stays in the first line.
    assert re.search(r"Host '([^']+)' resolves to denied address", warning).group(1) == HOST


@pytest.mark.asyncio
async def test_a_client_that_was_never_refused_logs_no_clear_line(monkeypatch, caplog, sockets, mode):
    caplog.set_level(logging.DEBUG, logger="dispatcharr_client")
    install_resolver(monkeypatch, [PUBLIC_IP])
    client = _api_key_client()
    try:
        await client.get_channel_groups()
        await client.get_channel_groups()
    finally:
        await client.close()

    assert _refusal_lines(caplog, "dispatcharr_client") == []


async def _run_subscriber(monkeypatch, sub, connect: _Connect) -> None:
    """Run ``sub.run()`` with no backoff wait, stopping after a real connect."""
    monkeypatch.setattr(sub, "_next_backoff", lambda: 0.0)

    def factory(url, **kwargs):
        sub._running = False
        return connect(url, **kwargs)

    sub._connect_factory = factory
    await asyncio.wait_for(sub.run(), timeout=10)


@pytest.mark.asyncio
async def test_the_websocket_warns_once_per_run_and_logs_the_end(monkeypatch, caplog, mode):
    caplog.set_level(logging.DEBUG, logger="channel_stats_subscriber")
    install_resolver(monkeypatch, [DENIED], [DENIED], [DENIED], [LAN])
    connect = _Connect()
    sub = _subscriber(f"http://{HOST}:9191", connect)

    await _run_subscriber(monkeypatch, sub, connect)

    assert len(connect.calls) == 1
    levels = [level for level, _ in _refusal_lines(caplog, "channel_stats_subscriber")]
    assert levels == ["WARNING", "DEBUG", "DEBUG", "INFO"]
    ws_records = [r for r in caplog.records if r.name == "channel_stats_subscriber"]
    # The loop's generic error line does not repeat the refusal at WARNING.
    assert not [r for r in ws_records
                if r.levelno >= logging.WARNING and "connection error" in r.getMessage()]
    # Nor does the reconnect line, once per attempt, while refused.
    assert not [r for r in ws_records
                if r.levelno >= logging.INFO and "reconnecting" in r.getMessage()]


@pytest.mark.asyncio
async def test_rest_and_websocket_keep_separate_refusal_state(monkeypatch, caplog, sockets, mode):
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, [DENIED])
    client = _api_key_client()
    connect = _Connect()
    sub = _subscriber(f"http://{HOST}:9191", connect)
    try:
        with pytest.raises(OutboundRefusedError):
            await client.get_channel_groups()
        with pytest.raises(OutboundRefusedError):
            await sub._connect_and_read()
    finally:
        await client.close()

    assert [level for level, _ in _refusal_lines(caplog, "dispatcharr_client")] == ["WARNING"]
    assert [level for level, _ in _refusal_lines(caplog, "channel_stats_subscriber")] == ["WARNING"]
