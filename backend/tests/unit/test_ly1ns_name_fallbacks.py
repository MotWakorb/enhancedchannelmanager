"""Name fallbacks say so in words, never "Noun {id}" (enhancedchannelmanager-ly1ns).

When Dispatcharr returns an entity with a missing, null or blank name,
operator-facing text (task progress and results, error details, review
evidence, pre-flight messages, probe results) used to fall back to
"Source 4471", "Group 5519", "M3U account 7351" and the like. It now
describes the entity in words; the ID stays in the structured fields.

Every ID below is distinctive so "the ID is absent" is a real check.
"""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

SOURCE_ID = 4471
GROUP_ID = 5519
ACCOUNT_ID = 7351
PROFILE_ID = 6421
STREAM_ID = 8243
CHANNEL_ID = 9137
IDS = [str(i) for i in (SOURCE_ID, GROUP_ID, ACCOUNT_ID, PROFILE_ID, STREAM_ID, CHANNEL_ID)]


def _no_ids(*texts):
    for text in texts:
        for i in IDS:
            assert i not in str(text), f"ID {i} in operator text: {text!r}"


# ---------------------------------------------------------------------------
# EPG refresh tasks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    {"id": SOURCE_ID, "is_active": True},
    {"id": SOURCE_ID, "is_active": True, "name": None},
    {"id": SOURCE_ID, "is_active": True, "name": "  "},
])
async def test_epg_refresh_unnamed_source_has_no_number(source):
    from tasks.epg_refresh import EPGRefreshTask

    client = MagicMock()
    client.get_epg_sources = AsyncMock(return_value=[source])
    client.get_epg_source = AsyncMock(side_effect=RuntimeError("boom"))
    task = EPGRefreshTask()
    progress = []
    real_set = task._set_progress
    task._set_progress = lambda **kw: (progress.append(kw.get("current_item")), real_set(**kw))[1]
    with patch("tasks.epg_refresh.get_client", return_value=client):
        result = await task.execute()

    errors = result.details["errors"]
    assert errors and errors[0].startswith("an EPG source with no name: ")
    _no_ids(result.message, *errors, *[p for p in progress if p])
    assert "Refreshing an EPG source with no name..." in progress


@pytest.mark.asyncio
async def test_dummy_epg_refresh_unnamed_source_has_no_number():
    from tasks.dummy_epg_refresh import DummyEPGRefreshTask

    source = {"id": SOURCE_ID, "is_active": True, "name": None,
              "url": "http://ecm/api/dummy-epg/xmltv/1"}
    client = MagicMock()
    client.get_epg_sources = AsyncMock(return_value=[source])
    client.get_epg_source = AsyncMock(side_effect=RuntimeError("boom"))
    task = DummyEPGRefreshTask()
    task._regenerate_xmltv = AsyncMock(return_value=1)
    with patch("tasks.dummy_epg_refresh.get_client", return_value=client):
        result = await task.execute()

    errors = result.details["errors"]
    assert errors and errors[0].startswith("an EPG source with no name: ")
    _no_ids(result.message, *errors)


# ---------------------------------------------------------------------------
# Channel group delete
# ---------------------------------------------------------------------------


def test_group_association_unnamed_account_has_no_number():
    from channel_group_delete import GroupAssociation, HiddenGroupResult

    association = GroupAssociation(name="Sports", m3u_account_id=ACCOUNT_ID)
    assert association.account_label == "an M3U account with no name"
    hidden = HiddenGroupResult(name="Sports", created=True, m3u_account_id=ACCOUNT_ID)
    assert "an M3U account with no name" in hidden.reason
    _no_ids(association.account_label, hidden.reason)


@pytest.mark.asyncio
async def test_find_group_association_unnamed_group_has_no_number():
    from channel_group_delete import find_group_association

    client = MagicMock()
    client.get_all_m3u_group_settings = AsyncMock(return_value={
        GROUP_ID: {"m3u_account_id": ACCOUNT_ID, "m3u_account_name": "Acme"},
    })
    client.get_channel_groups = AsyncMock(return_value=[{"id": GROUP_ID, "name": None}])
    association = await find_group_association(client, GROUP_ID)
    assert association.name == "a group with no name"
    assert association.account_label == "M3U account 'Acme'"


def test_group_delete_failure_detail_names_the_group():
    from channel_group_delete import group_delete_failure_detail

    detail = group_delete_failure_detail(RuntimeError("x"), GROUP_ID, group_name="Sports")
    assert detail.startswith("Group 'Sports': ")
    unnamed = group_delete_failure_detail(RuntimeError("x"), GROUP_ID)
    assert unnamed.startswith("Group whose name ECM could not read: ")
    _no_ids(detail, unnamed)


# ---------------------------------------------------------------------------
# Profile conflict review
# ---------------------------------------------------------------------------


def test_conflict_evidence_fallbacks_have_no_numbers():
    from services.profile_conflict_review import canonical_conflict_evidence

    shape = {
        "effective_group_id": GROUP_ID,
        "choices": [{
            "profile_ids": [PROFILE_ID],
            "sources": [{"source_group_id": GROUP_ID, "m3u_account_id": ACCOUNT_ID}],
        }],
    }
    evidence = canonical_conflict_evidence(shape, {}, {})
    source = evidence["choices"][0]["sources"][0]
    assert source["source_group_name"] == "a group whose name ECM could not read"
    assert source["m3u_account_name"] == "an M3U account with no name"
    assert evidence["choices"][0]["profile_names"] == ["a channel profile whose name ECM could not read"]
    assert evidence["target"]["name"] == "a group whose name ECM could not read"
    # The IDs stay in the structured fields.
    assert source["source_group_id"] == GROUP_ID and source["m3u_account_id"] == ACCOUNT_ID


@pytest.mark.asyncio
async def test_harmonize_errors_name_the_account():
    from services.profile_conflict_review import harmonize_review_sources

    evidence = {"choices": [{"sources": [
        {"source_group_id": GROUP_ID, "m3u_account_id": ACCOUNT_ID, "m3u_account_name": "Acme"},
        {"source_group_id": GROUP_ID, "m3u_account_id": ACCOUNT_ID + 1, "m3u_account_name": "Beta"},
    ]}]}
    current = {(ACCOUNT_ID, GROUP_ID): {"channel_group": GROUP_ID, "custom_properties": {}}}
    client = MagicMock()
    client.update_m3u_group_settings = AsyncMock(side_effect=RuntimeError("boom"))
    result = await harmonize_review_sources(client, evidence, [PROFILE_ID], current)
    joined = result["retry_error"]
    assert "M3U account 'Acme'" in joined and "M3U account 'Beta'" in joined
    _no_ids(joined)
    assert str(ACCOUNT_ID + 1) not in joined


# ---------------------------------------------------------------------------
# Event Sync pre-flight
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preflight_messages_name_groups_and_accounts():
    from services.event_sync_preflight import check_event_sync_group_settings

    client = MagicMock()
    client.get_all_m3u_group_settings = AsyncMock(return_value={
        GROUP_ID: {"enabled": True, "auto_channel_sync": False},
    })
    config = {"master_group_id": GROUP_ID, "secondary_group_ids": []}
    result = await check_event_sync_group_settings(
        client, config, group_names={GROUP_ID: "Sports"})
    message = result["failures"][0]["message"]
    assert "group 'Sports'" in message
    _no_ids(message)
    assert result["failures"][0]["group_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_preflight_provider_scope_names_the_account():
    from services.event_sync_preflight import check_event_sync_group_settings

    client = MagicMock()
    client.get_all_m3u_group_settings = AsyncMock(return_value={
        GROUP_ID: {"enabled": True, "auto_channel_sync": True,
                   "m3u_account_id": ACCOUNT_ID + 1, "m3u_account_name": "Beta"},
    })
    client.get_m3u_group_settings_by_provider = AsyncMock(return_value={})
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": ACCOUNT_ID, "name": "Acme"}])
    config = {
        "master_group_id": GROUP_ID, "secondary_group_ids": [],
        "master": {"group_id": GROUP_ID, "m3u_account_id": ACCOUNT_ID},
        "secondary": [],
    }
    result = await check_event_sync_group_settings(
        client, config, group_names={GROUP_ID: "Sports"},
        account_names={ACCOUNT_ID: "Acme"})
    message = result["failures"][0]["message"]
    assert "M3U account 'Acme'" in message and "group 'Sports'" in message
    _no_ids(message)


@pytest.mark.asyncio
async def test_preflight_without_names_has_no_numbers():
    from services.event_sync_preflight import check_event_sync_group_settings

    client = MagicMock()
    client.get_all_m3u_group_settings = AsyncMock(return_value={})
    config = {"master_group_id": GROUP_ID, "secondary_group_ids": [GROUP_ID + 1]}
    result = await check_event_sync_group_settings(client, config)
    for failure in result["failures"]:
        _no_ids(failure["message"])
        assert str(GROUP_ID + 1) not in failure["message"]


# ---------------------------------------------------------------------------
# Stream prober
# ---------------------------------------------------------------------------


def test_skipped_stream_without_a_name_has_no_number():
    from stream_prober import StreamProber

    prober = StreamProber(client=MagicMock())
    prober._probe_live_status_stop = "stopped"
    prober._skip_unstarted_streams([{"id": STREAM_ID, "url": ""}])
    assert prober._probe_skipped_streams[-1]["name"] == "a stream with no name"
    assert prober._probe_skipped_streams[-1]["id"] == STREAM_ID


@pytest.mark.asyncio
async def test_m3u_account_map_unnamed_account_has_no_number():
    from stream_prober import StreamProber

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": ACCOUNT_ID, "name": None, "profiles": []}])
    prober = StreamProber(client=client)
    names, _ = await prober._load_m3u_account_profiles()
    assert names[ACCOUNT_ID] == "an M3U account with no name"


@pytest.mark.asyncio
async def test_ramp_summary_names_the_account():
    from stream_prober import StreamProber

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": ACCOUNT_ID, "name": "Acme", "profiles": []}])
    prober = StreamProber(client=client)
    await prober._load_m3u_account_profiles()
    prober._account_ramp_state[ACCOUNT_ID] = {"hold_until": time.time() + 60, "total_failures": 2}
    prober._account_ramp_state[ACCOUNT_ID + 1] = {"hold_until": time.time() + 60, "total_failures": 1}
    hosts = [h["host"] for h in prober._get_ramp_summary()["hosts"]]
    assert "Acme" in hosts
    assert "an M3U account whose name ECM could not read" in hosts
    _no_ids(*hosts)
    assert str(ACCOUNT_ID + 1) not in " ".join(hosts)
