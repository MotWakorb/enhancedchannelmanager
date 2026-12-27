"""``reverse_proxy_auth`` never crosses to a replica, by name (bead ``…-saalv``).

Dispatcharr 0.35 added the core setting ``reverse_proxy_auth`` (measured on
0.35.1 under bead ``…-pge24``). It is an authentication setting, for sign-in
through an upstream reverse proxy. Copying A's value onto B could have B trust a
sign-in it should not, or lock the operator out of B, depending on what sits in
front of each. That is the ``network_access`` harm class, so it joins that blob in the never-sync set
rather than merely being absent from the sync register.

The difference matters: absence from ``SYNC_CORE_SETTINGS_BLOBS`` keeps it out
only until somebody adds it there. Membership in
``NEVER_SYNC_CORE_SETTINGS_BLOBS`` is subtracted unconditionally, so these tests
fail if it is ever added to the synced set without first being taken out of the
never-sync set, which is a deliberate, reviewable change.

The archive restore reaches the same answer by a different rule: its settings
importer is a denylist of credential and auth markers, and ``auth`` matches.
The last two tests pin that, so a narrowed denylist cannot quietly start
restoring it.

The ``value`` payloads below are synthetic. The exclusion is by key, and the
pge24 capture recorded the key only.
"""

import pytest

import tasks.dbas_sync_engine as engine
from dbas.importers.settings_agents import import_core_settings, is_safe_setting_key
from dbas.restore_contracts import EntityType, RestoreReport, RollbackLedger, SkipReason
from tasks.dbas_sync_engine import (
    NEVER_SYNC_CORE_SETTINGS_BLOBS,
    SYNC_CORE_SETTINGS_BLOBS,
    select_core_settings_blobs,
)

KEY = "reverse_proxy_auth"


def test_reverse_proxy_auth_is_a_named_never_sync_blob():
    assert KEY in NEVER_SYNC_CORE_SETTINGS_BLOBS
    assert KEY not in SYNC_CORE_SETTINGS_BLOBS


def test_adding_it_to_the_synced_set_still_does_not_sync_it(monkeypatch):
    """The guard is the never-sync set, not the register's omission."""
    monkeypatch.setattr(
        engine, "SYNC_CORE_SETTINGS_BLOBS", SYNC_CORE_SETTINGS_BLOBS | {KEY}
    )
    gathered = {KEY: {"enabled": True}, "system_settings": {"time_zone": "UTC"}}
    kept = engine.select_core_settings_blobs(gathered)
    assert KEY not in kept
    assert "system_settings" in kept


def test_a_target_cannot_opt_into_it():
    gathered = {KEY: {"enabled": True}, "system_settings": {"time_zone": "UTC"}}
    assert KEY not in select_core_settings_blobs(gathered, frozenset({KEY}))


def test_naming_it_in_a_targets_opt_out_list_is_refused():
    """Same refusal ``network_access`` gets: accepting it would tell the
    operator their choice mattered."""
    from fastapi import HTTPException

    from routers.sync_targets import _encode_excluded_core_settings

    with pytest.raises(HTTPException) as caught:
        _encode_excluded_core_settings([KEY])
    assert caught.value.status_code == 400
    assert caught.value.detail == (
        "reverse_proxy_auth is never replicated to a sync target, so it cannot "
        "be excluded per target."
    )


@pytest.mark.asyncio
async def test_the_replica_keeps_its_own_reverse_proxy_auth(tmp_path):
    """End to end through the real sync path, against B's own row."""
    from tests.fixtures.sync_harness import StatefulDispatcharrFake, SyncHarness

    source = StatefulDispatcharrFake.seeded_source()
    dest = StatefulDispatcharrFake.empty_dest()
    source.core_settings.append(
        {"id": 30, "key": KEY, "name": "Reverse Proxy Auth",
         "value": {"enabled": True, "header": "X-Remote-User"}}
    )
    dest.core_settings.append(
        {"id": 31, "key": KEY, "name": "Reverse Proxy Auth",
         "value": {"enabled": False}}
    )

    await SyncHarness(source=source, dest=dest).run(
        confirm_apply=True, ledger_dir=tmp_path
    )

    assert dest.core_setting(KEY) == {"enabled": False}
    # The run did replicate core settings, so the check above is not vacuous.
    assert dest.core_setting("system_settings") == source.core_setting("system_settings")


# ---------------------------------------------------------------------------
# Archive restore: the settings denylist refuses it.
# ---------------------------------------------------------------------------


def test_the_restore_denylist_refuses_it():
    assert is_safe_setting_key(KEY) is False


@pytest.mark.asyncio
async def test_an_archive_restore_skips_it_by_name():
    from unittest.mock import AsyncMock

    from dbas.importers.settings_agents import SETTINGS_CATEGORY_TYPE

    client = AsyncMock()
    client.get_core_setting_id_map = AsyncMock(
        return_value={KEY: 31, "system_settings": 20}
    )
    report = RestoreReport(is_dry_run=False)

    await import_core_settings(
        archive_core_settings={
            KEY: {"enabled": True},
            "system_settings": {"time_zone": "UTC"},
        },
        client=client,
        selected=True,
        report=report,
        ledger=RollbackLedger(restore_id="saalv"),
    )

    patched_ids = {call.args[0] for call in client.update_core_setting.call_args_list}
    assert patched_ids == {20}
    cat = report.category(SETTINGS_CATEGORY_TYPE)
    assert cat.updated == 1
    assert cat.skipped == 1
    assert [(d.reason, d.label) for d in cat.skip_details] == [
        (SkipReason.EXCLUDED_BY_OPERATOR, f"core_settings:{KEY}")
    ]
    assert SETTINGS_CATEGORY_TYPE == EntityType.SETTINGS
