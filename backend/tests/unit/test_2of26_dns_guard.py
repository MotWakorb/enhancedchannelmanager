"""The backend tests' DNS guard is installed and fails a name lookup at once (bead 2of26).

See ``_real_dns_guard`` in ``tests/conftest.py``: no test may wait on the real
resolver, which in CI's network-less sandbox is slow to fail.
"""

import os
import socket
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("ECM_TEST_DNS", "unknown") != "unknown",
    reason="ECM_TEST_DNS selects another resolver mode",
)


def test_a_name_lookup_fails_at_once_as_an_unknown_name():
    assert socket.getaddrinfo.__name__ == "guarded"
    started = time.monotonic()
    with pytest.raises(socket.gaierror) as caught:
        socket.getaddrinfo("dispatcharr.invalid", 9191)
    assert caught.value.errno == socket.EAI_NONAME
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_numeric_addresses_and_localhost_are_passed_through(host):
    assert socket.getaddrinfo(host, 80)
