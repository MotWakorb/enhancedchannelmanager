"""A failed lookup's message names no caller (bead xvtb4).

``security.ssrf.DNSResolutionError`` is raised by the shared chokepoint for
every outbound caller: stream probes and previews, and also the Dispatcharr
client, the Emby, Plex and Jellyfin clients, the alert methods and the cloud
adapters. Its message said "Stream DNS resolution failed", which read wrongly
in a Dispatcharr or media-server log line. The text is now neutral and keeps
the "DNS resolution failed" wording that log readers and tests match on.
"""
from __future__ import annotations

import pytest

from safe_detail import log_safe_detail, operator_safe_detail
from security.ssrf import DNSResolutionError, SSRFMode, validate_outbound_url

NEUTRAL = "DNS resolution failed (no connection made)"


@pytest.mark.parametrize("transient", [False, True])
def test_the_message_is_neutral(transient):
    error = DNSResolutionError(transient=transient)
    assert str(error) == NEUTRAL
    assert "stream" not in str(error).lower()
    assert error.transient is transient


def test_the_message_is_a_class_constant():
    assert DNSResolutionError.MESSAGE == NEUTRAL


def test_the_chokepoint_raises_the_neutral_text(monkeypatch):
    import socket

    def fail(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr("security.ssrf.socket.getaddrinfo", fail)
    with pytest.raises(DNSResolutionError) as raised:
        validate_outbound_url("https://dispatcharr.invalid/api/", SSRFMode.LAN_FRIENDLY)
    assert str(raised.value) == NEUTRAL


def test_log_and_operator_surfaces_show_the_neutral_text():
    """A probe report and the ECM log keep showing the fixed text, without "Stream"."""
    assert log_safe_detail(DNSResolutionError()) == NEUTRAL
    assert operator_safe_detail(DNSResolutionError()) == NEUTRAL
