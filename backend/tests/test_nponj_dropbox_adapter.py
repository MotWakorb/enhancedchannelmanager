"""The Dropbox adapter speaks Dropbox's HTTP API on httpx (bead nponj).

It used the ``dropbox`` SDK, which is not a dependency, so the adapter could
not run in the image. It now calls the HTTP API directly through
``SSRFPinnedTransport``:

* auth: a refresh token and the app key (the app secret too unless the app
  uses PKCE) are exchanged at ``api.dropboxapi.com/oauth2/token`` for a
  short-lived access token. An access token alone still works, for a legacy
  long-lived token;
* upload: one ``files/upload`` up to ``_CHUNK_SIZE`` bytes, an upload session
  (start, append, finish) above it, overwriting the file;
* listing: ``files/list_folder`` then ``files/list_folder/continue`` while
  ``has_more`` is true, up to ``_MAX_LIST_PAGES`` pages;
* delete, test connection, and retention over list and delete;
* every failure is fixed category text with no Dropbox error text, and no
  token reaches the log.

The Dropbox API here is an in-memory fake (``tests/_fake_dropbox.py``) built
from Dropbox's documentation. These tests prove the adapter's code paths,
not the real service's behaviour.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest

from cloud_storage import dropbox_adapter, get_adapter
from cloud_storage.dropbox_adapter import DropboxAdapter
from dbas import retention
from tests._fake_dropbox import CONTENT_HOST, FakeDropbox, serving

TOKEN = "synthetic-dropbox-token"
REFRESH = {
    "refresh_token": "synthetic-refresh-token",
    "app_key": "synthetic-app-key",
    "app_secret": "synthetic-app-secret",
}
AUTH_TEXT = "Dropbox did not accept the credentials; check them on the cloud target"
NOT_FOUND_TEXT = "Dropbox could not find the folder or file; check the cloud target settings"
PROVIDER_TEXT = "Dropbox request failed; see the server log for details"


def _adapter(**creds):
    return get_adapter("dropbox", creds or {"access_token": TOKEN})


def _artifact(tmp_path, size=64, name="a.zip"):
    path = tmp_path / name
    path.write_bytes(bytes(i % 251 for i in range(size)))
    return path


def _logged(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# No SDK
# ---------------------------------------------------------------------------

def test_the_adapter_imports_neither_the_sdk_nor_requests():
    source = dropbox_adapter.__file__
    with open(source) as handle:
        text = handle.read()
    assert "import dropbox" not in text
    assert "import requests" not in text
    assert "from requests" not in text


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("creds", [
    {},
    {"app_key": "key-value-1", "app_secret": "secret-value-2"},
    {"refresh_token": "refresh-value-3"},
    {"refresh_token": "refresh-value-3", "app_secret": "secret-value-2"},
    {"access_token": "  "},
], ids=["nothing", "app-only", "refresh-without-key", "refresh-and-secret-only", "blank-token"])
def test_an_incomplete_credential_set_is_refused_without_naming_a_value(creds):
    with pytest.raises(ValueError) as caught:
        DropboxAdapter(creds)
    for value in creds.values():
        if value.strip():
            assert value not in str(caught.value)


@pytest.mark.asyncio
async def test_a_refresh_token_is_exchanged_once_for_an_access_token(tmp_path):
    fake = FakeDropbox()
    adapter = _adapter(**REFRESH)

    with serving(fake):
        tested = await adapter.test_connection()
        uploaded = await adapter.upload(_artifact(tmp_path), "ecm/a.zip")

    assert tested.success is True, tested.message
    assert uploaded.success is True, uploaded.error
    assert [c for c in fake.calls if c[0] == "token"] == [("token", "refresh_token")]
    auth = {r.headers.get("Authorization") for r in fake.requests if r.url.path.startswith("/2/")}
    assert auth == {f"Bearer {fake.issued_token}"}


@pytest.mark.asyncio
async def test_a_pkce_app_refreshes_without_a_secret():
    fake = FakeDropbox(app_secret=None)
    adapter = _adapter(refresh_token=REFRESH["refresh_token"], app_key=REFRESH["app_key"])

    with serving(fake):
        tested = await adapter.test_connection()

    assert tested.success is True, tested.message
    token_request = fake.requests[0]
    assert token_request.url.path == "/oauth2/token"
    assert b"client_secret" not in token_request.content


@pytest.mark.asyncio
async def test_the_refresh_flow_wins_over_a_stored_access_token():
    fake = FakeDropbox(access_token="stale-token")
    adapter = _adapter(access_token="stale-token", **REFRESH)

    with serving(fake):
        await adapter.test_connection()

    assert fake.calls[0] == ("token", "refresh_token")


@pytest.mark.asyncio
async def test_a_refused_refresh_token_is_the_credentials_category(caplog):
    fake = FakeDropbox(refresh_token="another-token")
    adapter = _adapter(**REFRESH)

    with serving(fake), caplog.at_level(logging.DEBUG):
        tested = await adapter.test_connection()

    assert tested.success is False
    assert tested.message == AUTH_TEXT
    assert "malformed" not in tested.message
    logged = _logged(caplog)
    for secret in REFRESH.values():
        assert secret not in logged


@pytest.mark.asyncio
async def test_a_refused_access_token_is_the_credentials_category():
    fake = FakeDropbox(access_token="another-token")

    with serving(fake):
        tested = await _adapter().test_connection()

    assert tested.success is False
    assert tested.message == AUTH_TEXT


# ---------------------------------------------------------------------------
# Test connection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_test_connection_names_the_account():
    fake = FakeDropbox()

    with serving(fake):
        tested = await _adapter().test_connection()

    assert tested.success is True
    assert tested.message == "Connected as Synthetic Owner"
    assert tested.provider_info == {
        "account_name": "Synthetic Owner", "email": "owner@example.invalid",
    }
    assert fake.calls == [("account", None)]


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_small_file_is_one_overwriting_upload(tmp_path):
    fake = FakeDropbox()
    artifact = _artifact(tmp_path, size=100)

    with serving(fake):
        result = await _adapter().upload(artifact, "/ecm//daily/./a.zip")

    assert result.success is True, result.error
    assert result.remote_url == "dropbox:///ecm/daily/a.zip"
    assert result.file_size == 100
    assert fake.files == {"ecm/daily/a.zip": artifact.read_bytes()}
    [(op, arg)] = fake.calls
    assert op == "upload"
    assert arg["path"] == "/ecm/daily/a.zip"
    assert arg["mode"] == "overwrite"
    assert arg["autorename"] is False
    assert {r.headers["Host"] for r in fake.requests} == {CONTENT_HOST}


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [25, 24, 23, 9])
async def test_a_large_file_goes_through_an_upload_session(tmp_path, monkeypatch, size):
    monkeypatch.setattr(dropbox_adapter, "_CHUNK_SIZE", 8)
    fake = FakeDropbox()
    artifact = _artifact(tmp_path, size=size)

    with serving(fake):
        result = await _adapter().upload(artifact, "ecm/a.zip")

    assert result.success is True, result.error
    assert result.file_size == size
    assert fake.files == {"ecm/a.zip": artifact.read_bytes()}
    ops = [c[0] for c in fake.calls]
    assert ops[0] == "start" and ops[-1] == "finish"
    assert "upload" not in ops
    offsets = [c[1] for c in fake.calls if c[0] in ("append", "finish")]
    assert offsets == list(range(8, size, 8))
    finish = fake.calls[-1]
    assert finish[3]["path"] == "/ecm/a.zip"
    assert finish[3]["mode"] == "overwrite"
    # No request carries more than one chunk.
    assert max(len(r.content) for r in fake.requests) <= 8


@pytest.mark.asyncio
async def test_a_file_of_exactly_one_chunk_is_a_single_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(dropbox_adapter, "_CHUNK_SIZE", 8)
    fake = FakeDropbox()

    with serving(fake):
        result = await _adapter().upload(_artifact(tmp_path, size=8), "a.zip")

    assert result.success is True
    assert [c[0] for c in fake.calls] == ["upload"]


@pytest.mark.asyncio
async def test_a_failed_append_fails_the_upload_with_fixed_text(tmp_path, monkeypatch):
    monkeypatch.setattr(dropbox_adapter, "_CHUNK_SIZE", 8)
    fake = FakeDropbox()
    fake.fail["files/upload_session/append_v2"] = (409, {
        "error_summary": "incorrect_offset/.. secret-remote-detail",
        "error": {".tag": "incorrect_offset"},
    })

    with serving(fake):
        result = await _adapter().upload(_artifact(tmp_path, size=30), "a.zip")

    assert result.success is False
    assert result.error == PROVIDER_TEXT
    assert "finish" not in [c[0] for c in fake.calls]
    assert fake.files == {}


@pytest.mark.asyncio
async def test_a_non_ascii_name_is_escaped_in_the_argument_header(tmp_path):
    fake = FakeDropbox()

    with serving(fake):
        result = await _adapter().upload(_artifact(tmp_path), "écm/sauvegarde-ü.zip")

    assert result.success is True, result.error
    raw = fake.requests[0].headers["Dropbox-API-Arg"]
    assert raw.isascii()
    assert json.loads(raw)["path"] == "/écm/sauvegarde-ü.zip"
    assert "écm/sauvegarde-ü.zip" in fake.files


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["ecm/../other/f.zip", "ecm\\f.zip", "C:/f.zip", "ecm/\x07/f.zip", "/", ""])
async def test_upload_refuses_a_bad_path_before_any_request(tmp_path, remote):
    fake = FakeDropbox()

    with serving(fake):
        result = await _adapter().upload(_artifact(tmp_path), remote)

    assert result.success is False
    assert result.error.startswith("The Dropbox path is not valid: ")
    assert fake.requests == []


@pytest.mark.asyncio
async def test_an_upload_failure_shows_no_dropbox_error_text_and_logs_no_token(tmp_path, caplog):
    fake = FakeDropbox()
    remote_text = "path/insufficient_space/ remote-detail-marker"
    fake.fail["files/upload"] = (409, {"error_summary": remote_text, "error": {".tag": "path"}})

    with serving(fake), caplog.at_level(logging.DEBUG):
        result = await _adapter().upload(_artifact(tmp_path), "ecm/a.zip")

    assert result.success is False
    assert result.error == PROVIDER_TEXT
    assert "remote-detail-marker" not in result.error
    assert TOKEN not in _logged(caplog)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_removes_the_normal_form_path():
    fake = FakeDropbox(["ecm/ecm-backup-1.zip"])

    with serving(fake):
        deleted = await _adapter().delete("/ecm//./ecm-backup-1.zip")

    assert deleted is True
    assert fake.calls == [("delete", "/ecm/ecm-backup-1.zip")]
    assert fake.files == {}


@pytest.mark.asyncio
async def test_a_missing_file_is_not_deleted_and_logged_as_not_found(caplog):
    fake = FakeDropbox()

    with serving(fake), caplog.at_level(logging.WARNING):
        deleted = await _adapter().delete("ecm/gone.zip")

    assert deleted is False
    assert NOT_FOUND_TEXT in _logged(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["ecm/../other/f.zip", "ecm\\f.zip", "/"])
async def test_delete_refuses_a_bad_path_before_any_request(remote):
    fake = FakeDropbox()

    with serving(fake):
        deleted = await _adapter().delete(remote)

    assert deleted is False
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("remote, sent", [
    ("ecm", "/ecm"), ("/ecm//daily/", "/ecm/daily"), ("/", ""), ("", ""),
])
async def test_list_files_lists_the_normal_form(remote, sent):
    fake = FakeDropbox(["ecm/daily/ecm-backup-1.zip", "ecm/ecm-backup-1.zip", "ecm-backup-1.zip"])

    with serving(fake):
        names = await _adapter().list_files(remote)

    assert names == ["ecm-backup-1.zip"]
    assert fake.calls == [("list", sent)]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["ecm/../other", "ecm\\x"])
async def test_list_files_refuses_a_bad_path_before_any_request(remote):
    fake = FakeDropbox()

    with serving(fake):
        names = await _adapter().list_files(remote)

    assert names == []
    assert fake.requests == []


@pytest.mark.asyncio
async def test_a_missing_folder_lists_nothing():
    with serving(FakeDropbox()):
        names = await _adapter().list_files("nowhere")
    assert names == []


# Paging (has_more, the cursor, the page cap) is covered in
# tests/test_ine6c_gdrive_dropbox_paging.py over the same fake API.

@pytest.mark.asyncio
@pytest.mark.parametrize("entries", [
    "not-a-list", [{"name": 7}], [{"no-name": "x"}], ["a.zip"],
])
async def test_a_malformed_listing_lists_nothing(entries):
    fake = FakeDropbox()
    fake._rpc_files_list_folder = lambda arg: _malformed(entries)

    with serving(fake):
        names = await _adapter().list_files("ecm")

    assert names == []


def _malformed(entries):
    return httpx.Response(200, json={"entries": entries, "has_more": False, "cursor": "c"})


# ---------------------------------------------------------------------------
# Retention over the real adapter
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _name(days_ago: int) -> str:
    return "ecm-backup-%s.zip" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


@pytest.fixture
def _quiet_journal(monkeypatch):
    monkeypatch.setattr(retention.journal, "log_entry", MagicMock())


@pytest.mark.asyncio
async def test_retention_prunes_the_oldest_backups(_quiet_journal):
    fake = FakeDropbox(["ecm/" + _name(d) for d in range(5)] + ["ecm/notes.txt"])

    with serving(fake):
        summary = await retention.prune_cloud_destination(
            adapter=_adapter(), remote_dir="ecm", dest_name="Office target",
            verified_success=True, last_n=2, max_age_days=3650, now=_NOW,
        )

    assert summary == {"deleted": 3, "failed": 0, "skipped_reason": None}
    assert fake.names() == {"ecm/" + _name(0), "ecm/" + _name(1), "ecm/notes.txt"}
