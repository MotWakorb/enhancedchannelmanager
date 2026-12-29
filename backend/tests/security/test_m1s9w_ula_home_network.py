"""IPv6 unique-local addresses count as the home network (bead m1s9w).

Before: ``fc00::/7`` (ULA) was on the always-on deny list. A Docker network
with ``enable_ipv6`` on an ``fd00::/8`` subnet answers a service name with an
RFC1918 A record and a ULA AAAA record, and the chokepoint refuses the whole
answer if any record is denied, so Dispatcharr and the media servers on such a
network were cut off in every mode.

Now ULA is in the LAN band: allowed under ``lan_friendly`` ("Allow your home
network") like RFC1918, refused under ``public_only``. ``is_lan_band`` treats it
as LAN, so the public-to-LAN redirect refusal and the 8mpbh lockout pre-check
cover it. The always-on deny list keeps everything else: link-local
``fe80::/10``, site-local, multicast, the unspecified address and the cloud
metadata addresses, among them the ones that live inside ULA (AWS, GCP,
Scaleway and Oracle Cloud IPv6 metadata), now listed as exact /128s.

No real DNS: ``security.ssrf._resolve`` answers from a table.
"""
from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from security import ssrf, stream_outbound
from security.ssrf import (
    PublicToLanRedirectError,
    SSRFError,
    SSRFMode,
    is_lan_band,
    validate_outbound_url,
)
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

LAN_V4 = "172.18.0.5"
ULA = "fd12:3456:789a::5"
PUBLIC_IP = "93.184.216.34"
BOTH_MODES = [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY]

# Cloud metadata services inside fc00::/7. They stay denied in both modes.
ULA_METADATA = [
    "fd00:ec2::254",        # AWS IMDS over IPv6
    "fd00:ec2::23",         # AWS EKS Pod Identity over IPv6
    "fd20:ce::254",         # GCP metadata over IPv6
    "fd00:42::42",          # Scaleway metadata over IPv6
    "fd00:c1::a9fe:a9fe",   # Oracle Cloud (OCI) IMDS over IPv6 (cloud-init DataSourceOracle)
]


def _dns(*addresses):
    return patch.object(
        ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(a) for a in addresses],
    )


# -- the chokepoint -------------------------------------------------------------


@pytest.mark.parametrize("address", ["fc00::1", "fd00::1", ULA, "fdff:ffff::1"])
def test_ula_literal_is_allowed_under_lan_friendly(address):
    target = validate_outbound_url(f"http://[{address}]:9191/", SSRFMode.LAN_FRIENDLY)
    assert str(target.ip) == address


@pytest.mark.parametrize("address", ["fc00::1", "fd00::1", ULA])
def test_ula_literal_is_refused_under_public_only(address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]:9191/", SSRFMode.PUBLIC_ONLY)


def test_dual_stack_docker_name_connects_under_lan_friendly():
    """A(RFC1918) + AAAA(ULA): the whole answer is allowed, not refused."""
    with _dns(LAN_V4, ULA):
        target = validate_outbound_url("http://dispatcharr:9191/", SSRFMode.LAN_FRIENDLY)
    assert str(target.ip) == LAN_V4
    with _dns(ULA, LAN_V4):
        target = validate_outbound_url("http://dispatcharr:9191/", SSRFMode.LAN_FRIENDLY)
    assert str(target.ip) == ULA


def test_dual_stack_docker_name_is_refused_under_public_only():
    with _dns(LAN_V4, ULA):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://dispatcharr:9191/", SSRFMode.PUBLIC_ONLY)


def test_public_name_with_a_ula_record_is_refused_under_public_only():
    with _dns(PUBLIC_IP, ULA):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://provider.example/", SSRFMode.PUBLIC_ONLY)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", ["fe80::1", "fe80::a9fe:a9fe", "fec0::1", "ff02::1", "::"])
def test_link_local_and_other_always_on_v6_stay_refused(mode, address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/", mode)


@pytest.mark.parametrize("mode", BOTH_MODES)
def test_dual_stack_name_with_a_link_local_aaaa_is_still_refused(mode):
    with _dns(LAN_V4, "fe80::42"):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://dispatcharr:9191/", mode)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", ULA_METADATA)
def test_cloud_metadata_inside_ula_stays_refused(mode, address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/latest/meta-data/", mode)
    with _dns(address):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://metadata.example/", mode)


@pytest.mark.parametrize("address", ["fd00:ec3::1", "fd00:ec1:ffff::1", "fd20:ce::1"])
def test_neighbours_of_the_metadata_addresses_follow_the_toggle(address):
    # fd00:ec2::253 and fd00:ec2::1 were here; bead ws3fa denies all of
    # fd00:ec2::/32 (tests/security/test_ws3fa_aws_ec2_service_range.py).
    assert validate_outbound_url(f"http://[{address}]/", SSRFMode.LAN_FRIENDLY) is not None
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/", SSRFMode.PUBLIC_ONLY)


@pytest.mark.parametrize("address", ["fc00::1", ULA, "fdff:ffff::1"])
def test_is_lan_band_treats_ula_as_lan(address):
    assert is_lan_band(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["fe80::1", "2001:4860:4860::8888", PUBLIC_IP])
def test_is_lan_band_does_not_treat_link_local_or_public_as_lan(address):
    assert not is_lan_band(ipaddress.ip_address(address))


# -- public-to-LAN redirect refusal covers ULA ---------------------------------

HOSTS = {
    "provider.example": PUBLIC_IP,
    "nas.ula": ULA,
    "dispatcharr": LAN_V4,
}


@pytest.fixture
def upstream(monkeypatch, socket_guard):
    monkeypatch.setattr(
        ssrf, "_settings_reader", lambda: SimpleNamespace(ssrf_outbound_mode="lan_friendly"),
    )
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(HOSTS[host])])
    served = SimpleNamespace(connected_to=[], answers={})

    def handler(request):
        served.connected_to.append(request.url.host)
        host = request.headers["host"].split(":")[0]
        status, headers, body = served.answers.get((host, request.url.path), (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body, request=request)

    pinned = stream_outbound.SSRFPinnedTransport
    with patch.object(stream_outbound, "SSRFPinnedTransport", side_effect=lambda **kwargs: pinned(
        inner_factory=lambda: httpx.MockTransport(handler), **kwargs
    )):
        yield served


@pytest.mark.parametrize("location", ["http://nas.ula/admin", f"http://[{ULA}]/admin"])
async def test_public_to_ula_redirect_is_refused(upstream, location):
    upstream.answers[("provider.example", "/live.ts")] = (302, {"Location": location}, b"")
    upstream.answers[("nas.ula", "/admin")] = (200, {}, b"nas admin page")

    with pytest.raises(PublicToLanRedirectError):
        async with stream_outbound.stream_request("http://provider.example/live.ts"):
            pass  # pragma: no cover - the redirect is refused
    assert upstream.connected_to == [PUBLIC_IP]


async def test_ula_to_lan_redirect_is_followed(upstream):
    upstream.answers[("nas.ula", "/live.ts")] = (302, {"Location": "http://dispatcharr/live.ts"}, b"")
    upstream.answers[("dispatcharr", "/live.ts")] = (200, {}, b"media")

    async with stream_outbound.stream_request("http://nas.ula/live.ts") as response:
        assert await response.aread() == b"media"
    assert upstream.connected_to == [ULA, LAN_V4]


def test_a_response_from_a_ula_address_is_not_public():
    response = httpx.Response(200, extensions={"ssrf_connected_ip": ipaddress.ip_address(ULA)})
    assert not stream_outbound.served_from_public_address(response)
