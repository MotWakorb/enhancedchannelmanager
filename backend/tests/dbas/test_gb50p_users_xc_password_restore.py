"""Restoring a Dispatcharr user whose XC password was redacted (bead gb50p).

A standard artifact now carries ``custom_properties.xc_password`` as the
redaction sentinel. The importer forwards ``custom_properties`` to
``create_user`` as it is, so without handling the sentinel would reach the
destination in one of two ways, both bad:

* Dispatcharr 0.35.1 validates ``xc_password`` against
  ``^[A-Za-z0-9._@-]+$`` and rejects the asterisks, so the whole user fails to
  restore.
* A release without that validator stores it, and the user's XC login becomes
  a password that is printed in ECM's source code.

So the importer drops the sentinel and records the user, by username, as
needing its XC password re-entered. An artifact written before this fix still
carries the real value, and restoring it forwards that value unchanged.
"""
from unittest.mock import AsyncMock

import pytest

from credential_sentinel import REDACTION_SENTINEL
from dbas.importers.users import import_users
from dbas.restore_contracts import (
    EntityType,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
)

_WRITE_FIELDS = {
    "username", "email", "user_level", "password", "channel_profiles",
    "custom_properties", "avatar_config", "stream_limit", "is_staff",
    "is_superuser", "first_name", "last_name",
}
PLAINTEXT_XC_PASSWORD = "zzOldBackup.xc-1234"


def _client():
    client = AsyncMock()
    client.get_current_user = AsyncMock(return_value={"id": 1, "username": "operator"})
    client.get_users = AsyncMock(return_value=[])
    client.get_user_schema_write_fields = AsyncMock(return_value=set(_WRITE_FIELDS))
    counter = {"n": 100}

    async def _create(payload, *, password=None):
        counter["n"] += 1
        return {"id": counter["n"], **payload}

    client.create_user = AsyncMock(side_effect=_create)
    return client


def _user(xc_password, *, username="zz-viewer", user_id=7):
    return {
        "id": user_id,
        "username": username,
        "api_key": REDACTION_SENTINEL,
        "user_level": 1,
        "custom_properties": {"xc_password": xc_password, "catchup_enabled": True},
    }


async def _restore(users, *, is_dry_run=False):
    client = _client()
    report = RestoreReport(is_dry_run=is_dry_run)
    await import_users(
        archive_users=users,
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="gb50p"),
        remap=IdRemapTable(),
        is_dry_run=is_dry_run,
    )
    return client, report


def _sent_payload(client) -> dict:
    (call,) = client.create_user.await_args_list
    return call.args[0]


@pytest.mark.asyncio
async def test_the_sentinel_is_never_sent_as_the_xc_password():
    client, _ = await _restore([_user(REDACTION_SENTINEL)])
    payload = _sent_payload(client)
    assert "xc_password" not in payload["custom_properties"]
    assert REDACTION_SENTINEL not in repr(payload)
    # The rest of the blob is still restored.
    assert payload["custom_properties"]["catchup_enabled"] is True


@pytest.mark.asyncio
async def test_the_user_is_named_by_username_as_needing_its_xc_password():
    _, report = await _restore([_user(REDACTION_SENTINEL)])
    assert report.credentials_needing_reentry == 1
    (detail,) = report.credential_reentry_details
    assert detail.entity_type == EntityType.USER
    assert detail.label == "zz-viewer"
    assert detail.fields == ["custom_properties.xc_password"]
    assert detail.field_labels == ["XC password"]
    assert detail.source_export_id == 7
    assert detail.destination_id == 101


@pytest.mark.asyncio
async def test_the_dry_run_reports_the_same_action_item():
    client, report = await _restore([_user(REDACTION_SENTINEL)], is_dry_run=True)
    client.create_user.assert_not_awaited()
    (detail,) = report.credential_reentry_details
    assert (detail.label, detail.fields, detail.destination_id) == (
        "zz-viewer", ["custom_properties.xc_password"], None,
    )


@pytest.mark.asyncio
async def test_a_backup_written_before_the_fix_restores_its_xc_password():
    """Restore must still accept an artifact that carries the real value."""
    client, report = await _restore([_user(PLAINTEXT_XC_PASSWORD)])
    payload = _sent_payload(client)
    assert payload["custom_properties"]["xc_password"] == PLAINTEXT_XC_PASSWORD
    assert report.credentials_needing_reentry == 0
    assert report.credential_reentry_details == []


@pytest.mark.asyncio
async def test_a_user_without_an_xc_login_is_not_an_action_item():
    _, report = await _restore([_user(""), _user(None, username="zz-b", user_id=8)])
    assert report.credential_reentry_details == []


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True])
async def test_the_placeholder_is_not_called_a_refused_xc_password_on_0_35(is_dry_run):
    """Dispatcharr 0.29+ refuses an XC password with asterisks (bead wh220).

    The placeholder has them, but it is not the user's password. The user is
    the re-entry action item, not a "characters this Dispatcharr refuses" note.
    """
    client = _client()
    client.get_version = AsyncMock(return_value={"version": "0.35.1"})
    report = RestoreReport(is_dry_run=is_dry_run)
    await import_users(
        archive_users=[_user(REDACTION_SENTINEL)],
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="gb50p-wh220"),
        remap=IdRemapTable(),
        is_dry_run=is_dry_run,
    )
    assert not any("refuses" in note for note in report.notes)
    (detail,) = report.credential_reentry_details
    assert (detail.label, detail.fields) == ("zz-viewer", ["custom_properties.xc_password"])


@pytest.mark.asyncio
async def test_the_read_only_api_key_is_not_reported():
    """``api_key`` is read-only upstream, so there is nowhere to re-enter it."""
    _, report = await _restore([_user(REDACTION_SENTINEL)])
    (detail,) = report.credential_reentry_details
    assert "api_key" not in detail.fields
