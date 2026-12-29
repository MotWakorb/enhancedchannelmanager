"""Unit contract for the first-class ntfy alert method.

The server URL is operator-supplied, so it is held to the outbound address
policy exactly as the generic webhook's URL is (bead tr6mh): Save runs the
shared SSRF chokepoint (``security.ssrf.validate_outbound_url``), and every
publish goes through ``security.stream_outbound.SSRFPinnedTransport``, which
validates the resolved address again and connects to it.

DNS is pinned with ``tests.conftest.patch_ssrf_dns`` and the network is an
``httpx.MockTransport`` placed UNDER the real ``SSRFPinnedTransport``, so the
SSRF layer under test is the production one.
"""
import importlib
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import alert_methods
from alert_methods import AlertMessage, create_method, get_method_types
import alert_methods_ntfy
from alert_methods_ntfy import NtfyMethod
from security import ssrf
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from tests.conftest import patch_ssrf_dns

PUBLIC_IP = "93.184.216.34"
LAN_IP = "192.168.1.20"


def _valid(config, mode=SSRFMode.LAN_FRIENDLY, ips=(PUBLIC_IP,)):
    with patch_ssrf_dns(*ips), patch.object(ssrf, "get_ssrf_mode", return_value=mode):
        return NtfyMethod.validate_config(config)


def _method(**config):
    values = {"server_url": "https://ntfy.example.test", "topic": "ecm-alerts"}
    values.update(config)
    return NtfyMethod(1, "ntfy", values)


def test_ntfy_is_registered_with_config_metadata():
    # Existing registry tests deliberately clear the process-global registry.
    # Reloading proves the module import itself restores registration.
    module = importlib.reload(alert_methods_ntfy)
    metadata = next(item for item in get_method_types() if item["type"] == "ntfy")

    assert metadata == {
        "type": "ntfy",
        "display_name": "ntfy",
        "required_fields": ["server_url", "topic"],
        "optional_fields": {"access_token": ""},
    }
    assert isinstance(create_method("ntfy", 7, "Home alerts", {
        "server_url": "http://192.168.1.20:8080/ntfy/",
        "topic": "ECM_home-1",
    }), module.NtfyMethod)


@pytest.mark.parametrize("server_url, ips", [
    ("https://ntfy.sh", (PUBLIC_IP,)),
    ("http://ntfy.internal:8080", (LAN_IP,)),
    ("http://192.168.1.20:8080", (LAN_IP,)),
    ("https://push.example.test/services/ntfy/", (PUBLIC_IP,)),
])
def test_valid_public_and_self_hosted_server_urls(server_url, ips):
    assert _valid({"server_url": server_url, "topic": "ECM_home-1"}, ips=ips) == (True, "")


@pytest.mark.parametrize("server_url", [
    None,
    42,
    "",
    "ntfy.example.test",
    "/relative",
    "ftp://ntfy.example.test",
    "https://",
    "https://user:pass@ntfy.example.test",
    "https://ntfy.example.test?token=value",
    "https://ntfy.example.test/#fragment",
    "https://ntfy.example.test:bad-port",
    "https://ntfy.example.test/path with spaces",
    "https://ntfy.example.test\\@other.example.test",
])
def test_rejects_invalid_server_urls(server_url):
    valid, error = _valid({"server_url": server_url, "topic": "ecm"})
    assert valid is False
    assert "server URL" in error or "server_url" in error


class TestOutboundPolicy:
    """Bead tr6mh: the server URL passes the shared outbound address policy."""

    @pytest.mark.parametrize("mode", [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY])
    @pytest.mark.parametrize("server_url", [
        "http://169.254.169.254",
        "http://[fd00:ec2::254]",
        "http://0.0.0.0:8080",
    ])
    def test_always_denied_addresses_are_refused_in_every_mode(self, server_url, mode):
        valid, error = _valid({"server_url": server_url, "topic": "ecm"}, mode=mode)
        assert valid is False
        assert "outbound address policy" in error

    @pytest.mark.parametrize("mode", [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY])
    def test_name_resolving_to_metadata_address_is_refused_in_every_mode(self, mode):
        valid, error = _valid(
            {"server_url": "https://rebind.example.test", "topic": "ecm"},
            mode=mode, ips=("169.254.169.254",),
        )
        assert valid is False
        assert "outbound address policy" in error

    @pytest.mark.parametrize("server_url", ["http://127.0.0.1:8080", "http://[::1]:8080"])
    def test_loopback_follows_the_lan_band(self, server_url):
        # Loopback is part of the LAN band the mode toggles (security.ssrf,
        # GH #754): the same rule the webhook URL follows.
        config = {"server_url": server_url, "topic": "ecm"}
        assert _valid(config, mode=SSRFMode.LAN_FRIENDLY) == (True, "")
        valid, error = _valid(config, mode=SSRFMode.PUBLIC_ONLY)
        assert valid is False
        assert "outbound address policy" in error

    def test_lan_address_refused_in_public_only_and_allowed_in_lan_friendly(self):
        config = {"server_url": "http://ntfy.internal:8080", "topic": "ecm"}
        assert _valid(config, mode=SSRFMode.LAN_FRIENDLY, ips=(LAN_IP,)) == (True, "")
        valid, error = _valid(config, mode=SSRFMode.PUBLIC_ONLY, ips=(LAN_IP,))
        assert valid is False
        assert "outbound address policy" in error

    def test_any_private_record_refuses_in_public_only(self):
        valid, _ = _valid(
            {"server_url": "https://ntfy.example.test", "topic": "ecm"},
            mode=SSRFMode.PUBLIC_ONLY, ips=(PUBLIC_IP, "10.0.0.7"),
        )
        assert valid is False

    @pytest.mark.parametrize("mode", [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY])
    def test_public_address_is_allowed(self, mode):
        assert _valid({"server_url": "https://ntfy.sh", "topic": "ecm"}, mode=mode) == (True, "")

    def test_unresolvable_host_is_refused_fail_closed(self):
        def _boom(host, port):
            raise OSError("no such host")

        with patch.object(ssrf, "_resolve", _boom), \
                patch.object(ssrf, "get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY):
            valid, error = NtfyMethod.validate_config({"server_url": "https://ntfy.example.test", "topic": "ecm"})
        assert valid is False
        assert "could not be resolved" in error

    def test_check_shape_never_resolves(self):
        def _boom(host, port):
            raise AssertionError("check_shape must not look the host up")

        with patch.object(ssrf, "_resolve", _boom):
            assert NtfyMethod.check_shape({"server_url": "https://ntfy.example.test", "topic": "ecm"}) == (True, "")


@pytest.mark.parametrize("topic", [
    None,
    42,
    "",
    "contains space",
    "slash/topic",
    "topic?query",
    "a" * 65,
    "ümlaut",
])
def test_rejects_invalid_topics(topic):
    valid, error = _valid({
        "server_url": "https://ntfy.example.test",
        "topic": topic,
    })
    assert valid is False
    assert "topic" in error


@pytest.mark.parametrize("token", [None, 42, "", "line\nbreak", "carriage\rreturn"])
def test_rejects_invalid_access_tokens_when_supplied(token):
    valid, error = _valid({
        "server_url": "https://ntfy.example.test",
        "topic": "ecm",
        "access_token": token,
    })
    assert valid is False
    assert "access_token" in error


def test_rejects_access_token_over_plaintext_http():
    valid, error = _valid({
        "server_url": "http://ntfy.internal:8080",
        "topic": "ecm",
        "access_token": "<opaque-token>",
    }, ips=(LAN_IP,))
    assert valid is False
    assert "HTTPS" in error


def test_rejects_api_mask_literal_as_access_token():
    valid, error = _valid({
        "server_url": "https://ntfy.example.test",
        "topic": "ecm",
        "access_token": "********",
    })
    assert valid is False
    assert "masked" in error


# ---------------------------------------------------------------------------
# Delivery: the real SSRF-pinned transport over a recording MockTransport
# ---------------------------------------------------------------------------
class _Recorder:
    def __init__(self, status=200, error=None):
        self.requests = []
        self.status = status
        self.error = error

    def __call__(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, content=b"upstream body")


@pytest.fixture
def network(monkeypatch):
    holder = {"recorder": _Recorder(), "mode": SSRFMode.LAN_FRIENDLY}

    def _transport():
        return SSRFPinnedTransport(
            inner=httpx.MockTransport(holder["recorder"]), mode=holder["mode"],
        )

    monkeypatch.setattr(alert_methods_ntfy, "_transport", _transport)
    # Other suites clear the process-global registry without restoring it.
    monkeypatch.setitem(alert_methods._method_registry, "ntfy", NtfyMethod)
    return holder


def test_production_transport_is_the_ssrf_pinned_one():
    with patch.object(ssrf, "get_ssrf_mode", return_value=SSRFMode.PUBLIC_ONLY):
        transport = alert_methods_ntfy._transport()
    assert isinstance(transport, SSRFPinnedTransport)
    assert transport._mode is SSRFMode.PUBLIC_ONLY


@pytest.mark.asyncio
async def test_send_posts_exact_unauthenticated_request_to_pinned_ip(network):
    message = AlertMessage("Task complete", "Everything finished", "success")

    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method(server_url="https://push.example.test/base/").send(message) is True

    [request] = network["recorder"].requests
    assert request.method == "POST"
    # Connected to the validated IP; the hostname is kept for Host and SNI.
    assert request.url.host == PUBLIC_IP
    assert request.url.path == "/base/ecm-alerts"
    assert request.headers["Host"] == "push.example.test"
    assert request.content == b"Everything finished"
    assert request.headers["Title"] == "Task complete"
    assert request.headers["Priority"] == "3"
    assert "Authorization" not in request.headers


@pytest.mark.asyncio
async def test_send_adds_bearer_header_without_putting_token_in_url_or_body(network):
    token = "<opaque-ntfy-token>"

    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method(access_token=token).send(AlertMessage("Alert", "Body", "warning")) is True

    [request] = network["recorder"].requests
    assert request.url.path == "/ecm-alerts"
    assert request.content == b"Body"
    assert request.headers["Title"] == "Alert"
    assert request.headers["Priority"] == "4"
    assert request.headers["Authorization"] == f"Bearer {token}"
    assert token not in str(request.url)
    assert token.encode() not in request.content


@pytest.mark.parametrize("notification_type,priority", [
    ("info", "3"),
    ("success", "3"),
    ("warning", "4"),
    ("error", "5"),
])
@pytest.mark.asyncio
async def test_send_maps_severity_to_ntfy_priority(network, notification_type, priority):
    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method().send(AlertMessage("Title", "Body", notification_type)) is True
    assert network["recorder"].requests[0].headers["Priority"] == priority


@pytest.mark.parametrize("status", [201, 204, 301, 400, 401, 500])
@pytest.mark.asyncio
async def test_only_http_200_is_success_and_redirects_are_not_followed(network, status):
    network["recorder"].status = status
    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method().send(AlertMessage("Title", "Body")) is False
    assert len(network["recorder"].requests) == 1


@pytest.mark.parametrize("error", [
    httpx.ConnectTimeout("timed out"),
    httpx.ConnectError("secret upstream detail"),
])
@pytest.mark.asyncio
async def test_timeout_and_client_failures_return_false(network, error, caplog):
    network["recorder"].error = error
    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method().send(AlertMessage("Title", "Body")) is False
    assert "secret upstream detail" not in caplog.text


class TestSendTimePolicy:
    """The policy is applied again at send time, to the address connected to."""

    @pytest.mark.parametrize("mode", [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY])
    @pytest.mark.asyncio
    async def test_dns_rebinding_to_metadata_is_refused(self, network, mode):
        network["mode"] = mode
        with patch_ssrf_dns("169.254.169.254"):
            assert await _method().send(AlertMessage("Title", "Body")) is False
        assert network["recorder"].requests == []

    @pytest.mark.parametrize("mode", [SSRFMode.LAN_FRIENDLY, SSRFMode.PUBLIC_ONLY])
    @pytest.mark.asyncio
    async def test_stored_metadata_literal_is_refused(self, network, mode):
        # A row written before the policy existed, or restored from a backup.
        network["mode"] = mode
        method = _method(server_url="http://169.254.169.254")
        assert await method.send(AlertMessage("Title", "Body")) is False
        assert network["recorder"].requests == []

    @pytest.mark.asyncio
    async def test_loopback_refused_in_public_only_and_sent_in_lan_friendly(self, network):
        method = _method(server_url="http://127.0.0.1:8080")
        network["mode"] = SSRFMode.PUBLIC_ONLY
        assert await method.send(AlertMessage("Title", "Body")) is False
        assert network["recorder"].requests == []
        network["mode"] = SSRFMode.LAN_FRIENDLY
        assert await method.send(AlertMessage("Title", "Body")) is True
        assert network["recorder"].requests[0].url.host == "127.0.0.1"

    @pytest.mark.asyncio
    async def test_lan_refused_in_public_only_and_sent_in_lan_friendly(self, network):
        method = _method(server_url="http://ntfy.internal:8080")
        network["mode"] = SSRFMode.PUBLIC_ONLY
        with patch_ssrf_dns(LAN_IP):
            assert await method.send(AlertMessage("Title", "Body")) is False
        assert network["recorder"].requests == []
        network["mode"] = SSRFMode.LAN_FRIENDLY
        with patch_ssrf_dns(LAN_IP):
            assert await method.send(AlertMessage("Title", "Body")) is True
        assert network["recorder"].requests[0].url.host == LAN_IP


@pytest.mark.asyncio
async def test_send_rejects_empty_or_non_utf8_message_without_network_call(network):
    with patch_ssrf_dns(PUBLIC_IP):
        assert await _method().send(AlertMessage("Title", "")) is False
        assert await _method().send(AlertMessage("Title", "\ud800")) is False
    assert network["recorder"].requests == []


@pytest.mark.asyncio
async def test_connection_publishes_a_real_test_notification():
    method = _method()
    method.send = AsyncMock(return_value=True)

    assert await method.test_connection() == (True, "Test notification sent successfully")
    sent = method.send.await_args.args[0]
    assert sent.title == "Connection Test"
    assert sent.message
    assert sent.notification_type == "info"


@pytest.mark.asyncio
async def test_connection_returns_safe_actionable_failure():
    method = _method()
    method.send = AsyncMock(return_value=False)
    assert await method.test_connection() == (
        False,
        "Failed to send test notification; check the server URL, topic, token, and server availability",
    )
