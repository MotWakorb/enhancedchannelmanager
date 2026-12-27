"""A credentials-only PATCH to a OneDrive target is checked like any other (bead 4upwh).

The request model checks credentials against the ``provider_type`` in the
body. A PATCH that sends only ``credentials`` has none, so before this the
OneDrive tenant ID, Drive ID and folder checks (zbt74, hqn9c, hn5pn) did not
run and a malformed value was stored. Google Drive was fixed the same way in
9buo8: the route checks against the provider the target will have after the
request, the stored one when the body names none.

Credentials replace the stored set whole (ybr3u), so a credentials-only
PATCH has nothing to merge: the set it sends is the set that is checked and
stored. A refusal names the key, never the value, and leaves the stored set
as it was.

Layer: API integration. Router, request model, Fernet encryption and the
persisted row are real.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

GOOD = {
    "client_id": "f22c11e7-0000-4000-8000-000000004upw",
    "client_secret": "synthetic-client-secret-4upwh",
    "tenant_id": "contoso.onmicrosoft.com",
    "drive_id": "b!synthetic-drive_4upwh",
    "folder_path": "Backups/ECM",
}

# Each bad value, and the key a refusal must name.
BAD = [
    pytest.param("tenant_id", "evil.example/oauth2?x=", id="tenant-id-url"),
    pytest.param("tenant_id", "../../common", id="tenant-id-traversal"),
    pytest.param("drive_id", "b!abc/../../me/drive", id="drive-id-path"),
    pytest.param("drive_id", "abc?select=*", id="drive-id-query"),
    pytest.param("folder_path", "Backups/../../outside", id="folder-traversal"),
    pytest.param("folder_path", "Backups/bad|name", id="folder-forbidden-char"),
]


@pytest.fixture
def key_dir(tmp_path):
    from cloud_storage.crypto import reset_key_cache

    reset_key_cache()
    with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".k"), \
         patch("cloud_storage.crypto.CONFIG_DIR", tmp_path), \
         patch("routers.cloud_targets.journal"):
        yield
    reset_key_cache()


async def _create_onedrive(async_client) -> int:
    created = await async_client.post("/api/cloud-targets", json={
        "name": "Work OneDrive", "provider_type": "onedrive", "credentials": GOOD,
    })
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _stored_credentials(test_session, target_id: int) -> dict:
    from cloud_storage.crypto import decrypt_credentials
    from export_models import CloudStorageTarget

    test_session.expire_all()
    row = test_session.query(CloudStorageTarget).filter(CloudStorageTarget.id == target_id).one()
    return decrypt_credentials(row.credentials)


def _assert_refused_naming(response, key: str, bad: str) -> None:
    assert response.status_code == 422, response.text
    assert f"credentials.{key}" in response.text
    assert bad not in response.text
    assert json.dumps(bad)[1:-1] not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("with_provider", [False, True], ids=["credentials-only", "with-provider"])
@pytest.mark.parametrize(("key", "bad"), BAD)
async def test_update_refuses_a_malformed_onedrive_value(
    async_client, key_dir, test_session, key, bad, with_provider,
):
    target_id = await _create_onedrive(async_client)
    body = {"credentials": {**GOOD, key: bad}}
    if with_provider:
        body["provider_type"] = "onedrive"

    response = await async_client.patch(f"/api/cloud-targets/{target_id}", json=body)

    _assert_refused_naming(response, key, bad)
    assert _stored_credentials(test_session, target_id) == GOOD


@pytest.mark.asyncio
@pytest.mark.parametrize("drive_id", [None, "", "   "], ids=["missing", "empty", "whitespace"])
async def test_credentials_only_update_without_a_drive_id_is_named(
    async_client, key_dir, test_session, drive_id,
):
    target_id = await _create_onedrive(async_client)
    creds = {k: v for k, v in GOOD.items() if k != "drive_id"}
    if drive_id is not None:
        creds["drive_id"] = drive_id

    response = await async_client.patch(
        f"/api/cloud-targets/{target_id}", json={"credentials": creds},
    )

    assert response.status_code == 422, response.text
    assert "Drive ID (drive_id)" in response.text
    assert _stored_credentials(test_session, target_id) == GOOD


@pytest.mark.asyncio
async def test_credentials_only_update_with_a_good_set_is_stored(
    async_client, key_dir, test_session,
):
    target_id = await _create_onedrive(async_client)
    rotated = {**GOOD, "client_secret": "synthetic-rotated-secret-4upwh",
               "tenant_id": "00000000-1111-4222-8333-444444444444"}

    response = await async_client.patch(
        f"/api/cloud-targets/{target_id}", json={"credentials": rotated},
    )

    assert response.status_code == 200, response.text
    assert _stored_credentials(test_session, target_id) == rotated


@pytest.mark.asyncio
async def test_credentials_only_update_to_a_dropbox_target_is_checked_too(
    async_client, key_dir, test_session,
):
    """The route runs every provider's checks, so Dropbox (nponj) is covered as well."""
    created = await async_client.post("/api/cloud-targets", json={
        "name": "Dropbox", "provider_type": "dropbox",
        "credentials": {"refresh_token": "synthetic-refresh-4upwh", "app_key": "synthetic-app"},
    })
    assert created.status_code == 201, created.text

    response = await async_client.patch(
        f"/api/cloud-targets/{created.json()['id']}",
        json={"credentials": {"refresh_token": "synthetic-refresh-4upwh-2"}},
    )

    assert response.status_code == 422, response.text
    assert "credentials.app_key" in response.text
    assert "synthetic-refresh-4upwh-2" not in response.text
