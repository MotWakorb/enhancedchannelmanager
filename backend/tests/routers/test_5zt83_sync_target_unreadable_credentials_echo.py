"""The unreadable-credentials read shape is never stored as credentials (bead 5zt83).

When a sync target's stored credentials cannot be decrypted (the key changed),
every read returns ``credentials: {"error": "Could not decrypt"}``. A client
that reads the target, edits it and writes the whole object back used to have
that dict stored as the target's credentials, which leaks nothing but leaves
the target unable to sign in, with the original ciphertext gone. The same
check that refuses the read side's masked values (bead ev1y8,
``routers.sync_targets._refuse_masked_credentials``) now refuses that shape,
and ECM's redaction placeholder ``***REDACTED***``, on create and update.
"""
from __future__ import annotations

import pytest

from cloud_storage.crypto import decrypt_credentials
from credential_sentinel import REDACTION_SENTINEL
from export_models import SyncTarget

STORED_URL = "https://b.example.com"
REAL_CREDS = {"username": "admin", "password": "stored-password-1"}
UNREADABLE = "not-a-fernet-token"


async def _create(async_client, credentials=REAL_CREDS, name="replica"):
    resp = await async_client.post(
        "/api/sync-targets", json={"name": name, "base_url": STORED_URL, "credentials": credentials},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _row(test_session, target_id) -> SyncTarget:
    test_session.expire_all()
    return test_session.query(SyncTarget).filter_by(id=target_id).first()


async def _unreadable_target(async_client, test_session):
    target_id = await _create(async_client)
    row = _row(test_session, target_id)
    row.credentials = UNREADABLE
    test_session.commit()
    return target_id


@pytest.mark.asyncio
async def test_the_read_shape_echoed_back_is_a_400_and_the_stored_credentials_are_unchanged(
    async_client, test_session,
):
    target_id = await _unreadable_target(async_client, test_session)
    read = (await async_client.get(f"/api/sync-targets/{target_id}")).json()
    assert read["credentials"] == {"error": "Could not decrypt"}

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}",
        json={"name": "renamed", "credentials": read["credentials"]},
    )

    assert resp.status_code == 400
    assert "could not be decrypted" in resp.json()["detail"]
    row = _row(test_session, target_id)
    assert row.credentials == UNREADABLE
    assert row.name == "replica"


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", [
    {"error": "Could not decrypt"},
    {"error": "Could not decrypt", "username": "admin"},
])
async def test_create_refuses_the_read_shape(async_client, test_session, credentials):
    resp = await async_client.post(
        "/api/sync-targets", json={"name": "echo", "base_url": STORED_URL, "credentials": credentials},
    )

    assert resp.status_code == 400
    assert test_session.query(SyncTarget).filter_by(name="echo").first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials", [
    {"username": "admin", "password": REDACTION_SENTINEL},
    {"api_key": REDACTION_SENTINEL},
    {"username": "admin", "extra": {"token": REDACTION_SENTINEL}},
])
async def test_the_redaction_placeholder_is_refused(async_client, test_session, credentials):
    target_id = await _create(async_client)

    resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"credentials": credentials})

    assert resp.status_code == 400
    assert "placeholder" in resp.json()["detail"]
    assert decrypt_credentials(_row(test_session, target_id).credentials) == REAL_CREDS


@pytest.mark.asyncio
async def test_a_masked_value_is_still_refused(async_client, test_session):
    target_id = await _create(async_client)

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"credentials": {"username": "admin", "password": "***rd-1"}},
    )

    assert resp.status_code == 400
    assert "masked value" in resp.json()["detail"]
    assert decrypt_credentials(_row(test_session, target_id).credentials) == REAL_CREDS


@pytest.mark.asyncio
async def test_real_credentials_replace_unreadable_ones(async_client, test_session):
    target_id = await _unreadable_target(async_client, test_session)
    new_creds = {"username": "admin", "password": "a-new-password-2"}

    resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"credentials": new_creds})

    assert resp.status_code == 200, resp.text
    assert decrypt_credentials(_row(test_session, target_id).credentials) == new_creds
    read = (await async_client.get(f"/api/sync-targets/{target_id}")).json()
    assert read["credentials"] == {"username": "***", "password": "***rd-2"}


@pytest.mark.asyncio
async def test_an_error_key_with_another_value_is_a_real_credential(async_client, test_session):
    """Only ECM's own read shape is refused, not every key named error."""
    target_id = await _create(async_client)

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"credentials": {"error": "a-real-value-123"}},
    )

    assert resp.status_code == 200, resp.text
