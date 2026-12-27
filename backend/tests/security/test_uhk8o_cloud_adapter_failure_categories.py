"""Dropbox and OneDrive failures, and every adapter's delete and list, use fixed categories (bead uhk8o).

Bead 313r6 mapped S3, WebDAV and Google Drive upload and test-connection
failures to six fixed categories (``upload_security.provider_failure_text``).
Two gaps were left:

* Dropbox and OneDrive still returned ``provider_error_text``, which names the
  exception type ("Dropbox request failed (AuthError)") instead of telling the
  operator what to check.
* Every adapter's ``delete`` and ``list_files``. They return only a bool or a
  list of names, so the text goes to the log; Dropbox and OneDrive logged
  ``str(exception)`` unscrubbed (a token or password in an SDK message reached
  the log), and S3, WebDAV and Google Drive logged no reason at all.

Now all five show the category text, and the log line carries the category
plus the scrubbed detail (Google Drive: the exception type only, as its upload
path already logs).

No real network: the SDK clients and httpx calls are stubbed. The Google
libraries are not installed in the test environment, so their exceptions are
same-named stand-ins (the mapper recognises them by name). Dropbox speaks
HTTP since bead nponj; its failures come from the fake Dropbox API in
``tests/_fake_dropbox.py``.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from botocore.exceptions import ClientError

from cloud_storage import get_adapter
from cloud_storage import webdav_adapter as webdav_mod
from cloud_storage.upload_security import failure_log_text, provider_failure_text
from tests._fake_dropbox import FakeDropbox, serving
from tests.conftest import patch_ssrf_dns

SECRET = "hunter2-uhk8o-secret"
HOST = "files.corp.internal"


def _texts(provider: str, missing: str = "folder or file") -> dict:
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


DROPBOX_TEXT = _texts("Dropbox")
ONEDRIVE_TEXT = _texts("OneDrive")


def _artifact(tmp_path):
    path = tmp_path / "ecm-artifact.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 64)
    return path


# ---------------------------------------------------------------------------
# Dropbox: what the HTTP API answers (bead nponj)
# ---------------------------------------------------------------------------

class HttpError(Exception):
    """An SDK-shaped error named ``HttpError`` with ``status_code`` and no ``resp``.

    The mapper reads the status off such an error by name; the helper tests at
    the end of this module use it.
    """

    def __init__(self, status_code: int, body: str = ""):
        self.request_id = "req-1"
        self.status_code = status_code
        self.body = body
        super().__init__(f"HttpError(req-1, {status_code}, {body!r})")


def _summary(status, summary):
    return (status, {"error_summary": summary, "error": {".tag": summary.split("/")[0]}})


_DROPBOX_REQUEST = httpx.Request("POST", "https://api.dropboxapi.com/2/files/list_folder")

# What every endpoint the operation reaches answers, and the category the
# operator sees. Each Dropbox body quotes SECRET or the host; none of it may
# reach the operator text.
DROPBOX_CASES = [
    (_summary(401, f"invalid_access_token/ password={SECRET}"), "auth"),
    (_summary(401, "expired_access_token/"), "auth"),
    (_summary(403, f"no_permission/ at {HOST}"), "permission"),
    (_summary(409, f"path/not_found/ token={SECRET}"), "not_found"),
    (_summary(409, "path_lookup/not_found/.."), "not_found"),
    (_summary(409, f"path/conflict/file/ at /{HOST}/ecm token={SECRET}"), "provider"),
    (_summary(429, "too_many_requests/"), "provider"),
    ((500, f"internal at {HOST}"), "provider"),
    ((409, f"not json, not_found token={SECRET}"), "provider"),
    (httpx.ConnectError(f"connect to {HOST} failed", request=_DROPBOX_REQUEST), "network"),
    (httpx.ReadTimeout(f"read from {HOST} timed out", request=_DROPBOX_REQUEST), "timeout"),
]
DROPBOX_IDS = [
    f"{type(a).__name__}-{cat}" if isinstance(a, BaseException) else f"{a[0]}-{cat}-{i}"
    for i, (a, cat) in enumerate(DROPBOX_CASES)
]
_DROPBOX_ENDPOINTS = (
    "files/upload", "users/get_current_account", "files/delete_v2", "files/list_folder",
)


@pytest.fixture
def dropbox_api():
    """The fake Dropbox API, served behind the real pinned transport."""
    fake = FakeDropbox()
    with serving(fake):
        yield fake


def _fail_everywhere(fake, answer):
    for endpoint in _DROPBOX_ENDPOINTS:
        fake.fail[endpoint] = answer


def _dropbox(_error=None):
    return get_adapter("dropbox", {"access_token": "synthetic-dropbox-token"})


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,category", DROPBOX_CASES, ids=DROPBOX_IDS)
async def test_dropbox_upload_and_test_show_fixed_category_text(
    tmp_path, caplog, dropbox_api, answer, category,
):
    _fail_everywhere(dropbox_api, answer)
    adapter = _dropbox()
    with caplog.at_level("DEBUG"):
        uploaded = await adapter.upload(_artifact(tmp_path), "/backups/a.zip")
        tested = await adapter.test_connection()

    assert uploaded.success is False and tested.success is False
    assert uploaded.error == DROPBOX_TEXT[category]
    assert tested.message == DROPBOX_TEXT[category]
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert SECRET not in logged
    assert "synthetic-dropbox-token" not in logged


@pytest.mark.asyncio
async def test_a_refused_refresh_grant_is_the_credentials_category(dropbox_api):
    adapter = get_adapter("dropbox", {
        "refresh_token": "revoked-refresh-token", "app_key": dropbox_api.app_key,
        "app_secret": dropbox_api.app_secret,
    })

    tested = await adapter.test_connection()

    assert tested.message == DROPBOX_TEXT["auth"]


# ---------------------------------------------------------------------------
# OneDrive
# ---------------------------------------------------------------------------

_REQUEST = httpx.Request("PUT", f"https://graph.microsoft.com/v1.0/me/drive/root:/{HOST}:/content")


def _status(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"Client error '{code}' for url '{_REQUEST.url}'",
        request=_REQUEST, response=httpx.Response(code, request=_REQUEST),
    )


ONEDRIVE_CASES = [
    (_status(401), "auth"),
    (_status(403), "permission"),
    (_status(404), "not_found"),
    (_status(302), "provider"),   # a redirect is not followed
    (_status(500), "provider"),
    (httpx.ConnectError(f"connect to {HOST} failed", request=_REQUEST), "network"),
    (httpx.ConnectTimeout(f"connect to {HOST} timed out", request=_REQUEST), "timeout"),
    (KeyError("access_token"), "provider"),
]
ONEDRIVE_IDS = [f"{type(e).__name__}-{cat}" for e, cat in ONEDRIVE_CASES]


def _onedrive(error):
    adapter = get_adapter("onedrive", {
        "client_id": "cid", "client_secret": "synthetic-client-secret", "tenant_id": "common",
    })
    adapter._get_token = AsyncMock(side_effect=error)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("error,category", ONEDRIVE_CASES, ids=ONEDRIVE_IDS)
async def test_onedrive_upload_and_test_show_fixed_category_text(tmp_path, error, category):
    adapter = _onedrive(error)
    uploaded = await adapter.upload(_artifact(tmp_path), "backups/a.zip")
    tested = await adapter.test_connection()

    assert uploaded.error == ONEDRIVE_TEXT[category]
    assert tested.message == ONEDRIVE_TEXT[category]


# ---------------------------------------------------------------------------
# delete and list_files, every adapter
# ---------------------------------------------------------------------------

def _s3(error):
    adapter = get_adapter("s3", {
        "bucket_name": "b", "access_key_id": "AKIA" + "X" * 16, "secret_access_key": "s" * 40,
    })
    client = MagicMock()
    client.delete_object.side_effect = error
    client.list_objects_v2.side_effect = error
    adapter._get_client = lambda: client
    return adapter, "S3", "bucket or object"


class _RaisingClient:
    def __init__(self, error):
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def delete(self, *args, **kwargs):
        raise self._error

    async def request(self, *args, **kwargs):
        raise self._error


def _webdav(error):
    adapter = get_adapter("webdav", {"base_url": f"https://{HOST}/dav", "username": "u", "password": "p"})
    return adapter, "WebDAV", "folder or file"


def _gdrive(error):
    adapter = get_adapter("gdrive", {
        "service_account_json": {"type": "service_account"}, "folder_id": "F1",
    })
    service = MagicMock()
    service.files.return_value.list.return_value.execute.side_effect = error
    adapter._validate_endpoint = lambda: None
    adapter._get_service = lambda: service
    return adapter, "Google Drive", "folder or file"


def _dropbox_entry(error):
    # The fake API's failures are set by the test (``_fail_everywhere``).
    return _dropbox(), "Dropbox", "folder or file"


def _onedrive_entry(error):
    return _onedrive(error), "OneDrive", "folder or file"


ADAPTERS = {
    "s3": _s3, "webdav": _webdav, "gdrive": _gdrive,
    "dropbox": _dropbox_entry, "onedrive": _onedrive_entry,
}


# googleapiclient.errors.HttpError's name and shape (``resp.status``); the
# stand-in above has the same name and ``status_code`` instead.
GoogleHttpError = type("HttpError", (Exception,), {})


def _error_for(name):
    """One error per adapter, each in the ``not_found`` category, each quoting SECRET."""
    if name == "s3":
        return ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": f"password={SECRET}"},
             "ResponseMetadata": {"HTTPStatusCode": 404}},
            "DeleteObject",
        )
    if name == "gdrive":
        error = GoogleHttpError(f"<HttpError 404 password={SECRET}>")
        error.resp = SimpleNamespace(status=404)
        return error
    if name == "dropbox":
        # What the fake API answers; the adapter raises HTTPStatusError on it.
        return _summary(409, f"path_lookup/not_found/ password={SECRET}")
    return httpx.HTTPStatusError(
        f"Client error '404' password={SECRET}",
        request=_REQUEST, response=httpx.Response(404, request=_REQUEST),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "list_files"])
@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_delete_and_list_log_the_category_and_no_secret(
    caplog, dropbox_api, name, operation,
):
    error = _error_for(name)
    adapter, provider, missing = ADAPTERS[name](error)
    category_text = _texts(provider, missing)["not_found"]
    if name == "dropbox":
        _fail_everywhere(dropbox_api, error)
        error_type = "HTTPStatusError"
    else:
        error_type = type(error).__name__

    with patch_ssrf_dns("93.184.216.34"), \
         patch.object(webdav_mod, "pinned_async_client", return_value=_RaisingClient(error)), \
         caplog.at_level("WARNING"):
        if operation == "delete":
            deleted = await adapter.delete("backups/a.zip")
            assert deleted is False
        else:
            listed = await adapter.list_files("backups")
            assert listed == []

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert category_text in logged
    assert error_type in logged
    assert SECRET not in logged


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------

def test_failure_log_text_has_category_type_and_scrubbed_detail():
    text = failure_log_text("Dropbox", HttpError(404, f"token={SECRET}"), "folder or file")
    assert text.startswith(DROPBOX_TEXT["not_found"])
    assert "HttpError" in text
    assert SECRET not in text


def test_failure_log_text_without_detail_keeps_only_the_type():
    text = failure_log_text("Google Drive", ValueError(f"folder {HOST}"), "folder or file", detail=False)
    assert text == _texts("Google Drive")["provider"] + " (ValueError)"


def test_the_mapper_reads_a_dropbox_status_code():
    assert provider_failure_text("Dropbox", HttpError(403), "folder or file") == DROPBOX_TEXT["permission"]
