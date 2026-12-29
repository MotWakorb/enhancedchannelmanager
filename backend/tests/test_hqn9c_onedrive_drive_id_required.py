"""A OneDrive target needs a Drive ID (bead hqn9c).

ECM signs in to Microsoft Graph as an app (client credentials). With no Drive
ID the adapter used ``/me/drive``, which Graph does not support for app-only
sign-in, so a target without one could never upload and Test Connection said
only "OneDrive request failed". Now:

* create, update and the inline Test Connection refuse a OneDrive credential
  set whose Drive ID is missing or blank with 422, naming "Drive ID";
* a target saved before this still loads. Its Test Connection and its
  scheduled backup fail with fixed text naming the Drive ID, and nothing is
  sent to Microsoft: the adapter refuses before the token request.

Layer: router or task, factory and adapter are real; below the pinned
transport the socket layer is a recorder that answers nothing, so any
request at all fails the test.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

import database
from cloud_storage import get_adapter
from routers.backup import BackupArtifact
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    socket_guard,
)

DRIVE_ID_TEXT = "OneDrive needs a Drive ID; set it on the cloud target"

WITH_DRIVE = {
    "client_id": "f22c11e7-0000-4000-8000-0000000hqn9c",
    "client_secret": "synthetic-client-secret-hqn9c",
    "tenant_id": "contoso.onmicrosoft.com",
    "drive_id": "b!synthetic-drive_01",
}
NO_DRIVE = {k: v for k, v in WITH_DRIVE.items() if k != "drive_id"}

# Missing, empty and whitespace-only are all "no Drive ID".
BLANK_DRIVES = [
    pytest.param(NO_DRIVE, id="missing"),
    pytest.param({**NO_DRIVE, "drive_id": ""}, id="empty"),
    pytest.param({**NO_DRIVE, "drive_id": "   "}, id="whitespace"),
]


@pytest.fixture
def no_network(monkeypatch, socket_guard):
    """Record every request that reaches the socket layer; answer none."""
    seen: list[httpx.Request] = []

    class Refuse(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            seen.append(request)
            raise httpx.ConnectError("hqn9c: no request may be sent", request=request)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Refuse)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Refuse)
    install_resolver(monkeypatch, ["20.190.151.68"])
    return seen


@pytest.fixture
def key_dir(tmp_path):
    from cloud_storage.crypto import reset_key_cache

    reset_key_cache()
    with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".test_key"), \
         patch("cloud_storage.crypto.CONFIG_DIR", tmp_path):
        yield tmp_path
    reset_key_cache()


def _assert_names_drive_id(response):
    assert response.status_code == 422, response.text
    assert "Drive ID" in response.text


# --- the API refuses a set without one ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", BLANK_DRIVES)
@patch("routers.cloud_targets.journal")
async def test_create_refuses_a_onedrive_target_without_a_drive_id(
    _journal, async_client, key_dir, credentials,
):
    response = await async_client.post("/api/cloud-targets", json={
        "name": "No drive", "provider_type": "onedrive", "credentials": credentials,
    })

    _assert_names_drive_id(response)
    listed = await async_client.get("/api/cloud-targets")
    assert listed.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", BLANK_DRIVES)
@patch("routers.cloud_targets.journal")
async def test_update_refuses_a_onedrive_set_without_a_drive_id(
    _journal, async_client, key_dir, credentials,
):
    created = await async_client.post("/api/cloud-targets", json={
        "name": "Work OneDrive", "provider_type": "onedrive", "credentials": WITH_DRIVE,
    })
    assert created.status_code == 201, created.text

    response = await async_client.patch(
        f"/api/cloud-targets/{created.json()['id']}", json={"credentials": credentials},
    )

    _assert_names_drive_id(response)


@pytest.mark.asyncio
@patch("routers.cloud_targets.journal")
async def test_switching_a_target_to_onedrive_needs_a_drive_id(_journal, async_client, key_dir):
    created = await async_client.post("/api/cloud-targets", json={
        "name": "Was WebDAV", "provider_type": "webdav",
        "credentials": {"base_url": "https://nas.example.com/dav"},
    })
    assert created.status_code == 201, created.text

    response = await async_client.patch(f"/api/cloud-targets/{created.json()['id']}", json={
        "provider_type": "onedrive", "credentials": NO_DRIVE,
    })

    _assert_names_drive_id(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", BLANK_DRIVES)
async def test_inline_test_refuses_a_onedrive_set_without_a_drive_id(
    async_client, no_network, credentials,
):
    with patch("routers.cloud_targets.get_adapter") as get_adapter_mock:
        response = await async_client.post("/api/cloud-targets/test", json={
            "provider_type": "onedrive", "credentials": credentials,
        })

    _assert_names_drive_id(response)
    get_adapter_mock.assert_not_called()
    assert no_network == []


@pytest.mark.asyncio
@patch("routers.cloud_targets.journal")
async def test_a_complete_onedrive_set_is_still_accepted(_journal, async_client, key_dir):
    response = await async_client.post("/api/cloud-targets", json={
        "name": "Work OneDrive", "provider_type": "onedrive", "credentials": WITH_DRIVE,
    })

    assert response.status_code == 201, response.text


# --- a target saved without one still loads, and says what is wrong -----------


def _saved_without_drive(test_session):
    from cloud_storage.crypto import encrypt_credentials
    from export_models import CloudStorageTarget

    target = CloudStorageTarget(
        name="Old OneDrive", provider_type="onedrive",
        credentials=encrypt_credentials(dict(NO_DRIVE)), upload_path="/daily",
        enabled=True, credential_version=1, token_revoked_at=None, insecure=False,
    )
    test_session.add(target)
    test_session.commit()
    return target


@pytest.mark.asyncio
async def test_a_saved_target_without_a_drive_id_loads_and_its_test_names_it(
    async_client, test_session, key_dir, no_network,
):
    target = _saved_without_drive(test_session)

    # The editor loads targets from the list.
    listed = await async_client.get("/api/cloud-targets")
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    loaded = [row for row in rows if row["id"] == target.id]
    assert len(loaded) == 1, rows
    assert loaded[0]["provider_type"] == "onedrive"

    response = await async_client.post(f"/api/cloud-targets/{target.id}/test")

    assert response.status_code == 200, response.text
    assert response.json()["success"] is False
    assert response.json()["message"] == DRIVE_ID_TEXT
    assert no_network == []


@pytest.fixture
def _wire_db(test_engine, monkeypatch):
    monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    ))


@pytest.mark.asyncio
async def test_a_scheduled_backup_to_it_fails_naming_the_drive_id(
    _wire_db, test_session, key_dir, no_network, tmp_path,
):
    from models import JournalEntry
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    target = _saved_without_drive(test_session)

    async def _fake_build(dest_dir=None, **_kwargs):
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        zip_path = dest_dir / "ecm-backup-2026-12-27_120000.zip"
        zip_path.write_bytes(b"PK\x03\x04hqn9c")
        sha = hashlib.sha256(b"PK\x03\x04hqn9c").hexdigest()
        sidecar = Path(str(zip_path) + ".sha256")
        sidecar.write_text("%s  %s\n" % (sha, zip_path.name))
        return BackupArtifact(
            zip_path=zip_path, sidecar_path=sidecar,
            schema_version=1, sha256=sha, file_count=1,
        )

    notify = AsyncMock(return_value={"id": 1})
    with patch.object(dbas_backup, "BACKUPS_DIR", tmp_path / "backups"), \
         patch.object(dbas_backup, "build_backup_artifact", side_effect=_fake_build), \
         patch.object(dbas_backup, "create_notification_internal", notify):
        task = DbasBackupTask()
        task.update_config({
            "cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}],
        })
        result = await task.execute()

    assert result.details["upload"]["run_result"] == "failed"
    failures = test_session.query(JournalEntry).filter(
        JournalEntry.action_type == "cloud_upload_failed",
    ).all()
    # Two rows: the per-destination audit row (outcome flags only, by design)
    # and the failure row, which carries the reason.
    assert any(DRIVE_ID_TEXT in row.description for row in failures), [
        row.description for row in failures
    ]
    assert all("OneDrive request failed" not in row.description for row in failures)
    messages = [c.kwargs.get("message", "") for c in notify.await_args_list]
    assert any(DRIVE_ID_TEXT in m for m in messages), messages
    assert no_network == []


# --- the adapter refuses before any request ------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", BLANK_DRIVES)
async def test_the_adapter_sends_nothing_without_a_drive_id(
    no_network, tmp_path, caplog, credentials,
):
    caplog.set_level(logging.DEBUG)
    adapter = get_adapter("onedrive", dict(credentials))
    artifact = tmp_path / "ecm-backup-2026-12-27_120000.zip"
    artifact.write_bytes(b"PK")

    uploaded = await adapter.upload(artifact, "daily/" + artifact.name)
    tested = await adapter.test_connection()
    listed = await adapter.list_files("daily")
    deleted = await adapter.delete("daily/" + artifact.name)

    assert (uploaded.success, uploaded.error) == (False, DRIVE_ID_TEXT)
    assert (tested.success, tested.message) == (False, DRIVE_ID_TEXT)
    assert listed == []
    assert deleted is False
    assert no_network == []
    assert all(WITH_DRIVE["client_secret"] not in r.getMessage() for r in caplog.records)
