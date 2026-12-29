"""A cloud target save never stores what a read returns instead of a secret (bead 2vnvb).

``GET /api/cloud-targets`` masks every credential value as ``"***"`` plus its
last four characters (``"***"`` alone for eight characters or fewer), and
returns ``credentials: {"error": "Could not decrypt"}`` for a row whose
ciphertext cannot be decrypted. Before this bead a client that read a target,
edited it and wrote the whole object back had the masks stored as the
credentials: every required key was present, so the completeness check
(bead ybr3u) passed, and the real secret was replaced by its mask. The
unreadable shape was refused only by accident, as an incomplete set (422).

Sync targets refuse all of these (beads ev1y8 and 5zt83); cloud targets now
use the same check (``credential_echo.refuse_credential_echo``), on create and
update, with a 400 that names fields and never values. The values are synthetic.
"""
from __future__ import annotations

import pytest

from cloud_storage.crypto import decrypt_credentials
from credential_sentinel import REDACTION_SENTINEL
from export_models import CloudStorageTarget

REAL_CREDS = {
    "bucket_name": "bucket-2vnvb",
    "access_key_id": "AKIA2VNVBEXAMPLE01",
    "secret_access_key": "secret-2vnvb-synthetic-key-01",
}
UNREADABLE = "not-a-fernet-token"


async def _create(async_client, credentials=REAL_CREDS, name="offsite"):
    resp = await async_client.post(
        "/api/cloud-targets",
        json={"name": name, "provider_type": "s3", "credentials": credentials, "upload_path": "/ecm"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _row(test_session, target_id) -> CloudStorageTarget:
    test_session.expire_all()
    return test_session.query(CloudStorageTarget).filter_by(id=target_id).first()


async def _read(async_client, target_id) -> dict:
    resp = await async_client.get("/api/cloud-targets")
    assert resp.status_code == 200
    [target] = [t for t in resp.json() if t["id"] == target_id]
    return target


@pytest.mark.asyncio
async def test_the_unreadable_read_shape_echoed_back_is_a_400_and_nothing_changes(
    async_client, test_session,
):
    target_id = await _create(async_client)
    row = _row(test_session, target_id)
    row.credentials = UNREADABLE
    test_session.commit()
    read = await _read(async_client, target_id)
    assert read["credentials"] == {"error": "Could not decrypt"}

    resp = await async_client.patch(
        f"/api/cloud-targets/{target_id}",
        json={"name": "renamed", "credentials": read["credentials"]},
    )

    assert resp.status_code == 400
    assert "could not be decrypted" in resp.json()["detail"]
    row = _row(test_session, target_id)
    assert (row.credentials, row.name) == (UNREADABLE, "offsite")


@pytest.mark.asyncio
async def test_the_masked_read_echoed_back_is_a_400_and_the_secret_is_kept(async_client, test_session):
    target_id = await _create(async_client)
    read = await _read(async_client, target_id)
    assert read["credentials"]["secret_access_key"] == "***y-01"

    resp = await async_client.patch(
        f"/api/cloud-targets/{target_id}", json={"credentials": read["credentials"]},
    )

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "masked value" in detail
    assert "credentials.secret_access_key" in detail
    assert "y-01" not in detail
    assert decrypt_credentials(_row(test_session, target_id).credentials) == REAL_CREDS


@pytest.mark.asyncio
async def test_the_redaction_placeholder_is_refused(async_client, test_session):
    target_id = await _create(async_client)

    resp = await async_client.patch(
        f"/api/cloud-targets/{target_id}",
        json={"credentials": {**REAL_CREDS, "secret_access_key": REDACTION_SENTINEL}},
    )

    assert resp.status_code == 400
    assert "placeholder" in resp.json()["detail"]
    assert decrypt_credentials(_row(test_session, target_id).credentials) == REAL_CREDS


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", [
    {"error": "Could not decrypt"},
    {**REAL_CREDS, "error": "Could not decrypt"},
    {**REAL_CREDS, "secret_access_key": "***y-01"},
    {**REAL_CREDS, "secret_access_key": REDACTION_SENTINEL},
], ids=["unreadable", "unreadable-with-keys", "masked", "placeholder"])
async def test_create_refuses_a_read_shape(async_client, test_session, credentials):
    resp = await async_client.post(
        "/api/cloud-targets",
        json={"name": "echo", "provider_type": "s3", "credentials": credentials},
    )

    assert resp.status_code == 400
    assert test_session.query(CloudStorageTarget).filter_by(name="echo").first() is None


@pytest.mark.asyncio
async def test_a_real_update_replaces_the_credentials(async_client, test_session):
    target_id = await _create(async_client)
    new_creds = {**REAL_CREDS, "secret_access_key": "secret-2vnvb-synthetic-key-02"}

    resp = await async_client.patch(f"/api/cloud-targets/{target_id}", json={"credentials": new_creds})

    assert resp.status_code == 200, resp.text
    assert decrypt_credentials(_row(test_session, target_id).credentials) == new_creds
    assert resp.json()["credentials"]["secret_access_key"] == "***y-02"


@pytest.mark.asyncio
async def test_real_credentials_replace_unreadable_ones(async_client, test_session):
    target_id = await _create(async_client)
    row = _row(test_session, target_id)
    row.credentials = UNREADABLE
    test_session.commit()

    resp = await async_client.patch(f"/api/cloud-targets/{target_id}", json={"credentials": REAL_CREDS})

    assert resp.status_code == 200, resp.text
    assert decrypt_credentials(_row(test_session, target_id).credentials) == REAL_CREDS


@pytest.mark.asyncio
async def test_an_update_without_credentials_keeps_the_stored_set(async_client, test_session):
    target_id = await _create(async_client)

    resp = await async_client.patch(f"/api/cloud-targets/{target_id}", json={"name": "renamed"})

    assert resp.status_code == 200, resp.text
    row = _row(test_session, target_id)
    assert row.name == "renamed"
    assert decrypt_credentials(row.credentials) == REAL_CREDS
