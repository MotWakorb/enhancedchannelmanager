"""Stream prober auto-reorder honours the Event Sync master-stream pin
(bead q0iva, follow-up to g73sm / GH #1156).

The post-probe auto-reorder (``_auto_reorder_channels``) and the bulk-probe
reorder (``_auto_reorder_channels_for_streams``) Smart-Sort every stream on a
channel. On a master channel of an Event Sync rule whose effective
``pin_master_stream_first`` is on, the auto-sync master stream must stay
first (identified exactly as Channel Pipeline Pass 3.5 does), and a channel
whose master cannot be identified keeps its order.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
from models import ChannelPipelineRule
from stream_prober import StreamProber

MASTER_CHANNEL_GROUP = 50
MASTER_STREAM_GROUP = 10
OWNER = 1
MASTER_SID = 9001
SEC_HIGH = 7001   # 1080p
SEC_MID = 7002    # 720p

PINS = {MASTER_CHANNEL_GROUP: {MASTER_STREAM_GROUP}}

BY_IDS = [
    {"id": MASTER_SID, "m3u_account": OWNER,
     "channel_group": MASTER_STREAM_GROUP},
    {"id": SEC_HIGH, "m3u_account": 2, "channel_group": 20},
    {"id": SEC_MID, "m3u_account": 3, "channel_group": 30},
]


def _stat(stream_id: int, resolution: str) -> SimpleNamespace:
    return SimpleNamespace(
        stream_id=stream_id, stream_name=f"Stream {stream_id}",
        probe_status="success", resolution=resolution, bitrate=5_000_000,
        video_bitrate=None, bitrate_media_seconds=None, fps=30.0,
        video_codec="h264", audio_channels=2, is_black_screen=False,
        is_low_fps=False, is_low_bitrate=False,
    )


STATS = [
    _stat(MASTER_SID, "854x480"),   # master probes worst
    _stat(SEC_HIGH, "1920x1080"),
    _stat(SEC_MID, "1280x720"),
]


def _channel(cid=100, group=MASTER_CHANNEL_GROUP, streams=None, **extra):
    channel = {
        "id": cid, "name": f"Event {cid}", "channel_group_id": group,
        "auto_created": True, "auto_created_by": OWNER,
        "streams": list(streams or [SEC_MID, MASTER_SID, SEC_HIGH]),
    }
    channel.update(extra)
    return channel


def _session():
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value \
        .all.return_value = list(STATS)
    return session


def _client(channels, by_ids=BY_IDS):
    client = AsyncMock()
    client.get_channels.return_value = {"results": channels, "next": None}
    by_id = {c["id"]: c for c in channels}
    client.get_channel.side_effect = lambda cid: dict(by_id[cid])
    client.get_streams_by_ids.return_value = list(by_ids)
    return client


async def _probe_reorder(channels, pins, *, by_ids=BY_IDS):
    client = _client(channels, by_ids)
    prober = StreamProber(client=client)
    with patch("stream_prober.get_session", return_value=_session()), \
            patch("stream_prober.journal.log_entry") as log_entry, \
            patch.object(channel_pipeline_engine, "load_event_sync_master_pins",
                         AsyncMock(return_value=pins)):
        reordered = await prober._auto_reorder_channels()
    return client, reordered, log_entry


async def _bulk_reorder(channels, pins, *, by_ids=BY_IDS):
    client = _client(channels, by_ids)
    prober = StreamProber(client=client)
    with patch("stream_prober.get_session", return_value=_session()), \
            patch("stream_prober.journal.log_entry") as log_entry, \
            patch.object(channel_pipeline_engine, "load_event_sync_master_pins",
                         AsyncMock(return_value=pins)):
        await prober._auto_reorder_channels_for_streams([MASTER_SID, 8001])
    return client, log_entry


def _writes(client) -> dict:
    return {c.args[0]: c.args[1]["streams"]
            for c in client.update_channel.await_args_list}


@pytest.mark.asyncio
@pytest.mark.parametrize("reorder", [_probe_reorder, _bulk_reorder])
class TestProberPin:
    async def test_master_stays_first_and_secondaries_are_sorted(self, reorder):
        result = await reorder([_channel()], PINS)
        client, log_entry = result[0], result[-1]
        assert _writes(client) == {100: [MASTER_SID, SEC_HIGH, SEC_MID]}
        description = log_entry.call_args.kwargs["description"]
        assert "auto-sync master stream kept first" in description

    async def test_pin_off_keeps_todays_behaviour(self, reorder):
        result = await reorder([_channel()], {})
        assert _writes(result[0]) == {100: [SEC_HIGH, SEC_MID, MASTER_SID]}

    async def test_non_event_sync_channel_is_sorted_as_before(self, reorder):
        other = _channel(cid=200, group=60, streams=[SEC_MID, MASTER_SID, SEC_HIGH])
        result = await reorder([other], PINS)
        assert _writes(result[0]) == {200: [SEC_HIGH, SEC_MID, MASTER_SID]}

    async def test_unidentifiable_master_leaves_the_channel_untouched(self, reorder):
        # Stream details unavailable: identity unknown -> fail safe.
        result = await reorder([_channel()], PINS, by_ids=[])
        result[0].update_channel.assert_not_awaited()

    async def test_manual_channel_in_a_pinned_group_is_sorted(self, reorder):
        """Not Dispatcharr auto-created: clearly not a master channel."""
        manual = _channel(auto_created=False, auto_created_by=None)
        result = await reorder([manual], PINS)
        assert _writes(result[0]) == {100: [SEC_HIGH, SEC_MID, MASTER_SID]}

    async def test_channel_without_an_owner_stream_in_master_groups_is_sorted(
        self, reorder,
    ):
        """Every stream read, none from the owner account in the master
        stream groups (e.g. a channel an override target collects from
        another source group): sorted as before."""
        by_ids = [dict(row) for row in BY_IDS]
        by_ids[0]["channel_group"] = 77
        result = await reorder([_channel()], PINS, by_ids=by_ids)
        assert _writes(result[0]) == {100: [SEC_HIGH, SEC_MID, MASTER_SID]}

    async def test_auto_created_channel_without_owner_is_untouched(self, reorder):
        result = await reorder([_channel(auto_created_by=None)], PINS)
        result[0].update_channel.assert_not_awaited()

    async def test_ambiguous_master_leaves_the_channel_untouched(self, reorder):
        by_ids = BY_IDS + [{"id": 9002, "m3u_account": OWNER,
                            "channel_group": MASTER_STREAM_GROUP}]
        channel = _channel(streams=[SEC_MID, MASTER_SID, 9002, SEC_HIGH])
        result = await reorder([channel], PINS, by_ids=by_ids)
        result[0].update_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_reorder_identity_read_is_one_batch():
    channels = [_channel(),
                _channel(cid=101, streams=[SEC_HIGH, 9003, 8001])]
    by_ids = BY_IDS + [{"id": 9003, "m3u_account": OWNER,
                        "channel_group": MASTER_STREAM_GROUP},
                       {"id": 8001, "m3u_account": 4, "channel_group": 40}]
    client, _ = await _bulk_reorder(channels, PINS, by_ids=by_ids)
    assert client.get_streams_by_ids.await_count == 1
    assert _writes(client)[100] == [MASTER_SID, SEC_HIGH, SEC_MID]
    assert _writes(client)[101][0] == 9003


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_pinned_master_is_never_reported_deprioritized(bulk):
    """A failed master stays first but is not listed as deprioritized."""
    failed_master = _stat(MASTER_SID, "854x480")
    failed_master.probe_status = "failed"
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value \
        .all.return_value = [failed_master, STATS[1], STATS[2]]
    client = _client([_channel()])
    prober = StreamProber(client=client, deprioritize_failed_streams=True)
    with patch("stream_prober.get_session", return_value=session), \
            patch("stream_prober.journal.log_entry") as log_entry, \
            patch.object(channel_pipeline_engine, "load_event_sync_master_pins",
                         AsyncMock(return_value=PINS)):
        if bulk:
            await prober._auto_reorder_channels_for_streams([MASTER_SID])
        else:
            await prober._auto_reorder_channels()
    assert _writes(client) == {100: [MASTER_SID, SEC_HIGH, SEC_MID]}
    kwargs = log_entry.call_args.kwargs
    assert "deprioritized" not in kwargs["description"]
    if bulk:
        assert kwargs["after_value"] is None
    else:
        assert kwargs["after_value"]["deprioritized"] == []


# =============================================================================
# load_event_sync_master_pins: which channels are pinned Event Sync masters
# =============================================================================


# The loader compares active windows with ``datetime.utcnow().date()``.
# Building them from the host's local ``date.today()`` failed between 18:00
# and midnight US Central, when the UTC date is already tomorrow (bead
# 49so8). Freeze the loader's clock at exactly such an instant, and build
# every window from that frozen UTC date, so the result depends on neither
# the host's hour nor its timezone.
FROZEN_UTC_NOW = datetime(2026, 3, 15, 4, 30)  # 2026-03-14 23:30 US Central
FROZEN_UTC_TODAY = FROZEN_UTC_NOW.date()


class _FrozenUtcDatetime(datetime):
    @classmethod
    def utcnow(cls):
        return FROZEN_UTC_NOW

    @classmethod
    def now(cls, tz=None):
        aware = FROZEN_UTC_NOW.replace(tzinfo=timezone.utc)
        if tz is None:
            return aware.astimezone().replace(tzinfo=None)
        return aware.astimezone(tz)


@pytest.fixture
def rule_session_factory(test_engine):
    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    with patch.object(channel_pipeline_engine, "get_session", factory), \
            patch.object(channel_pipeline_engine, "datetime", _FrozenUtcDatetime):
        yield factory


def _add_rule(factory, *, config, enabled=True, active_until=None,
              active_from=None):
    session = factory()
    try:
        session.add(ChannelPipelineRule(
            name=f"r{datetime.utcnow().timestamp()}", enabled=enabled,
            priority=0, conditions="[]", actions="[]",
            event_sync_config=json.dumps(config) if config is not None else None,
            active_until=active_until, active_from=active_from,
            created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
        ))
        session.commit()
    finally:
        session.close()


def _cfg(group, **extra):
    return {"master_group_id": group, "secondary_group_ids": [99], **extra}


@pytest.mark.asyncio
async def test_loader_selects_only_effectively_pinned_live_rules(
    rule_session_factory,
):
    f = rule_session_factory
    _add_rule(f, config=_cfg(10, parse_master_from_stream=True))       # default on
    _add_rule(f, config=_cfg(11, pin_master_stream_first=True))        # explicit on
    _add_rule(f, config=_cfg(12, parse_master_from_stream=True,
                             pin_master_stream_first=False))           # explicit off
    _add_rule(f, config=_cfg(13))                                      # default off
    _add_rule(f, config=_cfg(14, pin_master_stream_first=True), enabled=False)
    _add_rule(f, config=_cfg(15, pin_master_stream_first=True, enabled=False))
    _add_rule(f, config=_cfg(16, pin_master_stream_first=True),
              active_until=FROZEN_UTC_TODAY - timedelta(days=1))
    _add_rule(f, config=None)                                          # standard
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {
        11: {"custom_properties": {"group_override": 55}},
    }

    pins = await channel_pipeline_engine.load_event_sync_master_pins(client)

    assert pins == {10: {10}, 55: {11}}


@pytest.mark.asyncio
async def test_loader_pins_a_rule_with_no_stream_order(rule_session_factory):
    """The pin protects the master from the probe reorder even when the
    rule has no stream order of its own."""
    _add_rule(rule_session_factory, config=_cfg(10, pin_master_stream_first=True))
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {}
    assert await channel_pipeline_engine.load_event_sync_master_pins(
        client) == {10: {10}}


@pytest.mark.asyncio
async def test_loader_unions_rules_sharing_a_channel_group(rule_session_factory):
    """Two pinned rules whose masters land in one override target keep
    BOTH source groups."""
    _add_rule(rule_session_factory, config=_cfg(10, pin_master_stream_first=True))
    _add_rule(rule_session_factory, config=_cfg(12, pin_master_stream_first=True))
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {
        10: {"custom_properties": {"group_override": 55}},
        12: {"custom_properties": {"group_override": 55}},
    }
    assert await channel_pipeline_engine.load_event_sync_master_pins(
        client) == {55: {10, 12}}


@pytest.mark.asyncio
async def test_loader_override_target_master_includes_source_groups(
    rule_session_factory,
):
    """master_group_id is the override TARGET: channels live there and the
    auto-sync streams keep their source group."""
    _add_rule(rule_session_factory, config=_cfg(55, pin_master_stream_first=True))
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {
        10: {"custom_properties": {"group_override": 55}},
        11: {"custom_properties": {"group_override": 99}},
    }
    assert await channel_pipeline_engine.load_event_sync_master_pins(
        client) == {55: {55, 10}}


@pytest.mark.asyncio
async def test_loader_excludes_rules_that_start_in_the_future(
    rule_session_factory,
):
    _add_rule(rule_session_factory, config=_cfg(10, pin_master_stream_first=True),
              active_from=FROZEN_UTC_TODAY + timedelta(days=1))
    client = AsyncMock()
    assert await channel_pipeline_engine.load_event_sync_master_pins(
        client) == {}
    client.get_all_m3u_group_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_loader_settings_failure_with_pinned_rule_fails_closed(
    rule_session_factory,
):
    _add_rule(rule_session_factory, config=_cfg(10, pin_master_stream_first=True))
    client = AsyncMock()
    client.get_all_m3u_group_settings.side_effect = RuntimeError("boom")
    assert await channel_pipeline_engine.load_event_sync_master_pins(
        client) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_reorder_skips_the_cycle_when_group_settings_fail(
    rule_session_factory, bulk,
):
    """Master configured as override SOURCE 10; its channels live in the
    TARGET 55. Without the settings read the pin cannot be placed, so the
    reorder must do nothing this cycle: not sort the master channel
    unpinned (old fallback) and not raise (the probe must finish)."""
    _add_rule(rule_session_factory, config=_cfg(10, pin_master_stream_first=True))
    channel = _channel(group=55)
    client = _client([channel])
    client.get_all_m3u_group_settings.side_effect = RuntimeError("boom")
    prober = StreamProber(client=client)
    with patch("stream_prober.get_session", return_value=_session()), \
            patch("stream_prober.journal.log_entry"):
        if bulk:
            result = await prober._auto_reorder_channels_for_streams([MASTER_SID])
        else:
            result = await prober._auto_reorder_channels()
    assert result == []
    client.update_channel.assert_not_awaited()
    client.get_all_m3u_group_settings.assert_awaited_once()


@pytest.mark.asyncio
async def test_loader_without_pinned_rules_makes_no_dispatcharr_read(
    rule_session_factory,
):
    _add_rule(rule_session_factory, config=_cfg(13))
    client = AsyncMock()
    assert await channel_pipeline_engine.load_event_sync_master_pins(client) == {}
    client.get_all_m3u_group_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_loader_rule_read_failure_returns_no_pins():
    client = AsyncMock()
    with patch.object(channel_pipeline_engine, "get_session",
                      side_effect=RuntimeError("db down")):
        assert await channel_pipeline_engine.load_event_sync_master_pins(
            client) == {}
