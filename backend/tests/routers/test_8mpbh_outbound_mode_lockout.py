"""Tightening the outbound mode cannot cut ECM off from a configured server (bead 8mpbh, S1).

Bead 8mpbh made ``ssrf_outbound_mode`` govern every Dispatcharr connection,
Dispatcharr login included, as cl8z5 did for Emby, Plex and Jellyfin. Switching
"Where backups can be sent" to Public internet only while Dispatcharr is at
``http://dispatcharr:9191`` (a Docker network address) would then cut ECM off
from Dispatcharr, and with local login disabled nobody could log back in to
undo it. ``PATCH /api/settings/security`` now checks the saved addresses under
the new mode first and refuses, saving nothing, when one would be blocked.

No real DNS: ``security.ssrf._resolve`` answers from a per-host table.
"""
from __future__ import annotations

import ipaddress
import socket
from unittest.mock import patch

import pytest

from config import DispatcharrSettings

LAN = "172.18.0.5"
PUBLIC = "93.184.216.34"


def _settings(**overrides) -> DispatcharrSettings:
    values = {
        "url": "http://dispatcharr:9191",
        "ssrf_outbound_mode": "lan_friendly",
        "emby_enabled": False,
        "emby_base_url": "",
        "plex_enabled": False,
        "plex_base_url": "",
        "jellyfin_enabled": False,
        "jellyfin_base_url": "",
    }
    values.update(overrides)
    return DispatcharrSettings(**values)


@pytest.fixture
def dns(monkeypatch):
    """Answer lookups from ``dns.table`` (host -> address or exception); record them."""
    class Table:
        table: dict = {}
        lookups: list = []

        def __call__(self, host, port):
            self.lookups.append(host)
            answer = self.table[host]
            if isinstance(answer, BaseException):
                raise answer
            return [ipaddress.ip_address(answer)]

    resolver = Table()
    resolver.table, resolver.lookups = {}, []
    monkeypatch.setattr("security.ssrf._resolve", resolver)
    return resolver


async def _patch_mode(async_client, settings, mode):
    saved = []
    with patch("routers.settings.get_settings", return_value=settings), \
         patch("routers.settings.save_settings", side_effect=saved.append), \
         patch("routers.settings.clear_settings_cache"):
        response = await async_client.patch(
            "/api/settings/security", json={"ssrf_outbound_mode": mode},
        )
    return response, saved


@pytest.mark.asyncio
async def test_tightening_is_refused_when_it_would_cut_off_servers_and_nothing_is_saved(
    async_client, dns,
):
    dns.table.update({"dispatcharr": LAN, "emby": LAN, "plex.example.com": PUBLIC})
    settings = _settings(
        emby_enabled=True, emby_base_url="http://emby:8096",
        plex_enabled=True, plex_base_url="https://plex.example.com",
    )

    response, saved = await _patch_mode(async_client, settings, "public_only")

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Public internet only would block ECM from reaching Dispatcharr and Emby: "
        "their saved addresses are on your local network. Change those addresses first."
    )
    assert saved == []
    assert settings.ssrf_outbound_mode == "lan_friendly"
    # No address or URL in the answer.
    for value in (LAN, "dispatcharr:9191", "emby:8096"):
        assert value not in response.text


@pytest.mark.asyncio
async def test_one_blocked_server_is_named_in_the_singular(async_client, dns):
    dns.table.update({"dispatcharr": LAN})

    response, saved = await _patch_mode(async_client, _settings(), "public_only")

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Public internet only would block ECM from reaching Dispatcharr: its saved "
        "address is on your local network. Change that address first."
    )
    assert saved == []


@pytest.mark.asyncio
async def test_tightening_is_allowed_when_every_saved_address_is_public(async_client, dns):
    dns.table.update({"dispatcharr.example.com": PUBLIC, "jellyfin.example.com": PUBLIC})
    settings = _settings(
        url="https://dispatcharr.example.com",
        jellyfin_enabled=True, jellyfin_base_url="https://jellyfin.example.com",
    )

    response, saved = await _patch_mode(async_client, settings, "public_only")

    assert response.status_code == 200, response.json()
    assert response.json() == {"ssrf_outbound_mode": "public_only"}
    assert [s.ssrf_outbound_mode for s in saved] == ["public_only"]
    assert sorted(dns.lookups) == ["dispatcharr.example.com", "jellyfin.example.com"]


@pytest.mark.asyncio
async def test_a_disabled_integration_is_not_checked(async_client, dns):
    # A disabled integration makes no connections, so it cannot be cut off.
    dns.table.update({"dispatcharr.example.com": PUBLIC})
    settings = _settings(
        url="https://dispatcharr.example.com", emby_enabled=False, emby_base_url="http://emby:8096",
    )

    response, saved = await _patch_mode(async_client, settings, "public_only")

    assert response.status_code == 200
    assert dns.lookups == ["dispatcharr.example.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("errno", [socket.EAI_NONAME, socket.EAI_AGAIN], ids=["EAI_NONAME", "EAI_AGAIN"])
async def test_a_lookup_failure_does_not_block_the_change(async_client, dns, errno):
    # ECM cannot know what a name that does not resolve will answer later.
    dns.table.update({"dispatcharr": socket.gaierror(errno, "synthetic")})

    response, saved = await _patch_mode(async_client, _settings(), "public_only")

    assert response.status_code == 200, response.json()
    assert [s.ssrf_outbound_mode for s in saved] == ["public_only"]


@pytest.fixture
def mode_checks(monkeypatch):
    """Record each address check's mode and outcome, in the order they ran.

    The lockout check looks the name up once per mode. The resolver below
    answers by call order, so this record pins which mode met which answer:
    a reordering of the two checks fails the test instead of passing it.
    """
    from security import stream_outbound
    from security.ssrf import SSRFError

    real = stream_outbound.validate_outbound_target
    record: list = []

    async def checked(url, mode=None, **kwargs):
        try:
            target = await real(url, mode, **kwargs)
        except SSRFError as exc:
            record.append((mode.value, type(exc).__name__))
            raise
        record.append((mode.value, "allowed"))
        return target

    monkeypatch.setattr(stream_outbound, "validate_outbound_target", checked)
    return record


def _answers_in_turn(monkeypatch, *answers):
    """A resolver giving each lookup the next answer (an address or an exception)."""
    queue = list(answers)

    def resolve(host, port):
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return [ipaddress.ip_address(answer)]

    monkeypatch.setattr("security.ssrf._resolve", resolve)
    return queue


@pytest.mark.asyncio
async def test_a_lookup_that_fails_only_under_the_stricter_mode_does_not_block(
    async_client, monkeypatch, mode_checks,
):
    """Bead 2u1yb. public_only's lookup fails, and the current mode's lookup
    would answer with a LAN address. A lookup failure is unknown, not a
    refusal, so nothing is cut off, the current mode is not even checked, and
    the change is saved. Counting the failure as a refusal would go on to the
    current mode's check, find the LAN address allowed and read Dispatcharr as
    cut off; with a failure in both modes (the test above) the two readings
    agree, so only this case tells them apart."""
    queue = _answers_in_turn(
        monkeypatch, socket.gaierror(socket.EAI_NONAME, "synthetic"), LAN,
    )

    response, saved = await _patch_mode(async_client, _settings(), "public_only")

    assert mode_checks == [("public_only", "DNSResolutionError")]
    assert queue == [LAN]
    assert response.status_code == 200, response.json()
    assert [s.ssrf_outbound_mode for s in saved] == ["public_only"]


@pytest.mark.asyncio
async def test_a_lookup_that_fails_only_under_the_current_mode_does_not_block(
    async_client, monkeypatch, mode_checks,
):
    """The other half of the rule: the stricter mode refuses the LAN answer, the
    current mode's lookup fails. Unknown under the current mode is not
    "allowed", so the change does not count as cutting the server off."""
    queue = _answers_in_turn(
        monkeypatch, LAN, socket.gaierror(socket.EAI_NONAME, "synthetic"),
    )

    response, saved = await _patch_mode(async_client, _settings(), "public_only")

    assert mode_checks == [
        ("public_only", "SSRFError"),
        ("lan_friendly", "DNSResolutionError"),
    ]
    assert queue == []
    assert response.status_code == 200, response.json()
    assert [s.ssrf_outbound_mode for s in saved] == ["public_only"]


@pytest.mark.asyncio
async def test_a_server_already_refused_under_the_current_mode_does_not_block(async_client, dns):
    # The change does not cut off what the current mode already refuses.
    dns.table.update({"dispatcharr": "169.254.169.254"})

    response, saved = await _patch_mode(async_client, _settings(), "public_only")

    assert response.status_code == 200
    assert len(saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["fd12:3456:789a::5", "http://[fd00::9]:9191"])
async def test_a_dispatcharr_on_an_ipv6_unique_local_address_blocks_tightening(
    async_client, dns, address,
):
    # Bead m1s9w: ULA is the home network, allowed under lan_friendly and
    # refused under public_only, so switching would cut ECM off.
    if address.startswith("http://"):
        settings = _settings(url=address)
    else:
        dns.table.update({"dispatcharr": address})
        settings = _settings()

    response, saved = await _patch_mode(async_client, settings, "public_only")

    assert response.status_code == 400
    assert "Dispatcharr" in response.json()["detail"]
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("current,wanted", [
    ("public_only", "lan_friendly"),
    ("public_only", "public_only"),
    ("lan_friendly", "lan_friendly"),
])
async def test_loosening_or_keeping_the_mode_is_not_checked(async_client, dns, current, wanted):
    dns.table.update({"dispatcharr": LAN})

    response, saved = await _patch_mode(
        async_client, _settings(ssrf_outbound_mode=current), wanted,
    )

    assert response.status_code == 200
    assert [s.ssrf_outbound_mode for s in saved] == [wanted]
    assert dns.lookups == []
