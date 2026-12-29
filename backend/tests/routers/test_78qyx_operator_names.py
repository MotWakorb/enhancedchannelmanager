"""Operator-facing text names things, not ID numbers (enhancedchannelmanager-78qyx).

The same rule as the M3U refresh-failure alert (enhancedchannelmanager-r8noe):
alerts, task results, Journal rows and error details an operator reads name
the account or source; the ID stays in the machine fields (metadata,
entity_id, the Journal row's after_value). When no name can be read, the text
says so in words, with no number.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.routers.test_profile_reconcile_hooks import _account, _mock_client, _no_live_rules


def _named(aid, name, selection):
    account = _account(aid, 1304, selection)
    account["name"] = name
    return account


# ---------------------------------------------------------------------------
# EPG refresh trigger alert (routers/epg.py)
# ---------------------------------------------------------------------------


async def _epg_refresh_alert(async_client, client):
    alert = AsyncMock()
    with patch("routers.epg.get_client", return_value=client), \
         patch("routers.epg.send_alert", alert):
        await async_client.post("/api/epg/sources/41/refresh")
    alert.assert_awaited_once()
    return alert.await_args.kwargs


@pytest.mark.asyncio
async def test_epg_refresh_alert_names_the_source(async_client):
    client = AsyncMock()
    client.get_epg_source.return_value = {"id": 41, "name": "Schedules Direct"}
    client.refresh_epg_source.side_effect = RuntimeError("boom")

    kwargs = await _epg_refresh_alert(async_client, client)

    assert kwargs["message"].startswith("Failed to trigger EPG refresh for 'Schedules Direct': ")
    assert "41" not in kwargs["message"] and "ID" not in kwargs["message"]
    # Machine fields keep the id.
    assert kwargs["metadata"]["source_id"] == 41
    assert kwargs["entity_id"] == 41


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", "  ", "missing"])
async def test_epg_refresh_alert_without_a_name_says_so_in_words(async_client, name):
    client = AsyncMock()
    source = {"id": 41}
    if name != "missing":
        source["name"] = name
    client.get_epg_source.return_value = source
    client.refresh_epg_source.side_effect = RuntimeError("boom")

    kwargs = await _epg_refresh_alert(async_client, client)

    assert kwargs["message"].startswith(
        "Failed to trigger an EPG refresh; ECM could not read the source's name "
        "from Dispatcharr: "
    )
    assert "41" not in kwargs["message"]


@pytest.mark.asyncio
async def test_epg_refresh_alert_when_the_lookup_fails(async_client):
    client = AsyncMock()
    client.get_epg_source.side_effect = RuntimeError("boom")

    kwargs = await _epg_refresh_alert(async_client, client)

    assert kwargs["message"].startswith("Failed to trigger an EPG refresh; ECM could not read")
    assert "41" not in kwargs["message"]
    assert kwargs["entity_id"] == 41


# ---------------------------------------------------------------------------
# Immediate digest skip result (tasks/m3u_digest.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_immediate_digest_skip_result_has_no_account_number():
    from tasks import m3u_digest

    settings = MagicMock(enabled=True, frequency="immediate")
    settings.get_account_ids.return_value = [7, 8]
    with patch.object(m3u_digest, "get_session", return_value=MagicMock()), \
         patch.object(m3u_digest, "get_or_create_digest_settings", return_value=settings):
        result = await m3u_digest.send_immediate_digest(4321)

    assert result.success is True
    assert result.message == (
        "Immediate digest skipped: this M3U account is not one of the accounts "
        "selected for digest notifications"
    )
    assert "4321" not in result.message


# ---------------------------------------------------------------------------
# Scheduled M3U refresh and the change monitor: an account with no name
# ---------------------------------------------------------------------------


async def _refresh_unnamed(account):
    from tasks.m3u_refresh import M3URefreshTask
    import tasks.m3u_refresh as task_module

    finished = {**account, "updated_at": "T2", "status": "success", "channel_groups": []}
    reads = iter([{**account, "updated_at": "T1", "status": "success"}, finished])
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[account])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.refresh_m3u_account = AsyncMock(return_value=None)
    client.get_m3u_account = AsyncMock(side_effect=lambda _id: next(reads))
    task = M3URefreshTask()
    progress_items = []
    real_set_progress = task._set_progress

    def _spy(**kwargs):
        if "current_item" in kwargs:
            progress_items.append(kwargs["current_item"])
        return real_set_progress(**kwargs)

    task._set_progress = _spy
    with patch.object(task_module, "get_client", return_value=client), \
         patch.object(task_module, "capture_m3u_changes", AsyncMock(return_value=None)), \
         patch.object(task_module, "_advance_refresh_watermark", MagicMock()), \
         patch.object(task_module, "send_immediate_digest", AsyncMock()), \
         patch.object(task_module, "POLL_INTERVAL_SECONDS", 0), \
         patch.object(task_module.asyncio, "sleep", new=AsyncMock()):
        result = await task.execute()
    return result, progress_items


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["missing", None, "", "  "])
async def test_scheduled_refresh_of_an_unnamed_account_has_no_number(name):
    account = {"id": 5309, "is_active": True}
    if name != "missing":
        account["name"] = name

    result, progress_items = await _refresh_unnamed(account)

    assert result.details["refreshed"] == ["an M3U account with no name"]
    assert progress_items, "the task reported no progress items"
    assert all("5309" not in item for item in progress_items), progress_items
    assert "5309" not in str(result.details)


@pytest.mark.asyncio
async def test_scheduled_refresh_keeps_a_real_name():
    result, _ = await _refresh_unnamed({"id": 5309, "name": " Sling TV ", "is_active": True})

    assert result.details["refreshed"] == [" Sling TV "]


@pytest.mark.asyncio
async def test_change_monitor_names_an_unnamed_account_in_words(test_session):
    from models import M3USnapshot
    from tasks.m3u_change_monitor import M3UChangeMonitorTask

    test_session.add(M3USnapshot(m3u_account_id=5309, dispatcharr_updated_at="T0", total_streams=0))
    test_session.commit()
    client = AsyncMock()
    client.get_m3u_accounts.return_value = [{"id": 5309, "is_active": True, "updated_at": "T1"}]
    task = M3UChangeMonitorTask()
    with patch("tasks.m3u_change_monitor.get_client", return_value=client), \
         patch("tasks.m3u_change_monitor.get_session", return_value=test_session), \
         patch("tasks.m3u_refresh.capture_m3u_changes", AsyncMock(return_value={"changed": True})), \
         patch("tasks.m3u_digest.send_immediate_digest", AsyncMock()), \
         patch("services.profile_reconcile.reconcile_all_selected_groups", AsyncMock(return_value={})):
        result = await task.execute()

    assert result.details["changed_accounts"] == ["an M3U account with no name"]
    assert "5309" not in str(result.details["changed_accounts"])


# ---------------------------------------------------------------------------
# Group-settings CLEAR that stops part-way (routers/m3u.py)
# ---------------------------------------------------------------------------


async def _clear(async_client, accounts, failing):
    client = _mock_client()
    client.get_m3u_account.return_value = _named(11, "Primary IPTV", [12])
    client.get_all_m3u_group_settings.return_value = {1304: {"custom_properties": {}}}
    client.get_m3u_accounts.return_value = accounts
    calls = []

    async def _update(aid, data):
        calls.append(aid)
        if aid in failing:
            raise RuntimeError(f"sibling {aid} PATCH failed")
        return {"message": "ok"}

    client.update_m3u_group_settings.side_effect = _update
    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal") as mock_journal, \
         patch("services.profile_reconcile._resolve_live_rule_ids", _no_live_rules):
        response = await async_client.patch(
            "/api/m3u/accounts/11/group-settings",
            json={"group_settings": [{"channel_group": 1304, "custom_properties": {}}]},
        )
    return response, mock_journal, calls


@pytest.mark.asyncio
async def test_partial_clear_names_cleared_and_failed_accounts(async_client):
    accounts = [
        _named(11, "Primary IPTV", [12]),
        _named(22, "Sling TV", [12]),
        _named(33, "Pluto Backup", [12]),
    ]

    response, mock_journal, calls = await _clear(async_client, accounts, failing={33})

    assert response.status_code == 503
    assert 11 not in calls
    detail = response.json()["detail"]
    assert "'Sling TV'" in detail and "'Pluto Backup'" in detail
    assert "'Primary IPTV'" in detail
    for number in ("11", "22", "33"):
        assert number not in detail, detail
    mock_journal.log_entry.assert_called_once()
    kwargs = mock_journal.log_entry.call_args.kwargs
    assert "'Sling TV'" in kwargs["description"]
    assert "'Primary IPTV'" in kwargs["description"]
    for number in ("11", "22", "33"):
        assert number not in kwargs["description"], kwargs["description"]
    # The machine fields keep the ids.
    assert kwargs["after_value"] == {"cleared_siblings": [22]}
    assert kwargs["entity_id"] == 11


@pytest.mark.asyncio
async def test_clear_that_changed_nothing_names_the_failed_account(async_client):
    accounts = [_named(11, "Primary IPTV", [12]), _named(22, "Sling TV", [12])]

    response, mock_journal, _calls = await _clear(async_client, accounts, failing={22})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "'Sling TV'" in detail
    assert "22" not in detail and "11" not in detail
    mock_journal.log_entry.assert_not_called()


@pytest.mark.asyncio
async def test_clear_with_an_unnamed_sibling_says_so_in_words(async_client):
    unnamed = _account(22, 1304, [12])
    unnamed["name"] = None
    accounts = [_named(11, "Primary IPTV", [12]), unnamed, _named(33, "Pluto Backup", [12])]

    response, _journal, _calls = await _clear(async_client, accounts, failing={33})

    detail = response.json()["detail"]
    assert "1 account whose name could not be read" in detail
    assert "22" not in detail and "33" not in detail


@pytest.mark.asyncio
async def test_set_propagation_failure_names_the_account(async_client):
    """A selection SET whose cascade misses a sibling: the warning names it."""
    client = _mock_client()
    client.get_m3u_account.return_value = _named(11, "Primary IPTV", None)
    client.get_all_m3u_group_settings.return_value = {1304: {"custom_properties": {}}}
    client.get_m3u_accounts.return_value = [
        _named(11, "Primary IPTV", None), _named(22, "Sling TV", None),
    ]

    async def _update(aid, data):
        if aid == 22:
            raise RuntimeError("sibling 22 PATCH failed")
        return {"message": "ok"}

    client.update_m3u_group_settings.side_effect = _update
    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal"), \
         patch("services.profile_reconcile._resolve_live_rule_ids", _no_live_rules), \
         patch("services.profile_reconcile.reconcile_group_profiles",
               AsyncMock(return_value={"status": "reconciled", "group_id": 1304})):
        response = await async_client.patch(
            "/api/m3u/accounts/11/group-settings",
            json={"group_settings": [
                {"channel_group": 1304, "custom_properties": {"channel_profile_ids": [12]}},
            ]},
        )

    assert response.status_code == 200
    errors = [o["error"] for o in response.json()["ecm_profile_apply"] if o["status"] == "error"]
    assert len(errors) == 1
    assert "'Sling TV'" in errors[0]
    assert "22" not in errors[0]


# ---------------------------------------------------------------------------
# Guided-setup auto-sync toggle, unknown group (routers/m3u.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_unknown_group_names_the_account_not_its_id(async_client):
    client = AsyncMock()
    client.get_m3u_account.return_value = {"id": 4242, "name": "FuboProvider", "channel_groups": []}
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.post(
            "/api/m3u/accounts/4242/group-auto-sync-toggle",
            json={"channel_group_id": 999, "auto_channel_sync": False, "confirm": True},
        )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "'FuboProvider'" in detail
    assert "4242" not in detail
    assert "999" in detail  # the caller's own request field, echoed back
