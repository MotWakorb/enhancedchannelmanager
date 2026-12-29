"""IPv4-compatible IPv6 is denied by an explicit rule; every listed redactor exists (bead wntmc).

``security.ssrf._unwrap_mapped`` said it unwrapped the deprecated
IPv4-compatible form ``::a.b.c.d`` (RFC 4291 section 2.5.5.1). It does not:
it unwraps ``::ffff:a.b.c.d`` and 6to4 only. ``::a.b.c.d`` was refused because
the stdlib marks ``::/8`` reserved, the same accident bead ptzqs removed for
NAT64. The rule is now ECM's own: the whole ``::/96`` block except ``::1``
(the loopback band) is denied in both modes, not judged by the IPv4 address
it carries. Nothing ECM talks to is addressed that way, and no current stack
routes it.

``upload_security.provider_error_text`` lost its last caller in bead uhk8o
and is removed. The exception-text guard listed it as a redactor; every name
on that list must be a function the backend defines, so a removed helper
cannot linger there as an exemption.
"""
from __future__ import annotations

import ast
import ipaddress
from pathlib import Path
from unittest.mock import patch

import pytest

from security import ssrf
from security.ssrf import SSRFError, SSRFMode, validate_outbound_url
from tests.security._exception_text_ast import REDACTORS

BOTH_MODES = [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY]
BACKEND = Path(__file__).resolve().parents[2]

IPV4_COMPATIBLE = [
    "::a9fe:a9fe",   # ::169.254.169.254
    "::7f00:1",      # ::127.0.0.1
    "::a00:1",       # ::10.0.0.1, denied even where 10/8 is allowed
    "::c0a8:101",    # ::192.168.1.1
    "::808:808",     # ::8.8.8.8, denied too: the whole block is
    "::0.0.0.2",
]


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", IPV4_COMPATIBLE)
def test_ipv4_compatible_addresses_are_denied_in_both_modes(mode, address):
    with pytest.raises(SSRFError):
        validate_outbound_url(f"http://[{address}]/", mode)
    with patch.object(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(address)]):
        with pytest.raises(SSRFError):
            validate_outbound_url("http://compat.example/", mode)


@pytest.mark.parametrize("mode", BOTH_MODES)
@pytest.mark.parametrize("address", IPV4_COMPATIBLE)
def test_still_denied_if_the_stdlib_called_them_global(mode, address):
    with patch.object(ipaddress.IPv6Address, "is_reserved", property(lambda self: False)), \
         patch.object(ipaddress.IPv6Address, "is_private", property(lambda self: False)), \
         patch.object(ipaddress.IPv6Address, "is_global", property(lambda self: True)):
        assert ssrf._ip_allowed(ipaddress.ip_address(address), mode) is False


@pytest.mark.parametrize("address", IPV4_COMPATIBLE)
def test_they_are_not_unwrapped(address):
    ip = ipaddress.ip_address(address)
    assert ssrf._unwrap_mapped(ip) == ip


def test_loopback_keeps_following_the_toggle():
    loopback = ipaddress.ip_address("::1")
    assert ssrf._ip_allowed(loopback, SSRFMode.LAN_FRIENDLY) is True
    assert ssrf._ip_allowed(loopback, SSRFMode.PUBLIC_ONLY) is False


@pytest.mark.parametrize("address, unwrapped", [
    ("::ffff:a9fe:a9fe", "169.254.169.254"),
    ("2002:a9fe:a9fe::1", "169.254.169.254"),
])
def test_mapped_and_6to4_are_still_unwrapped(address, unwrapped):
    assert ssrf._unwrap_mapped(ipaddress.ip_address(address)) == ipaddress.ip_address(unwrapped)


def _defined_functions() -> set[str]:
    names: set[str] = set()
    for path in BACKEND.rglob("*.py"):
        if "tests" in path.relative_to(BACKEND).parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names.update(
            node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
    return names


def test_every_listed_redactor_is_defined_in_the_backend():
    defined = _defined_functions()
    assert "redact_exception" in defined
    assert sorted(REDACTORS - defined) == []


def test_provider_error_text_is_gone():
    from cloud_storage import upload_security

    assert not hasattr(upload_security, "provider_error_text")
    assert "provider_error_text" not in REDACTORS
