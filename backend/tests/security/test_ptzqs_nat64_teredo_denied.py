"""NAT64 and Teredo destinations are denied by an explicit rule (bead ptzqs).

Before, ``64:ff9b::/96`` and ``64:ff9b:1::/48`` were refused only because the
stdlib marks them ``is_reserved`` (they sit in ``::/8``), and Teredo
``2001::/32`` only because ``is_global`` is False for it. Neither is a rule of
ECM's: Python 3.12 and 3.14 already disagree with the IANA registry on
``64:ff9b::/96`` (IANA lists it globally reachable; ``is_global`` is True and
only ``is_reserved`` keeps it out), so a stdlib update could let
``64:ff9b::a9fe:a9fe`` (the metadata address through a NAT64) through.

The three prefixes are now on the always-on list. They are denied whole, not
judged by the IPv4 address they embed:

* A NAT64 address reaches whatever IPv4 address the operator's NAT64 gateway
  translates it to, and RFC 6052 section 3.1 forbids the well-known prefix for
  non-global IPv4 only on paper; a misconfigured gateway can still reach
  ``169.254.169.254`` or RFC1918 through it. ``64:ff9b:1::/48`` (RFC 8215)
  embeds the IPv4 address at an operator-chosen prefix length, so the address
  cannot be extracted reliably.
* A Teredo address carries the client's IPv4 address obfuscated and reaches it
  only through a Teredo relay; no backup target, media server or Dispatcharr
  is served from one.

This keeps today's behaviour: all three were already refused.
"""
from __future__ import annotations

import ipaddress
from unittest.mock import patch

import pytest

from security import ssrf
from security.ssrf import SSRFError, SSRFMode, validate_outbound_url

BOTH_MODES = [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY]

NAT64 = [
    "64:ff9b::a9fe:a9fe",     # 169.254.169.254 through the well-known prefix
    "64:ff9b::7f00:1",        # 127.0.0.1
    "64:ff9b::a00:1",         # 10.0.0.1
    "64:ff9b::808:808",       # 8.8.8.8: denied too, the whole prefix is
    "64:ff9b:1::a9fe:a9fe",   # RFC 8215 local-use prefix
    "64:ff9b:1:ffff::1",
]
TEREDO = [
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # RFC 4380 example
    "2001::1",
    "2001:0:ffff:ffff:ffff:ffff:ffff:ffff",
]
PREFIXES = ["64:ff9b::/96", "64:ff9b:1::/48", "2001::/32"]


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", NAT64 + TEREDO)
def test_the_address_is_denied_in_both_modes(mode, address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/", mode)
    with patch.object(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(address)]):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://relay.example/", mode)


@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_prefix_is_on_the_explicit_list(prefix):
    assert ipaddress.ip_network(prefix) in ssrf._ALWAYS_ON_V6


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", NAT64 + TEREDO)
def test_still_denied_if_the_stdlib_called_it_global(mode, address):
    """A stdlib that marks these global, public and unreserved does not open them."""
    with patch.object(ipaddress.IPv6Address, "is_reserved", property(lambda self: False)), \
         patch.object(ipaddress.IPv6Address, "is_private", property(lambda self: False)), \
         patch.object(ipaddress.IPv6Address, "is_global", property(lambda self: True)):
        assert ssrf._ip_allowed(ipaddress.ip_address(address), mode) is False


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", ["2001:4860:4860::8888", "2606:4700:4700::1111"])
def test_public_ipv6_outside_the_prefixes_stays_allowed(mode, address):
    """Only 2001::/32 is Teredo: Google's 2001:4860:: is public and allowed."""
    assert ssrf._ip_allowed(ipaddress.ip_address(address), mode) is True
