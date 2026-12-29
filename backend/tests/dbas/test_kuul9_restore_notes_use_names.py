"""Restore notes name the account, never its id (bead kuul9).

The restore-complete summary used to render ``report.notes`` only when the
rollback left residue, so most notes never reached the operator. It now shows
them on every restore, which makes them operator-facing text, and three of them
named the entity by its destination id (``M3U account id=901``,
``EPG source id=702``), a number the operator has no screen to look up. They
name it the way every other restore note does (``operator_names.name_phrase``).
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from dbas.importers.m3u_accounts import apply_group_selection, import_m3u_accounts
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger


class _GroupSettingsClient:
    def __init__(self, *, raises: Exception | None = None):
        self._raises = raises

    async def update_m3u_group_settings(self, account_id: int, data: dict) -> dict:
        if self._raises is not None:
            raise self._raises
        return {"message": "ok"}


def _deferred(*, label: str | None = "Provider A") -> list[dict]:
    entry = {
        "m3u_account_id": 901,
        "settings": {"channel_groups": [{"channel_group": 110, "enabled": True}]},
    }
    if label is not None:
        entry["label"] = label
    return [entry]


@pytest.mark.asyncio
async def test_an_unresolved_group_selection_note_names_the_account():
    report = RestoreReport(is_dry_run=False)

    await apply_group_selection(
        deferred=_deferred(), client=_GroupSettingsClient(), remap=IdRemapTable(), report=report,
    )

    note, = report.notes
    assert note.startswith("M3U account 'Provider A': 1 archived group selection(s)")
    assert "901" not in note
    assert "id=" not in note


@pytest.mark.asyncio
async def test_a_rejected_group_selection_note_names_the_account():
    remap = IdRemapTable()
    remap.add(EntityType.CHANNEL_GROUP, 110, 210)
    report = RestoreReport(is_dry_run=False)

    await apply_group_selection(
        deferred=_deferred(),
        client=_GroupSettingsClient(raises=RuntimeError("400 Bad Request")),
        remap=remap,
        report=report,
    )

    note, = report.notes
    assert note.startswith("M3U account 'Provider A': the archived enabled-group selection")
    assert "901" not in note


@pytest.mark.asyncio
async def test_a_note_for_an_entry_without_a_name_still_shows_no_id():
    report = RestoreReport(is_dry_run=False)

    await apply_group_selection(
        deferred=_deferred(label=None), client=_GroupSettingsClient(), remap=IdRemapTable(), report=report,
    )

    note, = report.notes
    assert note.startswith("M3U account whose name ECM could not read:")
    assert "901" not in note


@pytest.mark.asyncio
async def test_the_importer_carries_the_account_name_to_the_group_selection():
    client = AsyncMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.create_m3u_account = AsyncMock(side_effect=lambda payload: {"id": 901, **payload})

    result = await import_m3u_accounts(
        archive_accounts=[{
            "id": 5,
            "name": "Provider A",
            "server_url": "http://p/a",
            "channel_groups": [{"channel_group": 10, "auto_channel_sync": True, "enabled": True}],
        }],
        client=client,
        selected=True,
        report=RestoreReport(is_dry_run=False),
        ledger=RollbackLedger(restore_id="test-restore"),
        remap=IdRemapTable(),
    )

    entry, = result.deferred_auto_sync_settings
    assert entry["m3u_account_id"] == 901
    assert entry["label"] == "Provider A"
