"""Dispatcharr's locked 'custom' M3U account stays out of ECM's group logic (bead dfg1k).

From Dispatcharr 0.33, a group created through the API, or given a channel
that is not auto_created, gains a channel_groups row on the locked 'custom'
account, which /api/m3u/accounts/ returns with ``locked: true`` and (from
first boot) the lowest id. The recorded fixture is a live 0.35.1 capture:
groups 2 and 3 hold rows on both the locked account (id 1) and a provider
(id 3), all with auto_channel_sync off.

Without the filter, the "lowest m3u_account_id wins" collapse picks the locked
row, orphan detection treats every group the locked account touches as
provider-associated, and convergence writes reach the locked account, whose
group-settings PATCH Dispatcharr accepts.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from m3u_locked_account import is_locked_m3u_account, provider_m3u_accounts

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures" / "dispatcharr_locked_custom_account_recorded.json"
)
RECORDED = json.loads(FIXTURE.read_text())
LOCKED_ID = 1
PROVIDER_ID = 3


def _accounts() -> list[dict]:
    return copy.deepcopy(RECORDED["accounts_response"]["body"])


def _locked_account() -> dict:
    return next(a for a in _accounts() if a["id"] == LOCKED_ID)


def _with_selection(accounts: list[dict], account_id: int, group_id: int, ids: list[int]):
    for account in accounts:
        if account["id"] != account_id:
            continue
        for row in account["channel_groups"]:
            if row["channel_group"] == group_id:
                row["custom_properties"] = {"channel_profile_ids": ids}
    return accounts


@pytest.fixture
async def client():
    instance = DispatcharrClient(DispatcharrSettings(url="http://dispatcharr.test"))
    try:
        yield instance
    finally:
        await instance.close()


# ---------------------------------------------------------------------------
# The predicate
# ---------------------------------------------------------------------------


def test_the_recorded_locked_account_is_recognised():
    accounts = _accounts()
    assert [a["id"] for a in accounts if is_locked_m3u_account(a)] == [LOCKED_ID]
    assert [a["id"] for a in provider_m3u_accounts(accounts)] == [PROVIDER_ID]


@pytest.mark.parametrize(
    "account",
    [
        {"id": 4, "name": "custom"},
        {"id": 4, "name": "custom", "locked": False},
        {"id": 4, "name": "x", "locked": "true"},
        None,
        "custom",
    ],
)
def test_only_an_explicit_locked_true_counts(account):
    assert is_locked_m3u_account(account) is False


def test_provider_accounts_tolerates_a_missing_list():
    assert provider_m3u_accounts(None) == []


# ---------------------------------------------------------------------------
# Derived group settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_settings_collapse_never_picks_the_locked_row(client):
    client.get_m3u_accounts = AsyncMock(return_value=_accounts())

    settings = await client.get_all_m3u_group_settings()

    assert settings[2]["m3u_account_id"] == PROVIDER_ID
    assert settings[3]["m3u_account_id"] == PROVIDER_ID
    assert 5 not in settings and 6 not in settings
    for setting in settings.values():
        sources = {row["m3u_account_id"] for row in setting["_ecm_profile_source_rows"]}
        assert LOCKED_ID not in sources


@pytest.mark.asyncio
async def test_a_locked_row_selection_raises_no_profile_conflict(client):
    accounts = _with_selection(_accounts(), LOCKED_ID, 3, [9])
    accounts = _with_selection(accounts, PROVIDER_ID, 3, [7])
    client.get_m3u_accounts = AsyncMock(return_value=accounts)

    settings = await client.get_all_m3u_group_settings()

    assert settings[3]["custom_properties"]["channel_profile_ids"] == [7]
    assert settings[3]["_ecm_channel_profile_conflict"] is False


@pytest.mark.asyncio
async def test_per_provider_group_settings_skip_the_locked_account(client):
    client.get_m3u_accounts = AsyncMock(return_value=_accounts())

    by_pair = await client.get_m3u_group_settings_by_provider()

    assert {account_id for account_id, _ in by_pair} == {PROVIDER_ID}


# ---------------------------------------------------------------------------
# Orphan detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orphan_detection_ignores_locked_account_rows(async_client, client):
    """After the provider is deleted only the locked account remains.

    Every recorded group is then empty and provider-less; groups 2, 3, 5 and 6
    hold locked-account rows, which must not count as an M3U association.
    """
    groups = [{"id": g["id"], "name": g["name"]} for g in RECORDED["groups_response"]["body"]]
    client.get_m3u_accounts = AsyncMock(return_value=[_locked_account()])
    client.get_channel_groups = AsyncMock(return_value=groups)
    client.get_streams = AsyncMock(return_value={"results": [], "count": 0})
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})

    with patch("routers.channel_groups.get_client", return_value=client):
        response = await async_client.get("/api/channel-groups/orphaned")

    assert response.status_code == 200
    orphaned = {g["id"] for g in response.json()["orphaned_groups"]}
    assert orphaned == {1, 2, 3, 4, 5, 6}


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_selection_convergence_never_writes_the_locked_account():
    from services.profile_reconcile import normalize_group_selections

    accounts = _with_selection(_accounts(), LOCKED_ID, 3, [9])
    fake = AsyncMock()
    fake.get_m3u_accounts = AsyncMock(return_value=accounts)
    fake.update_m3u_group_settings = AsyncMock(return_value={})
    settings = {3: {"channel_group": 3, "custom_properties": {"channel_profile_ids": [7]}}}

    result = await normalize_group_selections(fake, settings)

    written = [call.args[0] for call in fake.update_m3u_group_settings.await_args_list]
    assert written == [PROVIDER_ID]
    assert result["normalized_accounts"] == 1


@pytest.mark.asyncio
async def test_sibling_cascade_never_writes_the_locked_account():
    from routers.m3u import _cascade_to_siblings

    fake = AsyncMock()
    fake.update_m3u_group_settings = AsyncMock(return_value={})
    accounts = _accounts()
    accounts.append({
        "id": 7,
        "name": "zz-other-provider",
        "locked": False,
        "channel_groups": [{"channel_group": 3, "custom_properties": {}}],
    })

    error, changed, failed = await _cascade_to_siblings(fake, PROVIDER_ID, {3: {7}}, accounts)

    assert (error, changed, failed) == (None, [7], [])
    written = [call.args[0] for call in fake.update_m3u_group_settings.await_args_list]
    assert written == [7]


@pytest.mark.asyncio
async def test_group_settings_save_on_the_locked_account_is_refused(async_client):
    fake = AsyncMock()
    fake.get_m3u_account = AsyncMock(return_value=_locked_account())
    fake.get_channel_groups = AsyncMock(return_value=[])
    fake.update_m3u_group_settings = AsyncMock(return_value={})

    with patch("routers.m3u.get_client", return_value=fake):
        response = await async_client.patch(
            f"/api/m3u/accounts/{LOCKED_ID}/group-settings",
            json={"group_settings": [{"channel_group": 3, "enabled": False}]},
        )

    assert response.status_code == 400
    assert "locked" in response.json()["detail"]
    fake.update_m3u_group_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_sync_toggle_on_the_locked_account_is_refused(async_client):
    fake = AsyncMock()
    fake.get_m3u_account = AsyncMock(return_value=_locked_account())
    fake.get_channel_groups = AsyncMock(return_value=[])
    fake.update_m3u_group_settings = AsyncMock(return_value={})

    with patch("routers.m3u.get_client", return_value=fake):
        response = await async_client.post(
            f"/api/m3u/accounts/{LOCKED_ID}/group-auto-sync-toggle",
            json={"channel_group_id": 3, "auto_channel_sync": True, "confirm": True},
        )

    assert response.status_code == 400
    assert "locked" in response.json()["detail"]
    fake.update_m3u_group_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_restore_leaves_the_locked_account_alone():
    """Delete-all-and-recreate must neither delete nor recreate the locked account.

    Deleting it earns a 400 per run; recreating it from the archive would add a
    second, unlocked account named 'custom' next to Dispatcharr's own.
    """
    import routers.backup as backup_mod

    fake = AsyncMock()
    fake.get_m3u_accounts = AsyncMock(return_value=_accounts())
    fake.delete_m3u_account = AsyncMock(return_value=None)
    fake.create_m3u_account = AsyncMock(side_effect=lambda payload: {"id": 50, **payload})
    archived = [
        {"id": LOCKED_ID, "name": "custom", "locked": True},
        {"id": PROVIDER_ID, "name": "zz-synth-b", "locked": False},
    ]

    with patch.object(backup_mod, "get_client", return_value=fake):
        result = await backup_mod._restore_m3u_accounts(archived)

    assert [c.args[0] for c in fake.delete_m3u_account.await_args_list] == [PROVIDER_ID]
    created = [c.args[0]["name"] for c in fake.create_m3u_account.await_args_list]
    assert created == ["zz-synth-b"]
    assert result["warnings"] == []
