"""Shared stubs for the per-request outbound-pin tests (beads cl8z5 and 8mpbh).

The clients under test connect through
``security.stream_outbound.SSRFPinnedTransport``: one lookup per request under
the live ``ssrf_outbound_mode``, every record checked, then a connection to the
checked address. These stubs keep that testable with no real DNS and no real
socket:

* :class:`Resolver` replaces ``security.ssrf._resolve`` with scripted answers;
* the ``sockets`` fixture replaces the socket layer (``httpx.AsyncHTTPTransport``)
  with a recorder, so "no socket to the private address" is read off what the
  recorder saw;
* the ``mode`` fixture is the live outbound mode.

Usage::

    from tests._outbound_pin_harness import install_resolver, mode, sockets  # noqa: F401 -- fixtures
"""
from __future__ import annotations

import ipaddress
from types import SimpleNamespace

import httpx
import pytest

import config
from security import stream_outbound


class Resolver:
    """Scripted stand-in for ``security.ssrf._resolve``.

    Each lookup takes the next answer; the last answer repeats. An answer is a
    list of address strings or an exception to raise.
    """

    def __init__(self, *answers):
        self.answers = list(answers)
        self.lookups: list[str] = []

    def __call__(self, host, port):
        self.lookups.append(host)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return [ipaddress.ip_address(a) for a in answer]


def install_resolver(monkeypatch, *answers) -> Resolver:
    """Install a :class:`Resolver` with ``answers`` as the SSRF chokepoint's resolver."""
    resolver = Resolver(*answers)
    monkeypatch.setattr("security.ssrf._resolve", resolver)
    return resolver


@pytest.fixture
def sockets(monkeypatch):
    """Replace the socket layer with a recorder; return what it saw.

    Both names are patched: ``httpx.AsyncHTTPTransport`` is what the pinned
    transport builds, and ``httpx._client.AsyncHTTPTransport`` is what a plain
    ``httpx.AsyncClient`` builds, so a red check against unpinned code never
    leaves the host either. ``built`` holds the keyword arguments of every
    socket-layer transport built (TLS verification, pool limits).
    """
    seen: list[httpx.Request] = []
    built: list[dict] = []
    body = {"value": "[]", "status": 200, "headers": {}}

    class Recorder(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)

        async def handle_async_request(self, request):
            seen.append(request)
            return httpx.Response(
                body["status"], text=body["value"], headers=body["headers"], request=request,
            )

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Recorder)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Recorder)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    return SimpleNamespace(requests=seen, built=built, body=body)


@pytest.fixture
def mode(monkeypatch):
    """The live ``ssrf_outbound_mode`` setting; assign ``mode.value`` to change it."""
    box = SimpleNamespace(value="lan_friendly")
    monkeypatch.setattr(
        config, "get_settings", lambda: SimpleNamespace(ssrf_outbound_mode=box.value),
    )
    return box
