"""The whole AWS ``fd00:ec2::/32`` instance-service range is always denied (bead ws3fa).

Bead m1s9w moved ``fc00::/7`` into the LAN band and kept the AWS metadata
addresses denied as exact /128s (``fd00:ec2::254`` IMDS, ``fd00:ec2::23`` EKS
Pod Identity). AWS publishes more instance services in the same prefix: the
Route 53 Resolver at ``fd00:ec2::253`` and Amazon Time Sync at
``fd00:ec2::123`` (AWS whitepaper "IPv6 on AWS", Supporting Amazon VPC
services), and the VPC user guide reserves ``fd00::/16`` for Amazon. The whole
``fd00:ec2::/32`` is now denied in both modes, so a future AWS service address
there is covered too. The rest of ULA still follows the LAN toggle.

Azure and Alibaba Cloud document no IPv6 metadata endpoint (Azure IMDS is
``169.254.169.254``, Alibaba is ``100.100.100.200``; both already denied), so
nothing is added for them.
"""
from __future__ import annotations

import ipaddress
from unittest.mock import patch

import pytest

from security import ssrf
from security.ssrf import SSRFError, SSRFMode, validate_outbound_url

BOTH_MODES = [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY]

AWS_SERVICE_ADDRESSES = [
    "fd00:ec2::254",   # IMDS
    "fd00:ec2::253",   # Route 53 Resolver (Amazon DNS)
    "fd00:ec2::123",   # Amazon Time Sync (NTP)
    "fd00:ec2::23",    # EKS Pod Identity
    "fd00:ec2::1",
    "fd00:ec2:ffff:ffff:ffff:ffff:ffff:ffff",  # the top of the /32
]

# ULA just outside the /32 still follows the LAN toggle.
ULA_NEIGHBOURS = ["fd00:ec1:ffff::1", "fd00:ec3::1", "fd00::1"]


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", AWS_SERVICE_ADDRESSES)
def test_every_address_in_the_aws_service_range_is_denied(mode, address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/latest/meta-data/", mode)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", AWS_SERVICE_ADDRESSES)
def test_a_name_resolving_into_the_range_is_denied(mode, address):
    with patch.object(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(address)]):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://dns.example/", mode)


def test_the_range_is_on_the_explicit_list():
    """Listed by itself, not reached through the /128s or a stdlib backstop."""
    assert ipaddress.ip_network("fd00:ec2::/32") in ssrf._ALWAYS_ON_V6


@pytest.mark.parametrize("address", ULA_NEIGHBOURS)
def test_ula_outside_the_range_still_follows_the_toggle(address):
    assert validate_outbound_url(f"http://[{address}]/", SSRFMode.LAN_FRIENDLY) is not None
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/", SSRFMode.PUBLIC_ONLY)
