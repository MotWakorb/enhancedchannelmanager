"""A Google Drive Folder ID is shape-checked when a target is saved (bead 9buo8).

The adapter refuses a Folder ID that is not a Drive ID (letters, digits, ``-``
and ``_``) before it reaches a URL. The API now refuses one too, with 422 and
text naming "Folder ID" that never quotes the value: on create, on update
(with or without ``provider_type`` in the body) and on the inline Test
Connection. A target saved before this check with such an ID still loads and
can still be edited; its Test Connection and its backups fail with the same
named text instead of a bare exception type.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from tests._fake_google_drive import service_account

BAD_IDS = ["../../drive/v3/about", "abc?x=1", "a/b", "id with space", "é"]
GOOD_ID = "1AbC-dEf_123"
NAMED = "Folder ID"


def _creds(folder_id):
    return {"service_account_json": json.dumps(service_account()), "folder_id": folder_id}


def _assert_refused(response, bad):
    assert response.status_code == 422, response.text
    assert NAMED in response.text
    assert bad not in response.text
    assert json.dumps(bad)[1:-1] not in response.text


@pytest.fixture
def crypto_dir(tmp_path):
    from cloud_storage.crypto import reset_key_cache

    reset_key_cache()
    with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".k"), \
         patch("cloud_storage.crypto.CONFIG_DIR", tmp_path), \
         patch("routers.cloud_targets.journal"):
        yield
    reset_key_cache()


async def _create(async_client, folder_id=GOOD_ID, name="Drive"):
    return await async_client.post("/api/cloud-targets", json={
        "name": name, "provider_type": "gdrive", "upload_path": "/",
        "credentials": _creds(folder_id),
    })


def _store_bad_target(test_session, bad):
    """A row saved before the check, with the bad ID encrypted as stored."""
    from cloud_storage.crypto import encrypt_credentials
    from tests.tasks.test_dbas_backup_upload import _make_target

    return _make_target(
        test_session, name="Old Drive", provider_type="gdrive", upload_path="/",
        credentials=encrypt_credentials(_creds(bad)),
    )


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_IDS)
async def test_create_refuses_a_bad_folder_id(async_client, crypto_dir, bad):
    response = await _create(async_client, bad)
    _assert_refused(response, bad)


@pytest.mark.asyncio
async def test_create_accepts_a_drive_id(async_client, crypto_dir):
    response = await _create(async_client)
    assert response.status_code == 201, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_IDS)
async def test_inline_test_refuses_a_bad_folder_id(async_client, bad):
    response = await async_client.post("/api/cloud-targets/test", json={
        "provider_type": "gdrive", "credentials": _creds(bad),
    })
    _assert_refused(response, bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_provider", [True, False], ids=["with-provider", "credentials-only"])
@pytest.mark.parametrize("bad", BAD_IDS[:2])
async def test_update_refuses_a_bad_folder_id(async_client, crypto_dir, bad, with_provider):
    created = await _create(async_client)
    body = {"credentials": _creds(bad)}
    if with_provider:
        body["provider_type"] = "gdrive"

    response = await async_client.patch(f"/api/cloud-targets/{created.json()['id']}", json=body)

    _assert_refused(response, bad)


@pytest.mark.asyncio
async def test_another_provider_keeps_its_own_rules(async_client, crypto_dir):
    """``folder_id`` means nothing to S3; only Google Drive checks it."""
    response = await async_client.post("/api/cloud-targets", json={
        "name": "S3", "provider_type": "s3", "upload_path": "/",
        "credentials": {"bucket_name": "b", "access_key_id": "k", "secret_access_key": "s",
                        "folder_id": "a/b"},
    })
    assert response.status_code == 201, response.text


# ---------------------------------------------------------------------------
# A target saved before the check
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_stored_bad_id_still_loads_and_edits(async_client, crypto_dir, test_session):
    bad = BAD_IDS[0]
    target = _store_bad_target(test_session, bad)

    listed = await async_client.get("/api/cloud-targets")
    renamed = await async_client.patch(f"/api/cloud-targets/{target.id}", json={"enabled": False})

    assert listed.status_code == 200, listed.text
    assert [t["name"] for t in listed.json()] == ["Old Drive"]
    assert bad not in listed.text
    assert renamed.status_code == 200, renamed.text


@pytest.mark.asyncio
async def test_a_stored_bad_id_tests_with_the_named_text(async_client, crypto_dir, test_session):
    bad = BAD_IDS[0]
    target = _store_bad_target(test_session, bad)

    response = await async_client.post(f"/api/cloud-targets/{target.id}/test")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert NAMED in body["message"]
    assert "ValueError" not in body["message"]
    assert bad not in response.text


@pytest.mark.asyncio
async def test_a_stored_bad_id_fails_its_backup_with_the_named_text(
    test_engine, test_session, monkeypatch, tmp_path,
):
    """The real factory and adapter run; only the artifact build and the key are stubbed."""
    from sqlalchemy.orm import sessionmaker

    import database
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask
    from tests.tasks.test_dbas_backup_upload import _fake_artifact, _make_target

    bad = BAD_IDS[0]
    monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    ))
    target = _make_target(test_session, name="Old Drive", provider_type="gdrive", upload_path="/")
    notify = AsyncMock(return_value={"id": 1})

    async def _fake_build(dest_dir=None, **_kwargs):
        return _fake_artifact(dest_dir)

    with patch.object(dbas_backup, "BACKUPS_DIR", Path(tmp_path) / "backups"), \
         patch.object(dbas_backup, "build_backup_artifact", side_effect=_fake_build), \
         patch.object(dbas_backup, "create_notification_internal", notify), \
         patch("cloud_storage.crypto.decrypt_credentials", return_value=_creds(bad)):
        task = DbasBackupTask()
        task.update_config({"cloud_targets": [
            {"cloud_target_id": target.id, "cloud_credential_version": 1},
        ]})
        result = await task.execute()

    assert result.details["upload"]["run_result"] == "failed"
    messages = " ".join(c.kwargs.get("message", "") for c in notify.await_args_list)
    assert "Old Drive" in messages
    assert NAMED in messages
    assert bad not in messages
