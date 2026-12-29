"""Channel Pipeline result text names things, not ID numbers (enhancedchannelmanager-ly1ns).

Action descriptions and errors reach the operator in the execution log and
dry-run preview. They name the EPG source, EPG entry, stream profile, channel
and group; the IDs stay in the structured fields (entity_id, previous_state,
written_state). With no usable name the text says so in words.

Every ID below is a distinctive number so "the ID is absent" is a real check.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from channel_pipeline_evaluator import StreamContext
from channel_pipeline_executor import ActionExecutor, ExecutionContext

SOURCE_ID = 9137
ENTRY_ID = 8243
PROFILE_ID = 7351
OTHER_PROFILE_ID = 7352
CHANNEL_ID = 6421
GROUP_ID = 5519
OTHER_GROUP_ID = 5520
IDS = [str(i) for i in (SOURCE_ID, ENTRY_ID, PROFILE_ID, OTHER_PROFILE_ID, CHANNEL_ID, GROUP_ID, OTHER_GROUP_ID)]


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _no_ids(*texts):
    for text in texts:
        if text is None:
            continue
        for i in IDS:
            assert i not in text, f"ID {i} in operator text: {text!r}"


def _stream():
    return StreamContext(stream_id=201, stream_name="ESPN HD", m3u_account_id=1, tvg_id="ESPN.US")


def _client():
    client = MagicMock()
    client.update_channel = AsyncMock()
    client.get_stream_profiles = AsyncMock(return_value=[
        {"id": PROFILE_ID, "name": "ffmpeg 720p"},
        {"id": OTHER_PROFILE_ID, "name": "VLC"},
    ])
    return client


def _channel(**extra):
    channel = {"id": CHANNEL_ID, "name": "ESPN", "tvg_id": "ESPN.US", "channel_group_id": GROUP_ID}
    channel.update(extra)
    return channel


def _executor(client=None, epg_sources=None, epg_data=None, channels=None, groups=None):
    return ActionExecutor(
        client or _client(),
        existing_channels=channels if channels is not None else [_channel()],
        existing_groups=groups if groups is not None else [
            {"id": GROUP_ID, "name": "Sports"}, {"id": OTHER_GROUP_ID, "name": "News"},
        ],
        epg_data=epg_data or [],
        epg_sources=epg_sources if epg_sources is not None else [
            {"id": SOURCE_ID, "name": "Schedules Direct", "url": "http://example.com/epg.xml"},
        ],
    )


def _ctx(dry_run=False):
    ctx = ExecutionContext(dry_run=dry_run)
    ctx.current_channel_id = CHANNEL_ID
    return ctx


# ---------------------------------------------------------------------------
# assign_epg
# ---------------------------------------------------------------------------


def test_assign_epg_with_no_source_data_names_the_source():
    result = _run(_executor().execute({"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert result.success is False
    assert "EPG source 'Schedules Direct'" in result.description
    assert "EPG source 'Schedules Direct'" in result.error
    _no_ids(result.description, result.error)


@pytest.mark.parametrize("sources, phrase", [
    ([{"id": SOURCE_ID, "name": None, "url": "x"}], "EPG source with no name"),
    ([{"id": SOURCE_ID, "name": "  ", "url": "x"}], "EPG source with no name"),
    ([], "EPG source whose name ECM could not read"),
])
def test_assign_epg_source_without_a_name_says_so(sources, phrase):
    result = _run(_executor(epg_sources=sources).execute(
        {"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert phrase in result.description
    _no_ids(result.description, result.error)


def test_assign_epg_no_match_names_the_source():
    # Two entries: a one-entry source falls back to its only entry.
    data = [
        {"id": ENTRY_ID, "tvg_id": "Other.US", "name": "Other", "epg_source": SOURCE_ID},
        {"id": ENTRY_ID + 1, "tvg_id": "Else.US", "name": "Else", "epg_source": SOURCE_ID},
    ]
    channel = _channel(name="Unmatched", tvg_id="Nope")
    result = _run(_executor(epg_data=data, channels=[channel]).execute(
        {"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert result.success is False
    assert "No matching" in result.description
    assert "EPG source 'Schedules Direct'" in result.description
    _no_ids(result.description, result.error)


@pytest.mark.parametrize("dry_run", [False, True])
def test_assign_epg_success_names_entry_and_source(dry_run):
    data = [{"id": ENTRY_ID, "tvg_id": "ESPN.US", "name": "ESPN East", "epg_source": SOURCE_ID}]
    client = _client()
    result = _run(_executor(client=client, epg_data=data).execute(
        {"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx(dry_run)))
    assert result.success is True
    assert "EPG entry 'ESPN East'" in result.description
    assert "EPG source 'Schedules Direct'" in result.description
    _no_ids(result.description)
    if not dry_run:
        # The structured fields keep the ID.
        assert result.written_state == {"epg_data_id": ENTRY_ID}


def test_dummy_source_no_entry_error_names_the_source():
    sources = [{"id": SOURCE_ID, "name": "ECM Dummy", "url": "http://h/api/dummy-epg/xmltv/1"}]
    data = [
        {"id": ENTRY_ID, "tvg_id": "x", "name": "Old Event", "epg_source": SOURCE_ID},
        {"id": ENTRY_ID + 1, "tvg_id": "y", "name": "Older Event", "epg_source": SOURCE_ID},
    ]
    channel = _channel(name="Snooker: Round 1", tvg_id="nope")
    result = _run(_executor(epg_sources=sources, epg_data=data, channels=[channel]).execute(
        {"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert result.success is False
    assert "Dummy EPG source 'ECM Dummy'" in result.error
    _no_ids(result.description, result.error)


def test_dummy_source_with_no_data_defers_naming_the_source():
    sources = [{"id": SOURCE_ID, "name": "ECM Dummy", "url": "http://h/api/dummy-epg/xmltv/1"}]
    result = _run(_executor(epg_sources=sources).execute(
        {"type": "assign_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert result.deferred is True
    assert "dummy EPG source 'ECM Dummy'" in result.description
    _no_ids(result.description)


def test_logo_from_epg_with_no_source_data_names_the_source():
    result = _run(_executor().execute(
        {"type": "assign_logo", "value": "from_epg", "epg_id": SOURCE_ID}, _stream(), _ctx()))
    assert result.success is False
    assert "EPG source 'Schedules Direct'" in result.description
    _no_ids(result.description, result.error)


# ---------------------------------------------------------------------------
# Stream profiles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
def test_assign_profile_names_the_stream_profile(dry_run):
    client = _client()
    result = _run(_executor(client=client).execute(
        {"type": "assign_profile", "profile_id": PROFILE_ID}, _stream(), _ctx(dry_run)))
    assert result.success is True
    assert "stream profile 'ffmpeg 720p'" in result.description
    _no_ids(result.description)
    if not dry_run:
        client.update_channel.assert_awaited_with(CHANNEL_ID, {"stream_profile_id": PROFILE_ID})


def test_assign_profile_when_profiles_cannot_be_read():
    client = _client()
    client.get_stream_profiles = AsyncMock(side_effect=RuntimeError("down"))
    result = _run(_executor(client=client).execute(
        {"type": "assign_profile", "profile_id": PROFILE_ID}, _stream(), _ctx()))
    assert result.success is True
    assert "stream profile whose name ECM could not read" in result.description
    _no_ids(result.description)


def test_stream_profiles_are_read_once_per_run():
    client = _client()
    executor = _executor(client=client)
    for _ in range(3):
        _run(executor.execute({"type": "assign_profile", "profile_id": PROFILE_ID}, _stream(), _ctx(True)))
    assert client.get_stream_profiles.await_count == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_unassign_profile_mismatch_names_both_profiles(dry_run):
    client = _client()
    client.get_channel = AsyncMock(return_value=_channel(stream_profile_id=OTHER_PROFILE_ID))
    executor = _executor(client=client, channels=[_channel(stream_profile_id=OTHER_PROFILE_ID)])
    executor._resolve_channel_effective_group = AsyncMock(return_value=(None, False))
    result = _run(executor.execute(
        {"type": "unassign_profile", "target": "selected", "profile_id": PROFILE_ID}, _stream(), _ctx(dry_run)))
    assert result.success is True
    assert "stream profile 'VLC'" in result.description
    assert "stream profile 'ffmpeg 720p'" in result.description
    _no_ids(result.description)


@pytest.mark.parametrize("dry_run", [False, True])
def test_unassign_profile_names_the_removed_profile(dry_run):
    client = _client()
    client.get_channel = AsyncMock(return_value=_channel(stream_profile_id=PROFILE_ID))
    executor = _executor(client=client, channels=[_channel(stream_profile_id=PROFILE_ID)])
    executor._resolve_channel_effective_group = AsyncMock(return_value=(None, False))
    result = _run(executor.execute(
        {"type": "unassign_profile", "target": "all"}, _stream(), _ctx(dry_run)))
    assert result.success is True
    assert "stream profile 'ffmpeg 720p'" in result.description
    _no_ids(result.description)
    if not dry_run:
        assert result.previous_state == {"stream_profile_id": PROFILE_ID}


# ---------------------------------------------------------------------------
# Channels and groups
# ---------------------------------------------------------------------------


def test_remove_channel_already_gone_names_the_channel():
    client = _client()
    client.delete_channel = AsyncMock(side_effect=RuntimeError("404 not found"))
    result = _run(_executor(client=client).remove_channel(CHANNEL_ID))
    assert result.success is True
    assert "'ESPN'" in result.description
    assert result.entity_id == CHANNEL_ID
    _no_ids(result.description)


def test_remove_channel_failure_names_the_channel():
    client = _client()
    client.delete_channel = AsyncMock(side_effect=RuntimeError("boom"))
    result = _run(_executor(client=client).remove_channel(CHANNEL_ID))
    assert result.success is False
    assert "channel 'ESPN'" in result.description
    _no_ids(result.description, result.error)


def test_remove_unknown_channel_failure_has_no_number():
    client = _client()
    client.delete_channel = AsyncMock(side_effect=RuntimeError("boom"))
    result = _run(_executor(client=client, channels=[]).remove_channel(CHANNEL_ID))
    _no_ids(result.description, result.error, result.entity_name)


def test_move_channel_failure_names_the_channel():
    client = _client()
    client.update_channel = AsyncMock(side_effect=RuntimeError("boom"))
    result = _run(_executor(client=client).move_channel_to_uncategorized(CHANNEL_ID))
    assert result.success is False
    assert "channel 'ESPN'" in result.description
    _no_ids(result.description, result.error)


def test_move_nameless_channel_has_no_number():
    # Blank, not null: the executor's name index needs a string.
    channel = _channel(name="")
    result = _run(_executor(channels=[channel]).move_channel_to_uncategorized(CHANNEL_ID))
    assert result.success is True
    assert "channel with no name" in result.description
    _no_ids(result.description, result.entity_name)


def test_delete_group_failure_names_the_group():
    client = _client()
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})
    client.delete_channel_group = AsyncMock(side_effect=RuntimeError("boom"))
    result = _run(_executor(client=client).delete_group_if_empty(GROUP_ID))
    assert result.success is False
    assert "group 'Sports'" in result.description
    _no_ids(result.description, result.error)


def test_delete_group_already_gone_names_the_group():
    client = _client()
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})
    client.delete_channel_group = AsyncMock(side_effect=RuntimeError("404"))
    result = _run(_executor(client=client).delete_group_if_empty(GROUP_ID))
    assert result.success is True
    assert "Group 'Sports'" in result.description
    _no_ids(result.description)


def test_remove_from_channel_fetch_failure_has_no_number():
    client = _client()
    client.get_channel = AsyncMock(side_effect=RuntimeError("boom"))
    stream = _stream()
    stream.channel_id = CHANNEL_ID
    result = _run(_executor(client=client, channels=[]).execute(
        {"type": "remove_from_channel"}, stream, _ctx()))
    assert result.success is False
    _no_ids(result.description, result.error)


def test_sort_group_names_the_group():
    exec_ctx = _ctx()
    result = _run(_executor().execute(
        {"type": "sort_group", "group_id": GROUP_ID}, _stream(), exec_ctx))
    assert result.success is True
    assert "group 'Sports'" in result.description
    assert result.entity_id == GROUP_ID
    _no_ids(result.description)


# ---------------------------------------------------------------------------
# Engine: Pass 5 (dummy EPG refresh and retry) execution-log text
# ---------------------------------------------------------------------------


def test_pass5_log_names_groups_sources_and_profile():
    from channel_pipeline_evaluator import StreamContext as _Ctx
    from tests.unit.test_channel_pipeline_engine import TestPass5ReviewFollowups as _Pass5

    harness = _Pass5()
    ctx = ExecutionContext()
    ctx.current_channel_id = 5000
    deferred = [(5000, harness._action(5), _Ctx(stream_id=1, stream_name="A", m3u_account_id=1), ctx)]
    sources = [{"id": 5, "name": "Dummy 1", "url": "http://ecm/api/dummy-epg/xmltv/1"}]
    results, _ = harness._run(deferred, sources, [harness._profile(1, "P1", [])])

    texts = [a["description"] for entry in results["execution_log"] for a in entry["actions_executed"]]
    joined = " | ".join(texts)
    assert "group 'G1'" in joined
    assert "dummy EPG profile 'P1'" in joined
    assert "EPG source 'Dummy 1'" in joined
    assert "(id=" not in joined and "1644" not in joined


def test_pass5_dry_run_log_says_would_add_in_lower_case():
    """The dry-run profile update reads "Would add ...", not "Would Add" (dlcay)."""
    from channel_pipeline_evaluator import StreamContext as _Ctx
    from tests.unit.test_channel_pipeline_engine import TestPass5ReviewFollowups as _Pass5

    harness = _Pass5()
    ctx = ExecutionContext()
    ctx.current_channel_id = 5000
    deferred = [(5000, harness._action(5), _Ctx(stream_id=1, stream_name="A", m3u_account_id=1), ctx)]
    sources = [{"id": 5, "name": "Dummy 1", "url": "http://ecm/api/dummy-epg/xmltv/1"}]
    results, _ = harness._run(
        deferred, sources, [harness._profile(1, "P1", [])], dry_run=True)

    texts = [a["description"] for entry in results["execution_log"] for a in entry["actions_executed"]]
    texts += [r["action"] for r in results["dry_run_results"]]
    expected = "Would add group 'G1' to dummy EPG profile 'P1'"
    assert texts.count(expected) == 2, texts
    assert not any("Would Add" in t for t in texts)
