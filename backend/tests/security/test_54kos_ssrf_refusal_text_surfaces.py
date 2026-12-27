"""Alert-method saves and cloud-target tests no longer echo SSRFError text (bead 54kos).

A base ``SSRFError`` from the outbound chokepoint names the host and the
address it resolved to ("Host 'x' resolves to denied address 192.168.1.20").
Bead sfmql made probe reports show fixed text for it. These surfaces still
returned it: the webhook and ntfy ``validate_config`` (the 400 an alert-method
create or update answers, and the DBAS restore's failure message) and the S3,
WebDAV and Google Drive adapters' test-connection and upload results.

Each now uses ``security.ssrf.refusal_operator_text``: fixed text for a base
``SSRFError``, the named text of a ``FixedTextRefusalError``, and the detail in
the ECM log only (``safe_detail.log_safe_detail``).
"""
import ipaddress
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from alert_methods_ntfy import NtfyMethod
from alert_methods_webhook import WebhookMethod
from cloud_storage import get_adapter
from cloud_storage import webdav_adapter as webdav_mod
from security import ssrf
from security.ssrf import (
    DNSResolutionError,
    MissingHostnameError,
    PolicyNotLoadedError,
    SSRFError,
    SSRFMode,
    refusal_operator_text,
)
from tests._fake_google_drive import service_account
from tests.conftest import patch_ssrf_dns

LAN_IP = "192.168.1.20"
IMDS = "169.254.169.254"
HOST = "dest.lan.example.test"
ADDRESS = re.compile(r"\d+\.\d+\.\d+\.\d+")
REFUSED = "is refused by the outbound address policy; the ECM log has the reason"


def _assert_no_destination(text):
    assert HOST not in set(re.findall(r"[\w.-]+", text)), text
    assert not ADDRESS.search(text), text


# ---------------------------------------------------------------------------
# The shared mapping
# ---------------------------------------------------------------------------
def test_a_base_refusal_reads_as_fixed_text():
    exc = SSRFError(f"Host '{HOST}' resolves to denied address {LAN_IP} — rejected")
    assert refusal_operator_text("The webhook URL", exc) == f"The webhook URL {REFUSED}"


@pytest.mark.parametrize("exc_class", [MissingHostnameError, PolicyNotLoadedError])
def test_a_fixed_text_refusal_keeps_its_name(exc_class):
    assert refusal_operator_text("The S3 endpoint", exc_class()) == (
        "The S3 endpoint is refused by the outbound address policy: %s" % exc_class.MESSAGE
    )


def test_a_lookup_failure_says_so():
    assert refusal_operator_text("The S3 endpoint", DNSResolutionError()) == (
        "The S3 endpoint could not be resolved, so no connection was made; check the "
        "address and DNS"
    )


# ---------------------------------------------------------------------------
# Alert methods: validate_config, and the API that answers with it
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method_class,config,subject",
    [
        (WebhookMethod, {"webhook_url": f"https://{HOST}/in"}, "The webhook URL"),
        (NtfyMethod, {"server_url": f"https://{HOST}", "topic": "ecm"}, "The ntfy server URL"),
    ],
)
def test_validate_config_answers_fixed_text_and_logs_the_detail(
    method_class, config, subject, monkeypatch, caplog,
):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)
    with caplog.at_level(logging.INFO), patch_ssrf_dns(LAN_IP):
        ok, error = method_class.validate_config(config)

    assert ok is False
    assert error == f"{subject} {REFUSED}"
    assert LAN_IP in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"name": "Hook", "method_type": "webhook", "config": {"webhook_url": f"https://{HOST}/in"}},
        {"name": "Phone", "method_type": "ntfy",
         "config": {"server_url": f"https://{HOST}", "topic": "ecm"}},
    ],
)
async def test_an_alert_method_save_does_not_echo_the_address(async_client, monkeypatch, body):
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)
    with patch_ssrf_dns(LAN_IP):
        response = await async_client.post("/api/alert-methods", json=body)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert REFUSED in detail
    _assert_no_destination(detail)


# ---------------------------------------------------------------------------
# Cloud targets: test connection and upload
# ---------------------------------------------------------------------------
def _resolve_to(*ips):
    return patch.object(ssrf, "_resolve", lambda host, port: [ipaddress.ip_address(i) for i in ips])


def _artifact(tmp_path: Path) -> Path:
    path = tmp_path / "ecm-artifact-54kos.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 64)
    return path


def _s3():
    return get_adapter("s3", {
        "bucket_name": "b", "access_key_id": "AKIAEXAMPLE", "secret_access_key": "S",
        "endpoint_url": f"https://{HOST}:9000",
    })


def _webdav():
    return get_adapter("webdav", {"base_url": f"https://{HOST}/dav", "username": "u", "password": "p"})


def _gdrive():
    return get_adapter("gdrive", {
        "service_account_json": service_account(token_uri=f"https://{HOST}/token"),
        "folder_id": "FID",
    })


# ``_SOCKET``: the adapter checks the address inside the pinned transport
# (Google Drive, bead 9buo8), so what must never run is the socket layer.
_SOCKET = "socket layer"

CLOUD = [
    (_s3, "_get_client", "The S3 endpoint"),
    (_webdav, None, "The WebDAV server URL"),
    (_gdrive, _SOCKET, "The Google Drive endpoint"),
]


def _never_target(adapter, builder, never):
    if builder == _SOCKET:
        socket_layer = MagicMock()
        socket_layer.return_value.handle_async_request = never
        socket_layer.return_value.aclose = AsyncMock()
        return patch("httpx.AsyncHTTPTransport", socket_layer)
    if builder:
        return patch.object(adapter, builder, never)
    return patch.object(webdav_mod, "pinned_async_client", never)


@pytest.mark.asyncio
@pytest.mark.parametrize("make,builder,subject", CLOUD, ids=["s3", "webdav", "gdrive"])
async def test_a_cloud_test_connection_does_not_echo_the_address(make, builder, subject, caplog):
    adapter = make()
    never = MagicMock()
    target = _never_target(adapter, builder, never)
    with caplog.at_level(logging.INFO), target, _resolve_to(IMDS):
        result = await adapter.test_connection()

    assert result.success is False
    assert result.message == f"{subject} {REFUSED}"
    assert never.call_count == 0
    assert IMDS in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("make,builder,subject", CLOUD, ids=["s3", "webdav", "gdrive"])
async def test_a_cloud_upload_does_not_echo_the_address(make, builder, subject, tmp_path, caplog):
    adapter = make()
    never = MagicMock()
    target = _never_target(adapter, builder, never)
    with caplog.at_level(logging.INFO), target, _resolve_to(IMDS):
        result = await adapter.upload(_artifact(tmp_path), "backups/a.zip")

    assert result.success is False
    assert result.error == f"{subject} {REFUSED}"
    assert never.call_count == 0
    assert IMDS in caplog.text
