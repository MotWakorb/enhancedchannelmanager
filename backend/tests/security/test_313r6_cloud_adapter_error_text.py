"""S3, WebDAV and Google Drive failures show fixed per-provider text (bead 313r6).

Bead 54kos made an outbound-policy refusal fixed text. The general error path
still returned ``redact_secrets(str(exception))``: secrets removed, but the
bucket name, the endpoint host, a WebDAV path or a provider's own message
kept, in a connection-test answer, the backup journal row and its
notification. Each adapter now maps a failure to one of six fixed categories
(credentials, permission, not found, network, timeout, other provider error),
as Dropbox and OneDrive already show fixed provider text, and the detail goes
to the log only.

No real network: the S3 client, Google Drive's token step and the httpx client
are stubbed; their exceptions are the real classes (botocore, httpx). Google
Drive calls Google with httpx since bead 9buo8.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)

from cloud_storage import gdrive_adapter, get_adapter
from cloud_storage import webdav_adapter as webdav_mod
from cloud_storage.upload_security import provider_failure_text
from tests.conftest import patch_ssrf_dns

# Values a provider error can carry; none may reach the operator text.
BUCKET = "acme-private-backups-7731"
HOST = "minio.corp.internal"
PATH = "/remote.php/dav/files/admin/secret-folder"
FOLDER = "1AbCdEfFolderIdSecret"
LEAKS = (BUCKET, HOST, PATH, FOLDER, "corp.internal", "secret-folder")


def _texts(provider: str, missing: str) -> dict:
    return {
        "auth": f"{provider} did not accept the credentials; check them on the cloud target",
        "permission": (
            f"{provider} refused access with these credentials; check the account's permissions"
        ),
        "not_found": f"{provider} could not find the {missing}; check the cloud target settings",
        "network": f"ECM could not reach {provider}; check the network and the endpoint",
        "timeout": f"{provider} did not answer in time; try again later",
        "provider": f"{provider} request failed; see the server log for details",
    }


S3_TEXT = _texts("S3", "bucket or object")
WEBDAV_TEXT = _texts("WebDAV", "folder or file")
GDRIVE_TEXT = _texts("Google Drive", "folder or file")


def _assert_clean(text: str) -> None:
    for value in LEAKS:
        assert value not in text


def _artifact(tmp_path):
    path = tmp_path / "ecm-artifact.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 64)
    return path


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------

def _client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": f"bucket {BUCKET} at {HOST} said no"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "PutObject",
    )


S3_CASES = [
    (_client_error("InvalidAccessKeyId", 403), "auth"),
    (_client_error("SignatureDoesNotMatch", 403), "auth"),
    (NoCredentialsError(), "auth"),
    (_client_error("AccessDenied", 403), "permission"),
    (_client_error("403", 403), "permission"),  # head_bucket: no body, code is the status
    (_client_error("NoSuchBucket", 404), "not_found"),
    (_client_error("404", 404), "not_found"),
    (EndpointConnectionError(endpoint_url=f"https://{HOST}:9000/{BUCKET}"), "network"),
    (ConnectTimeoutError(endpoint_url=f"https://{HOST}:9000/{BUCKET}"), "timeout"),
    (ReadTimeoutError(endpoint_url=f"https://{HOST}:9000/{BUCKET}"), "timeout"),
    (_client_error("InternalError", 500), "provider"),
    (RuntimeError(f"unexpected reply from {HOST} for {BUCKET}"), "provider"),
]
S3_IDS = [f"{type(e).__name__}-{cat}" for e, cat in S3_CASES]


def _s3():
    return get_adapter("s3", {
        "bucket_name": BUCKET, "access_key_id": "AKIA" + "X" * 16,
        "secret_access_key": "s" * 40, "region": "us-east-1",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("error,category", S3_CASES, ids=S3_IDS)
async def test_s3_upload_and_test_show_fixed_category_text(tmp_path, error, category):
    adapter = _s3()
    client = MagicMock()
    client.upload_fileobj.side_effect = error
    client.head_bucket.side_effect = error

    with patch.object(adapter, "_get_client", return_value=client):
        uploaded = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
        tested = await adapter.test_connection()

    assert uploaded.success is False and tested.success is False
    assert uploaded.error == S3_TEXT[category]
    assert tested.message == S3_TEXT[category]
    _assert_clean(uploaded.error)


@pytest.mark.asyncio
async def test_s3_failure_detail_goes_to_the_log(tmp_path, caplog):
    adapter = _s3()
    client = MagicMock()
    client.upload_fileobj.side_effect = _client_error("NoSuchBucket", 404)

    with patch.object(adapter, "_get_client", return_value=client), caplog.at_level("WARNING"):
        await adapter.upload(_artifact(tmp_path), "backups/a.zip")

    assert any("NoSuchBucket" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# WebDAV
# ---------------------------------------------------------------------------

_REQUEST = httpx.Request("PUT", f"https://{HOST}{PATH}/a.zip")


def _status(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"Client error '{code}' for url 'https://{HOST}{PATH}/a.zip'",
        request=_REQUEST, response=httpx.Response(code, request=_REQUEST),
    )


WEBDAV_CASES = [
    (_status(401), "auth"),
    (_status(403), "permission"),
    (_status(404), "not_found"),
    (httpx.ConnectError(f"connect to {HOST} failed", request=_REQUEST), "network"),
    (httpx.RemoteProtocolError(f"{HOST} hung up", request=_REQUEST), "network"),
    (httpx.ConnectTimeout(f"connect to {HOST} timed out", request=_REQUEST), "timeout"),
    (httpx.ReadTimeout(f"read from {HOST} timed out", request=_REQUEST), "timeout"),
    (_status(507), "provider"),
    (RuntimeError(f"odd answer at {PATH}"), "provider"),
]
WEBDAV_IDS = [f"{type(e).__name__}-{cat}" for e, cat in WEBDAV_CASES]


class _RaisingClient:
    def __init__(self, error):
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def put(self, *args, **kwargs):
        raise self._error

    async def request(self, *args, **kwargs):
        raise self._error


@pytest.mark.asyncio
@pytest.mark.parametrize("error,category", WEBDAV_CASES, ids=WEBDAV_IDS)
async def test_webdav_upload_and_test_show_fixed_category_text(tmp_path, error, category):
    adapter = get_adapter("webdav", {
        "base_url": f"https://{HOST}{PATH}", "username": "u", "password": "p",
    })

    with patch_ssrf_dns("93.184.216.34"), \
         patch.object(webdav_mod, "pinned_async_client", return_value=_RaisingClient(error)):
        uploaded = await adapter.upload(_artifact(tmp_path), "a.zip")
        tested = await adapter.test_connection()

    assert uploaded.error == WEBDAV_TEXT[category]
    assert tested.message == WEBDAV_TEXT[category]
    _assert_clean(uploaded.error)


# ---------------------------------------------------------------------------
# Google Drive
# ---------------------------------------------------------------------------

# Since bead 9buo8 the adapter calls Google with httpx; these are the errors
# that raises, each quoting the Folder ID or a host.
_DRIVE_REQUEST = httpx.Request("GET", f"https://www.googleapis.com/drive/v3/files/{FOLDER}")


def _drive_status(status: int, body=None) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"Client error '{status}' for url '{_DRIVE_REQUEST.url}': File not found: {FOLDER}",
        request=_DRIVE_REQUEST,
        response=httpx.Response(status, json=body or {}, request=_DRIVE_REQUEST),
    )


GDRIVE_CASES = [
    (_drive_status(401), "auth"),
    (_drive_status(400, {"error": "invalid_grant", "error_description": FOLDER}), "auth"),
    (gdrive_adapter.ServiceAccountKeyError(f"key for {FOLDER}"), "auth"),
    (_drive_status(403), "permission"),
    (_drive_status(404), "not_found"),
    (httpx.ConnectError(f"oauth2.{HOST} unreachable", request=_DRIVE_REQUEST), "network"),
    (httpx.ReadTimeout(f"timed out talking to {HOST}", request=_DRIVE_REQUEST), "timeout"),
    (_drive_status(500), "provider"),
    (ValueError(f"bad folder {FOLDER}"), "provider"),
]
GDRIVE_IDS = [f"{type(e).__name__}-{cat}" for e, cat in GDRIVE_CASES]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,category", GDRIVE_CASES, ids=GDRIVE_IDS)
async def test_gdrive_upload_and_test_show_fixed_category_text(tmp_path, error, category):
    adapter = get_adapter("gdrive", {
        "service_account_json": {"type": "service_account"}, "folder_id": FOLDER,
    })

    with patch.object(adapter, "_access_token", side_effect=error):
        uploaded = await adapter.upload(_artifact(tmp_path), "a.zip")
        tested = await adapter.test_connection()

    assert uploaded.error == GDRIVE_TEXT[category]
    assert tested.message == GDRIVE_TEXT[category]
    _assert_clean(uploaded.error)


# ---------------------------------------------------------------------------
# The mapper itself
# ---------------------------------------------------------------------------

def test_the_mapper_never_raises_on_a_hostile_exception():
    class Hostile(Exception):
        @property
        def response(self):
            raise RuntimeError("boom")

    assert provider_failure_text("S3", Hostile(), "bucket or object") == S3_TEXT["provider"]
