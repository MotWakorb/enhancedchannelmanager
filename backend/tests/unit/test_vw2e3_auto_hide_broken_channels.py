"""Auto-hide channels whose streams all fail probes (bead vw2e3, GH #1269).

PO decisions (2027-01-01) these tests pin:

1. Hide with Dispatcharr's global ``hidden_from_output``: from every client.
2. A channel the operator shows again while broken stays shown (override);
   once one of its streams probes healthy the override clears and normal
   auto-hide applies again. ECM never shows a channel it did not hide.
3. Outage guard: a run that would hide more than the configured share of the
   channels it checked hides none and warns (notification + journal).
4. Channels are hidden whatever their group's numbering, and the hide is
   journaled with the channel number they had.

Plus: opt-in (off = no Dispatcharr write at all), unknown evidence changes
nothing, a write-ahead row precedes every Dispatcharr update, a Dispatcharr
older than 0.25 is never sent the field.

Channel objects are the recorded Dispatcharr 0.35.1 channel shape
(``channel_hidden_from_output`` in fixtures/dispatcharr_v019_shapes_recorded.json)
with synthetic ids, names and streams.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import channel_health_visibility as visibility
import database
import stream_prober
from config import get_settings
from models import AutoHiddenChannel, JournalEntry, Notification, StreamStats

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
RECORDED_CHANNEL = json.loads(FIXTURE.read_text())["shapes"]["channel_hidden_from_output"][
    "exchanges"]["channel_create_to_hide"]["body"]

RUN_START = datetime(2027, 1, 1, 12, 0, 0)
IN_RUN = RUN_START + timedelta(minutes=1)
BEFORE_RUN = RUN_START - timedelta(hours=3)


def _channel(cid, streams, *, number=None, hidden=False, group=1, uuid=None):
    channel = copy.deepcopy(RECORDED_CHANNEL)
    channel.update({
        "id": cid,
        "name": f"Synth Channel {cid}",
        "channel_number": float(number if number is not None else 700 + cid),
        "channel_group_id": group,
        "streams": list(streams),
        "hidden_from_output": hidden,
        "uuid": uuid or f"00000000-0000-4000-8000-{cid:012d}",
    })
    return channel


class FakeDispatcharr:
    """Dispatcharr 0.35.1's channel reads and PATCH, as recorded."""

    def __init__(self, channels, version="0.35.1"):
        self.channels = {c["id"]: c for c in channels}
        self.version = version
        self.patches: list[tuple[int, dict]] = []
        self.fail_patch_for: set[int] = set()
        self.list_calls = 0

    async def get_version(self, **_kwargs):
        return {"version": self.version, "timestamp": None}

    async def get_channels(self, page=1, page_size=100, **_kwargs):
        self.list_calls += 1
        results = list(self.channels.values())
        return {"count": len(results), "next": None, "previous": None, "results": copy.deepcopy(results)}

    async def get_channel(self, channel_id):
        return copy.deepcopy(self.channels[channel_id])

    async def update_channel(self, channel_id, data):
        self.patches.append((channel_id, dict(data)))
        if channel_id in self.fail_patch_for:
            raise RuntimeError("synthetic Dispatcharr failure")
        self.channels[channel_id].update(data)
        return copy.deepcopy(self.channels[channel_id])


@pytest.fixture
def db(test_engine):
    factory = sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)
    original = database._SessionLocal
    database._SessionLocal = factory
    try:
        yield factory
    finally:
        database._SessionLocal = original


@pytest.fixture
def enabled(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auto_hide_broken_channels_enabled", True)
    monkeypatch.setattr(settings, "auto_hide_broken_flags", ["black_screen", "low_fps"])
    monkeypatch.setattr(settings, "auto_hide_outage_guard_percent", 100)
    return settings


@pytest.fixture(autouse=True)
def _quiet_notifications():
    with patch(
        "services.notification_service.create_notification_internal", AsyncMock(return_value=None),
    ) as notify:
        yield notify


def _stats(db, stream_id, status, *, at=IN_RUN, **flags):
    session = db()
    try:
        row = session.query(StreamStats).filter_by(stream_id=stream_id).first()
        if row is None:
            row = StreamStats(stream_id=stream_id, stream_name=f"Synth Stream {stream_id}")
            session.add(row)
        row.probe_status = status
        row.last_probed = at
        row.is_black_screen = flags.get("black", False)
        row.is_low_fps = flags.get("low_fps", False)
        row.is_low_bitrate = flags.get("low_bitrate", False)
        session.commit()
    finally:
        session.close()


def _rows(db):
    session = db()
    try:
        return {r.channel_id: r for r in session.query(AutoHiddenChannel).all()}
    finally:
        session.close()


def _journal(db, action_type=None):
    session = db()
    try:
        query = session.query(JournalEntry)
        if action_type:
            query = query.filter(JournalEntry.action_type == action_type)
        return query.order_by(JournalEntry.id).all()
    finally:
        session.close()


async def _run(client, groups=None, start=RUN_START):
    return await visibility.run_after_probe(client, run_started_at=start, channel_group_ids=groups)


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------

class TestStreamVerdicts:

    def _s(self, status, at=IN_RUN, **flags):
        return SimpleNamespace(
            stream_name="Synth", probe_status=status, last_probed=at,
            is_black_screen=flags.get("black", False), is_low_fps=flags.get("low_fps", False),
            is_low_bitrate=flags.get("low_bitrate", False),
        )

    @pytest.mark.parametrize("status", ["failed", "timeout"])
    def test_a_dead_probe_this_run_is_broken(self, status):
        verdict = visibility.stream_verdict(1, self._s(status), [], RUN_START)
        assert verdict.verdict == "broken"

    def test_a_selected_flag_is_broken(self):
        verdict = visibility.stream_verdict(1, self._s("success", black=True), ["black_screen"], RUN_START)
        assert verdict.verdict == "broken" and verdict.reason == "black screen"

    def test_an_unselected_flag_is_healthy(self):
        verdict = visibility.stream_verdict(1, self._s("success", low_bitrate=True), ["black_screen"], RUN_START)
        assert verdict.verdict == "healthy"

    def test_a_failure_from_an_earlier_run_is_unknown(self):
        verdict = visibility.stream_verdict(1, self._s("failed", at=BEFORE_RUN), [], RUN_START)
        assert verdict.verdict == "unknown"

    def test_an_earlier_success_is_still_healthy(self):
        # A stream the run skipped as recently probed had a recent success.
        verdict = visibility.stream_verdict(1, self._s("success", at=BEFORE_RUN), [], RUN_START)
        assert verdict.verdict == "healthy"

    @pytest.mark.parametrize("status", ["error", "pending", "skipped"])
    def test_ecm_side_and_pending_results_are_unknown(self, status):
        assert visibility.stream_verdict(1, self._s(status), [], RUN_START).verdict == "unknown"

    def test_no_stats_is_unknown(self):
        assert visibility.stream_verdict(1, None, [], RUN_START).verdict == "unknown"

    def test_channel_needs_every_stream_broken(self):
        broken = visibility.StreamVerdict(1, "broken", "probe failed")
        unknown = visibility.StreamVerdict(2, "unknown", "probe status error")
        healthy = visibility.StreamVerdict(3, "healthy", "ok")
        assert visibility.channel_verdict([broken, broken]) == "broken"
        assert visibility.channel_verdict([broken, unknown]) == "unknown"
        assert visibility.channel_verdict([broken, healthy]) == "healthy"
        assert visibility.channel_verdict([]) == "unknown"


# ---------------------------------------------------------------------------
# Opt-in and the Dispatcharr gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestOptIn:

    async def test_off_by_default_changes_nothing(self, db):
        assert get_settings().auto_hide_broken_channels_enabled is False
        client = FakeDispatcharr([_channel(1, [11])])
        _stats(db, 11, "failed")
        result = await _run(client)
        assert result == {"status": "disabled"}
        assert client.patches == [] and client.list_calls == 0
        assert _rows(db) == {} and _journal(db) == []

    @pytest.mark.parametrize("version", ["0.24.0", "0.22.1"])
    async def test_before_025_nothing_is_sent(self, db, enabled, version):
        client = FakeDispatcharr([_channel(1, [11])], version=version)
        _stats(db, 11, "failed")
        result = await _run(client)
        assert result["status"] == "unsupported"
        assert "0.25" in result["reason"] and version in result["reason"]
        assert client.patches == [] and _rows(db) == {}

    async def test_unreadable_version_sends_nothing(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        client.get_version = AsyncMock(side_effect=RuntimeError("down"))
        _stats(db, 11, "failed")
        assert (await _run(client))["status"] == "unsupported"
        assert client.patches == []


# ---------------------------------------------------------------------------
# Hide and show
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestHideAndShow:

    async def test_all_streams_broken_hides_from_every_client(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11, 12], number=42), _channel(2, [21])])
        _stats(db, 11, "failed")
        _stats(db, 12, "success", black=True)
        _stats(db, 21, "success")
        result = await _run(client)
        assert result["hidden"] == 1 and result["shown"] == 0
        assert client.patches == [(1, {"hidden_from_output": True})]
        row = _rows(db)[1]
        assert row.state == "hidden" and row.channel_number == 42.0
        assert row.channel_uuid == client.channels[1]["uuid"]
        hide = _journal(db, "auto_hide")
        assert len(hide) == 1 and hide[0].category == "channel" and hide[0].entity_id == 1
        assert "channel number 42" in hide[0].description
        after = json.loads(hide[0].after_value)
        assert after["channel_number"] == 42.0
        assert {s["stream_id"]: s["verdict"] for s in after["streams"]} == {11: "broken", 12: "broken"}
        assert {s["stream_id"]: s["reason"] for s in after["streams"]} == {11: "probe failed", 12: "black screen"}

    async def test_one_healthy_stream_keeps_the_channel(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11, 12])])
        _stats(db, 11, "failed")
        _stats(db, 12, "success")
        await _run(client)
        assert client.patches == [] and _rows(db) == {}

    async def test_unknown_evidence_changes_nothing(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11, 12]), _channel(2, [21]), _channel(3, [])])
        _stats(db, 11, "failed")
        _stats(db, 12, "error")                 # ECM-side, no evidence
        _stats(db, 21, "failed", at=BEFORE_RUN)  # not probed in this run
        result = await _run(client)
        assert client.patches == [] and _rows(db) == {}
        assert result["guard"]["checked"] == 2  # channel 3 has no streams

    async def test_recovered_stream_shows_the_channel_again(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        _stats(db, 11, "failed")
        await _run(client)
        assert client.channels[1]["hidden_from_output"] is True
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["shown"] == 1
        assert client.patches[-1] == (1, {"hidden_from_output": False})
        assert _rows(db) == {}
        show = _journal(db, "auto_show")
        assert len(show) == 1 and "probed healthy" in show[0].description

    async def test_a_channel_hidden_by_hand_is_never_shown(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11], hidden=True)])
        _stats(db, 11, "success")
        await _run(client)
        _stats(db, 11, "failed", at=IN_RUN)
        await _run(client)
        assert client.patches == [] and _rows(db) == {}
        assert client.channels[1]["hidden_from_output"] is True

    async def test_hidden_channels_are_checked_in_scope_only(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11], group=1), _channel(2, [21], group=2)])
        _stats(db, 11, "failed")
        _stats(db, 21, "failed")
        result = await _run(client, groups=frozenset({2}))
        assert client.patches == [(2, {"hidden_from_output": True})]
        assert result["guard"]["checked"] == 1

    async def test_compact_numbered_group_channels_are_hidden_with_their_number(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11], number=1), _channel(2, [21], number=2), _channel(3, [31], number=3)])
        _stats(db, 11, "success")
        _stats(db, 21, "timeout")
        _stats(db, 31, "success")
        await _run(client)
        (hide,) = _journal(db, "auto_hide")
        assert hide.entity_id == 2 and "channel number 2" in hide.description
        assert json.loads(hide.before_value)["channel_number"] == 2.0


# ---------------------------------------------------------------------------
# Operator override (PO decision 2, as corrected)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestOperatorOverride:

    async def _hidden(self, db, client):
        _stats(db, 11, "failed")
        await _run(client)
        assert _rows(db)[1].state == "hidden"

    async def test_shown_outside_ecm_is_recorded_and_not_hidden_again(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        await self._hidden(db, client)
        client.channels[1]["hidden_from_output"] = False  # operator shows it in Dispatcharr
        patches = len(client.patches)
        _stats(db, 11, "failed", at=IN_RUN + timedelta(hours=1))
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["overrides"] == 1 and result["hidden"] == 0
        assert len(client.patches) == patches
        assert _rows(db)[1].state == "operator_shown"
        assert len(_journal(db, "auto_hide_override")) == 1
        # Still broken on the next run: still not hidden.
        _stats(db, 11, "failed", at=IN_RUN + timedelta(hours=2))
        await _run(client, start=RUN_START + timedelta(hours=2))
        assert len(client.patches) == patches

    async def test_show_now_records_the_override(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        await self._hidden(db, client)
        row = await visibility.show_now(client, 1)
        assert row["state"] == "operator_shown"
        assert client.channels[1]["hidden_from_output"] is False
        (override,) = _journal(db, "auto_hide_override")
        assert override.user_initiated is True
        _stats(db, 11, "failed", at=IN_RUN + timedelta(hours=1))
        await _run(client, start=RUN_START + timedelta(hours=1))
        assert client.channels[1]["hidden_from_output"] is False

    async def test_a_healthy_probe_clears_the_override_and_auto_hide_applies_again(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        await self._hidden(db, client)
        await visibility.show_now(client, 1)
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["overrides_cleared"] == 1 and _rows(db) == {}
        assert len(_journal(db, "auto_hide_override_clear")) == 1
        _stats(db, 11, "failed", at=IN_RUN + timedelta(hours=2))
        result = await _run(client, start=RUN_START + timedelta(hours=2))
        assert result["hidden"] == 1
        assert client.channels[1]["hidden_from_output"] is True

    async def test_hidden_by_hand_after_an_override_is_released_never_shown(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        await self._hidden(db, client)
        await visibility.show_now(client, 1)
        client.channels[1]["hidden_from_output"] = True  # operator hides it by hand
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        patches = len(client.patches)
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["released"] == 1 and _rows(db) == {}
        assert len(client.patches) == patches
        assert client.channels[1]["hidden_from_output"] is True

    async def test_show_now_refuses_a_channel_ecm_did_not_hide(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11], hidden=True)])
        with pytest.raises(visibility.AutoHideNotFound):
            await visibility.show_now(client, 1)
        assert client.patches == []


# ---------------------------------------------------------------------------
# Write-ahead and identity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestWriteAheadAndIdentity:

    async def test_the_row_is_written_before_dispatcharr_is_asked(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        _stats(db, 11, "failed")
        seen = {}
        original = client.update_channel

        async def spy(channel_id, data):
            seen["row"] = _rows(db).get(channel_id)
            return await original(channel_id, data)

        client.update_channel = spy
        await _run(client)
        assert seen["row"] is not None and seen["row"].state == "hiding"

    async def test_a_failed_hide_keeps_the_row_and_the_next_run_drops_it(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        client.fail_patch_for = {1}
        _stats(db, 11, "failed")
        result = await _run(client)
        assert result["failed"] == 1 and _rows(db)[1].state == "hiding"
        assert _journal(db, "auto_hide") == []
        client.fail_patch_for = set()
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        await _run(client, start=RUN_START + timedelta(hours=1))
        assert _rows(db) == {}
        assert client.channels[1]["hidden_from_output"] is False

    async def test_a_hide_that_landed_despite_an_error_is_still_ecms(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        original = client.update_channel

        async def lands_then_fails(channel_id, data):
            await original(channel_id, data)
            raise RuntimeError("response lost")

        client.update_channel = lands_then_fails
        _stats(db, 11, "failed")
        await _run(client)
        client.update_channel = original
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["shown"] == 1
        assert client.channels[1]["hidden_from_output"] is False

    async def test_a_row_whose_channel_changed_uuid_is_released(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        _stats(db, 11, "failed")
        await _run(client)
        # A restore onto another Dispatcharr: id 1 is now some other hidden channel.
        client.channels[1] = _channel(1, [11], hidden=True, uuid="11111111-1111-4111-8111-111111111111")
        _stats(db, 11, "success", at=IN_RUN + timedelta(hours=1))
        patches = len(client.patches)
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["released"] == 1 and result["shown"] == 0
        assert len(client.patches) == patches and _rows(db) == {}

    async def test_a_row_whose_channel_was_deleted_is_released(self, db, enabled):
        client = FakeDispatcharr([_channel(1, [11])])
        _stats(db, 11, "failed")
        await _run(client)
        del client.channels[1]
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["released"] == 1 and _rows(db) == {}


# ---------------------------------------------------------------------------
# Outage guard (PO decision 3)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestOutageGuard:

    def _install(self, db, broken, healthy):
        channels = []
        for cid in range(1, broken + healthy + 1):
            channels.append(_channel(cid, [cid * 10]))
            _stats(db, cid * 10, "failed" if cid <= broken else "success")
        return FakeDispatcharr(channels)

    async def test_more_than_the_share_hides_none_and_warns(self, db, enabled, _quiet_notifications):
        enabled.auto_hide_outage_guard_percent = 25
        client = self._install(db, broken=3, healthy=7)  # 30% > 25%
        result = await _run(client)
        assert client.patches == [] and _rows(db) == {}
        assert result["guard"] == {
            "checked": 10, "would_hide": 3, "share_percent": 30.0,
            "threshold_percent": 25, "blocked": True,
        }
        (guard,) = _journal(db, "auto_hide_guard")
        assert "25%" in guard.description and "hid none" in guard.description
        _quiet_notifications.assert_awaited_once()
        assert _quiet_notifications.await_args.kwargs["notification_type"] == "warning"

    async def test_exactly_the_share_still_hides(self, db, enabled):
        enabled.auto_hide_outage_guard_percent = 25
        client = self._install(db, broken=1, healthy=3)  # 25% is not more than 25%
        result = await _run(client)
        assert result["hidden"] == 1 and result["guard"]["blocked"] is False

    async def test_shows_still_happen_while_the_guard_blocks_hides(self, db, enabled):
        client = self._install(db, broken=1, healthy=9)
        await _run(client)
        assert client.channels[1]["hidden_from_output"] is True
        enabled.auto_hide_outage_guard_percent = 10
        for cid in range(2, 5):
            _stats(db, cid * 10, "failed", at=IN_RUN + timedelta(hours=1))
        _stats(db, 10, "success", at=IN_RUN + timedelta(hours=1))
        result = await _run(client, start=RUN_START + timedelta(hours=1))
        assert result["guard"]["blocked"] is True and result["shown"] == 1
        assert client.channels[1]["hidden_from_output"] is False


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestPreview:

    async def test_preview_changes_nothing_and_says_what_would_happen(self, db, enabled):
        enabled.auto_hide_outage_guard_percent = 50
        client = FakeDispatcharr([_channel(1, [11]), _channel(2, [21]), _channel(3, [31], hidden=True)])
        _stats(db, 11, "failed", at=BEFORE_RUN)  # preview reads the latest result
        _stats(db, 21, "success")
        _stats(db, 31, "failed")
        result = await visibility.preview(client)
        assert [c["channel_id"] for c in result["would_hide"]] == [1]
        assert [c["channel_id"] for c in result["hidden_by_hand"]] == [3]
        assert result["guard"]["blocked"] is False
        assert client.patches == [] and _rows(db) == {} and _journal(db) == []


# ---------------------------------------------------------------------------
# The probe run calls the step on complete runs only
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("vlc_stream_user_agent")
class TestProbeRunHook:

    async def _probe(self, test_engine, monkeypatch, **kwargs):
        from media_bitrate import BitrateSample
        from stream_prober import StreamProber
        from tests.conftest import unlimited_probe_stream

        monkeypatch.setattr(stream_prober, "get_session", sessionmaker(bind=test_engine, expire_on_commit=False))
        client = AsyncMock()
        client.get_channel_groups.return_value = [{"id": 7, "name": "Sports"}]
        prober = StreamProber(client=client, parallel_probing_enabled=False)
        prober._persist_probe_history = lambda: None
        stream = unlimited_probe_stream(prober, 20, "http://example.test/20")
        hook = AsyncMock(return_value={"status": "completed"})
        with patch.object(prober, "_fetch_channel_stream_ids", AsyncMock(return_value=({20}, {20: ["C"]}, {20: 1}))), \
                patch.object(prober, "_fetch_all_streams", AsyncMock(return_value=[stream])), \
                patch.object(prober, "_run_ffprobe", AsyncMock(side_effect=RuntimeError("dead"))), \
                patch.object(prober, "_measure_stream_bitrate", AsyncMock(return_value=BitrateSample(video_bps=1))), \
                patch.object(prober, "_push_stats_to_dispatcharr", AsyncMock()), \
                patch.object(prober, "_create_probe_notification", AsyncMock()), \
                patch.object(prober, "_update_probe_notification", AsyncMock()), \
                patch.object(prober, "_finalize_probe_notification", AsyncMock()), \
                patch("channel_health_visibility.run_after_probe", hook), \
                patch("stream_prober.asyncio.sleep", AsyncMock()):
            client.get_stream.return_value = stream
            result = await prober.probe_all_streams(**kwargs)
        return result, hook

    async def test_a_complete_run_calls_the_step_with_its_scope(self, test_engine, monkeypatch):
        result, hook = await self._probe(test_engine, monkeypatch, channel_groups_override=["Sports"])
        assert result["status"] == "completed"
        hook.assert_awaited_once()
        assert hook.await_args.kwargs["channel_group_ids"] == frozenset({7})
        assert isinstance(hook.await_args.kwargs["run_started_at"], datetime)

    async def test_a_reprobe_of_chosen_streams_does_not(self, test_engine, monkeypatch):
        _result, hook = await self._probe(test_engine, monkeypatch, stream_ids_filter=[20])
        hook.assert_not_awaited()

    async def test_a_failing_step_never_fails_the_probe_run(self, test_engine, monkeypatch):
        with patch.object(visibility, "run_after_probe", AsyncMock(side_effect=RuntimeError("boom"))):
            from stream_prober import StreamProber

            prober = StreamProber(client=AsyncMock(), parallel_probing_enabled=False)
            assert (await prober._auto_hide_after_probe(RUN_START, None)) == {"status": "failed"}


# ---------------------------------------------------------------------------
# Recorded Dispatcharr 0.35.1 shapes (fixtures/dispatcharr_v035_auto_hide_recorded.json)
# ---------------------------------------------------------------------------

LIVE = json.loads(
    (FIXTURE.parent / "dispatcharr_v035_auto_hide_recorded.json").read_text()
)
LIVE_EX = LIVE["shapes"]["channel_auto_hide"]["exchanges"]


class TestRecordedShapes:

    def test_recorded_on_0351(self):
        assert LIVE["capture"]["dispatcharr_version"] == "0.35.1"

    def test_a_patch_shows_and_hides_and_keeps_identity(self):
        shown = LIVE_EX["channel_patch_hidden_false"]["body"]
        hidden = LIVE_EX["channel_patch_hidden_true_again"]["body"]
        before = LIVE_EX["channel_get_hidden_with_stream"]["body"]
        assert before["hidden_from_output"] is True and shown["hidden_from_output"] is False
        assert hidden["hidden_from_output"] is True
        for key in ("id", "uuid", "channel_number", "streams"):
            assert shown[key] == before[key] == hidden[key]

    def test_the_m3u_output_leaves_a_hidden_channel_out(self):
        name = LIVE_EX["channel_get_hidden_with_stream"]["body"]["name"]

        def names(key):
            return [line.rsplit(",", 1)[1] for line in LIVE_EX[key]["extinf_lines"]]

        assert name not in names("output_m3u_while_hidden")
        assert name in names("output_m3u_after_show")

    def test_the_planner_reads_the_recorded_list(self):
        channels = LIVE_EX["channels_list_visibility_all"]["body"]["results"]
        assert all(isinstance(c["streams"], list) and "uuid" in c and "hidden_from_output" in c for c in channels)
        hidden_by_hand = LIVE_EX["channel_get_hidden_with_stream"]["body"]
        stats = {
            sid: SimpleNamespace(stream_name="Synth", probe_status="success", last_probed=IN_RUN,
                                 is_black_screen=False, is_low_fps=False, is_low_bitrate=False)
            for c in channels for sid in c["streams"]
        }
        plan = visibility.plan_actions(
            channels, in_scope=lambda c: True, stats_by_stream=stats, rows={},
            flags=["black_screen"], run_started_at=RUN_START, guard_percent=25,
        )
        # Healthy everywhere and no ECM rows: nothing to hide or show, and the
        # channel hidden by hand stays hidden.
        assert plan.hides == [] and plan.shows == []
        assert plan.checked == sum(1 for c in channels if c["streams"])
        assert any(c["id"] == hidden_by_hand["id"] and c["hidden_from_output"] for c in channels)
