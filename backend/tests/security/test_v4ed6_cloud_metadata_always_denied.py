"""Cloud host-service addresses outside 169.254/16 are always denied (bead v4ed6).

``169.254.0.0/16`` (AWS, GCP, Azure IMDS, DigitalOcean, Hetzner, OpenStack,
Oracle OCI) and the IPv6 metadata addresses (AWS ``fd00:ec2::254``, GCP
``fd20:ce::254``; inside ULA, denied as exact /128s since bead m1s9w moved
``fc00::/7`` into the LAN band) were already denied in both modes. Three cloud host-service
addresses fall outside those ranges:

* ``100.100.100.200``: Alibaba Cloud ECS metadata, which serves RAM-role STS
  credentials. It is in RFC 6598 ``100.64/10``, which ``lan_friendly``
  allows, so a redirect there was followed with 200.
* ``168.63.129.16``: Azure WireServer (the host's virtual IP for the guest
  agent, VM extension settings and health probes). It is a public address,
  so both modes allowed it.
* ``192.0.0.192``: Oracle Cloud Classic metadata. It is in ``192.0.0.0/24``
  (IETF protocol assignments), already refused by the not-global backstop;
  listing it makes the denial independent of the stdlib's ``is_global``
  table.

Each is denied as an exact /32. ``100.64/10`` stays allowed under
``lan_friendly``: Tailscale gives peers addresses there, and its MagicDNS
resolver is ``100.100.100.100``.
"""
from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from security import ssrf, stream_outbound
from security.ssrf import PublicToLanRedirectError, SSRFError, SSRFMode, validate_outbound_url
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

BOTH_MODES = [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY]
METADATA = ["100.100.100.200", "168.63.129.16", "192.0.0.192"]
MAPPED = [
    "::ffff:100.100.100.200",   # IPv4-mapped
    "2002:6464:64c8::",          # 6to4 of 100.100.100.200
    "::ffff:168.63.129.16",
    "2002:a83f:8110::",          # 6to4 of 168.63.129.16
    "::ffff:192.0.0.192",
]


def _url(address: str) -> str:
    host = f"[{address}]" if ":" in address else address
    return f"http://{host}/latest/meta-data/"


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", METADATA + MAPPED)
def test_metadata_address_literal_is_denied_in_both_modes(address, mode):
    with pytest.raises(SSRFError):
        validate_outbound_url(_url(address), mode)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", METADATA + MAPPED)
def test_name_resolving_to_a_metadata_address_is_denied_in_both_modes(address, mode):
    with patch.object(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(address)]):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://metadata.example/", mode)


@pytest.mark.parametrize("address", [
    "100.100.100.100",   # Tailscale MagicDNS
    "100.100.100.199",
    "100.100.100.201",
    "100.64.0.1",
    "100.101.102.103",   # a typical Tailscale peer
    "::ffff:100.100.100.100",
])
def test_neighbouring_shared_address_space_still_follows_the_toggle(address):
    assert validate_outbound_url(_url(address), SSRFMode.LAN_FRIENDLY) is not None
    with pytest.raises(SSRFError):
        validate_outbound_url(_url(address), SSRFMode.PUBLIC_ONLY)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", ["168.63.129.15", "168.63.129.17"])
def test_neighbouring_public_addresses_stay_allowed(address, mode):
    assert validate_outbound_url(_url(address), mode) is not None


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", METADATA)
def test_redirect_to_a_metadata_address_is_refused(address, mode):
    with pytest.raises(SSRFError):
        ssrf.validate_redirect("http://192.168.1.20/live.ts", _url(address), mode)


# -- a redirect through stream_request, on the wire ----------------------------


@pytest.fixture
def lan_friendly_wire(monkeypatch, socket_guard):
    """``lan_friendly``, scripted DNS, and a recorded socket layer."""
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode="lan_friendly"),
    )
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    hosts = {"xteve.lan": "192.168.1.20", "metadata.lan": "100.100.100.200"}
    monkeypatch.setattr(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(hosts[host])])
    connected: list[str] = []

    def handler(request):
        connected.append(request.url.host)
        if request.url.path == "/live.ts":
            return httpx.Response(302, headers={"Location": "http://metadata.lan/latest/"}, request=request)
        return httpx.Response(200, content=b"credentials", request=request)

    pinned = stream_outbound.SSRFPinnedTransport
    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(handler), **kwargs
    )):
        yield connected


async def test_lan_source_redirecting_to_alibaba_metadata_is_refused(lan_friendly_wire):
    # A LAN-to-LAN-band redirect, which the public-to-LAN rule does not cover:
    # only the always-on denial refuses it.
    with pytest.raises(SSRFError) as refused:
        async with stream_outbound.stream_request("http://xteve.lan/live.ts"):
            pass  # pragma: no cover - the redirect is refused
    assert not isinstance(refused.value, PublicToLanRedirectError)
    assert lan_friendly_wire == ["192.168.1.20"]
