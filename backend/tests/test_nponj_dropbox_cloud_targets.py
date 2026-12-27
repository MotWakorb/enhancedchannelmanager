"""Dropbox is a supported cloud target (bead nponj).

The adapter now goes through the SSRF chokepoint, so Dropbox joins
``SUPPORTED_PROVIDERS``: Test Connection reaches the adapter and the DBAS
backup task uploads to it. The cloud-target API checks a Dropbox credential
set at the boundary: a refresh token with its app key, or an access token.
A refresh token without the app key is refused with 422 and the value is not
echoed.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from cloud_storage import SUPPORTED_PROVIDERS
from tests._fake_dropbox import FakeDropbox, serving

REFRESH = {
    "refresh_token": "synthetic-refresh-token",
    "app_key": "synthetic-app-key",
    "app_secret": "synthetic-app-secret",
}


def test_dropbox_is_supported():
    assert "dropbox" in SUPPORTED_PROVIDERS


def test_the_backup_task_uploads_to_dropbox():
    from tasks import dbas_backup

    assert "dropbox" in dbas_backup._SUPPORTED_UPLOAD_PROVIDERS


@pytest.mark.asyncio
@pytest.mark.parametrize("creds", [REFRESH, {"access_token": "synthetic-dropbox-token"}],
                         ids=["refresh", "access-token"])
async def test_inline_test_reaches_the_adapter(async_client, creds):
    fake = FakeDropbox()

    with serving(fake):
        response = await async_client.post("/api/cloud-targets/test", json={
            "provider_type": "dropbox", "credentials": creds,
        })

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True, body
    assert body["message"] == "Connected as Synthetic Owner"
    assert ("account", None) in fake.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/cloud-targets", "/api/cloud-targets/test"])
@pytest.mark.parametrize("creds", [
    {"refresh_token": "synthetic-refresh-token"},
    {"refresh_token": "synthetic-refresh-token", "app_secret": "synthetic-app-secret"},
], ids=["token-only", "token-and-secret"])
async def test_a_refresh_token_without_the_app_key_is_refused(async_client, path, creds):
    with patch("routers.cloud_targets.get_adapter") as get_adapter:
        response = await async_client.post(path, json={
            "name": "Dropbox", "provider_type": "dropbox", "credentials": creds,
        })

    assert response.status_code == 422
    assert "app_key" in response.text
    for value in creds.values():
        assert value not in response.text
    get_adapter.assert_not_called()


@pytest.mark.asyncio
async def test_a_set_with_no_token_is_refused_naming_the_refresh_token(async_client):
    response = await async_client.post("/api/cloud-targets", json={
        "name": "Dropbox", "provider_type": "dropbox",
        "credentials": {"app_key": "synthetic-app-key"},
    })

    assert response.status_code == 422
    assert "refresh_token" in response.text
    assert "synthetic-app-key" not in response.text


@pytest.mark.asyncio
@patch("routers.cloud_targets.journal")
@pytest.mark.parametrize("creds", [REFRESH, {"access_token": "synthetic-dropbox-token"}],
                         ids=["refresh", "access-token"])
async def test_a_complete_set_is_saved_and_masked(_journal, async_client, creds):
    response = await async_client.post("/api/cloud-targets", json={
        "name": "Dropbox", "provider_type": "dropbox", "credentials": creds,
        "upload_path": "/ecm",
    })

    assert response.status_code == 201, response.text
    for value in creds.values():
        assert value not in response.text
