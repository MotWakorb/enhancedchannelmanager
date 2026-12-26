"""
Unit tests for the PlaybackProbeTask.

ffmpeg is replaced by a small shell script on PATH, so the task drives a real
subprocess (kill, deadline, stderr pipe). The SSRF relay is replaced by a
context manager that hands ffmpeg a dummy argument.
"""
import asyncio
import json
import os
import shutil
import stat
import subprocess
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from models import StreamStats
from security import stream_outbound
from security.ssrf import SSRFError
from security.stream_outbound import RELAY_FORMAT_WHITELIST, RELAY_MANIFEST_REFUSED
from stream_prober import StreamProber
from tasks import playback_probe
from tasks.playback_probe import PlaybackProbeTask, parse_ffmpeg_stderr

CHANNEL = {"id": 7, "uuid": "uuid-7", "name": "NPO 1", "streams": [101, 102]}
LEAD = {"id": 101, "name": "NPO 1 HD", "url": "http://provider.example/101.ts", "m3u_account": 1}
BACKUP = {"id": 102, "name": "NPO 1 FHD", "url": "http://provider.example/102.ts", "m3u_account": 1}

FAKE_FFMPEG = """#!/bin/sh
[ -n "$FAKE_FFMPEG_MARKER" ] && echo $$ >> "$FAKE_FFMPEG_MARKER"
[ -n "$FAKE_FFMPEG_ARGV" ] && printf '%s\\n' "$@" > "$FAKE_FFMPEG_ARGV"
printf '%b' "$FAKE_FFMPEG_STDERR" >&2
if [ "${FAKE_FFMPEG_EXIT:-0}" = 0 ]; then
    exec sleep "${FAKE_FFMPEG_SLEEP:-0}"
fi
sleep "${FAKE_FFMPEG_SLEEP:-0}"
exit "$FAKE_FFMPEG_EXIT"
"""


class _FakeRelayInput:
    argument = "http://127.0.0.1:1/resource/token"

    def __init__(self, failure=None, is_http_relay=True):
        self._failure = failure
        # Like validated_subprocess_input: only HTTP(S) goes through the relay.
        self.is_http_relay = is_http_relay

    async def raise_for_relay_failure(self):
        if self._failure is not None:
            raise self._failure


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    """Put a fake ffmpeg first on PATH; tests steer it through env vars."""
    script = tmp_path / "ffmpeg"
    script.write_text(FAKE_FFMPEG)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    marker = tmp_path / "started"
    monkeypatch.setenv("FAKE_FFMPEG_MARKER", str(marker))
    monkeypatch.setenv("FAKE_FFMPEG_STDERR", "")
    monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "0")
    monkeypatch.setenv("FAKE_FFMPEG_EXIT", "0")
    return marker


@pytest.fixture
def relay(monkeypatch):
    """Replace the SSRF relay; records the URLs it was asked to open."""
    state = {"urls": [], "failure": None, "open_error": None}

    @asynccontextmanager
    async def fake_input(url, **kwargs):
        state["urls"].append(url)
        if state["open_error"] is not None:
            raise state["open_error"]
        yield _FakeRelayInput(state["failure"], is_http_relay=url.split(":", 1)[0].lower() in ("http", "https"))

    monkeypatch.setattr(playback_probe, "validated_subprocess_input", fake_input)
    return state


@pytest.fixture
def env(test_session, monkeypatch, fake_ffmpeg, relay):
    """Patch the task's collaborators that are not under test."""
    monkeypatch.setattr(playback_probe, "get_session", lambda: test_session)
    monkeypatch.setattr(playback_probe, "VIEWER_POLL_SECONDS", 0.05)
    # The fake plays for well under a minute; this tolerance lets its clean
    # exit count as a complete sample. Tests of ended_early narrow it again.
    monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 1000)
    monkeypatch.setattr(
        playback_probe.BandwidthTracker, "get_top_watched_channels",
        staticmethod(lambda limit=10, sort_by="views": [{"channel_id": "uuid-7"}]),
    )
    resolver = MagicMock()
    resolver.return_value.resolve = AsyncMock(return_value="TestAgent/1.0")
    monkeypatch.setattr(playback_probe, "StreamUserAgentResolver", resolver)
    return {"session": test_session, "marker": fake_ffmpeg, "relay": relay, "resolver": resolver}


def _probed(env, *stream_ids):
    """Give streams the stats row a metadata probe leaves behind."""
    env["session"].add_all(
        StreamStats(stream_id=sid, stream_name=f"Stream {sid}", probe_status="success")
        for sid in stream_ids
    )
    env["session"].commit()


def _assert_nothing_stored(env):
    row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
    assert (row.playback_samples, row.playback_start_failures, row.last_playback_probed) == (None, 0, None)


# Review round 1 (M3/F4, maintainer fix-up for 0m06f.6.5): every attempt that
# reached ffmpeg stamps last_playback_probed, so failing streams move to the
# back of the queue; post-start deaths also count toward start failures.
def _assert_attempt_stamped_only(env, before):
    row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
    assert (row.playback_samples, row.playback_start_failures) == (None, 0)
    assert before <= row.last_playback_probed <= datetime.utcnow()


def _assert_counted_as_start_failure(env, before):
    row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
    assert (row.playback_samples, row.playback_start_failures) == (None, 1)
    assert before <= row.last_playback_probed <= datetime.utcnow()


# Recorded Dispatcharr 0.27.2 account response; ids, names and limits below are
# test variations of that shape (dev's shared admission validates it strictly).
RECORDED_ACCOUNT = json.loads(
    (Path(__file__).parents[1] / "fixtures/bd_igqcy/dispatcharr_v0272_m3u_account.json").read_text()
)


def _account(account_id=1, name="Provider", max_streams=0, profiles=None):
    """An M3U account in the recorded shape; one default profile unless given."""
    account = deepcopy(RECORDED_ACCOUNT)
    template = account.pop("profiles")[0]
    account.update(id=account_id, name=name, max_streams=max_streams)
    if profiles is None:
        profiles = [{"id": account_id * 10 + 1, "name": "Main", "max_streams": max_streams,
                     "is_default": True, "is_active": True}]
    account["profiles"] = [
        {**deepcopy(template), "account": {**template["account"], "id": account_id, "name": name}, **profile}
        for profile in profiles
    ]
    return account


def _make_prober(accounts=None, active_channels=None, streams=None):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=accounts if accounts is not None else [_account()])
    client.get_channel_stats = AsyncMock(return_value={"channels": active_channels or []})
    client.get_channels = AsyncMock(return_value={"results": [CHANNEL], "next": None})
    client.get_channel_streams = AsyncMock(return_value=streams or [LEAD, BACKUP])
    known = {stream["id"]: stream for stream in (streams or [LEAD, BACKUP])}

    async def get_stream(stream_id):
        # Shared admission re-reads each stream before it opens media.
        return deepcopy(known[stream_id])

    client.get_stream = AsyncMock(side_effect=get_stream)
    return StreamProber(client, probe_capacity_wait_timeout=0)


def _make_task(prober, **config):
    task = PlaybackProbeTask()
    task.set_prober(prober)
    if config:
        task.update_config(config)
    return task


async def _claim(prober, label="Other holder"):
    """Claim the prober's run from a separate task, as a second scan would."""
    return prober.claim_probe_run(label)


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("text, expected", [
    ("", (0, 0, 0)),
    ("[mpegts @ 0x1] timestamp discontinuity (stream id=256): -1234, new offset= 5678\n", (1, 0, 0)),
    ("[http @ 0x2] Will reconnect at 1048576 in 0 second(s), error=End of file.\n", (0, 1, 0)),
    ("[http @ 0x2] Will reconnect at 0 in 1 second(s), error=Connection refused.\n", (0, 0, 1)),
    (
        "[mpegts @ 0x1] timestamp discontinuity (stream id=256): 1, new offset= 2\n"
        "[http @ 0x2] Will reconnect at 524288 in 1 second(s), error=Connection reset by peer.\n"
        "[mpegts @ 0x1] timestamp discontinuity (stream id=257): 3, new offset= 4\n"
        "[aac @ 0x3] Invalid frame\n",
        (2, 1, 0),
    ),
    ("[mpegts @ 0x1] Packet corrupt (stream = 0, dts = 1).\n", (0, 0, 0)),
])
def test_parse_ffmpeg_stderr(text, expected):
    assert parse_ffmpeg_stderr(text) == expected


def _status_sequence(*snapshots):
    """get_channel_stats side effect: one snapshot per call, the last repeats.

    An Exception instance in the sequence is raised instead of returned.
    """
    calls = []

    async def get_channel_stats():
        snapshot = snapshots[min(len(calls), len(snapshots) - 1)]
        calls.append(snapshot)
        if isinstance(snapshot, Exception):
            raise snapshot
        return {"channels": snapshot}

    return get_channel_stats


class TestLoginGuard:
    # Maintainer fix-up (0m06f.6.5): capacity is now decided by dev's shared
    # admission, so the skip reasons are the prober's; an account without a
    # default profile cannot be associated with a route and is never opened.
    @pytest.mark.parametrize("profiles, active_channels, reason", [
        pytest.param(
            [{"id": 11, "name": "Main", "max_streams": 1, "is_default": True, "is_active": True}],
            [{"channel_id": "uuid-other", "m3u_profile_id": 11}],
            "Probe skipped: profile capacity is full (profile 'Main': 1/1 connections)",
            id="profile-map",
        ),
        pytest.param(
            [], [],
            "Probe skipped: profile capacity cannot be associated with the media route",
            id="empty-profile-map",
        ),
    ])
    async def test_skips_when_account_has_no_free_login(self, env, profiles, active_channels, reason):
        _probed(env, 101, 102)
        prober = _make_prober(
            accounts=[_account(max_streams=1, profiles=profiles)],
            active_channels=active_channels,
            streams=[LEAD],
        )
        # A stale cached count must not admit the sample; the fresh snapshot decides.
        prober._get_profile_active_connections = AsyncMock(return_value={})
        result = await _make_task(prober).execute()

        assert result.success is True
        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": reason}
        ]
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()

    async def test_unreadable_m3u_accounts_abort_the_run(self, env):
        prober = _make_prober(streams=[LEAD])
        prober.client.get_m3u_accounts = AsyncMock(side_effect=httpx.ConnectError("down"))
        result = await _make_task(prober).execute()

        assert result.success is False
        assert result.error == "M3U_ACCOUNTS_UNAVAILABLE"
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()

    @pytest.mark.parametrize("m3u_account", [None, 5], ids=["unresolvable", "missing-from-map"])
    async def test_skips_stream_with_unknown_account(self, env, m3u_account):
        prober = _make_prober(streams=[{**LEAD, "m3u_account": m3u_account}])
        result = await _make_task(prober).execute()

        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "M3U account unknown"}
        ]
        assert not env["marker"].exists()

    async def test_unlimited_account_still_samples_through_a_profile(self, env):
        # Dev's admission requires exactly one default profile and, with
        # fill_first, prefers it while it has room: the unlimited default route.
        _probed(env, 101)
        prober = _make_prober(
            accounts=[_account(max_streams=0, profiles=[
                {"id": 11, "name": "Main", "max_streams": 0, "is_default": True, "is_active": True},
                {"id": 12, "name": "Second", "max_streams": 0, "is_default": False, "is_active": True,
                 "search_pattern": "provider.example", "replace_pattern": "second.example"},
            ])],
            streams=[LEAD],
        )
        result = await _make_task(prober).execute()

        assert result.success_count == 1
        assert env["relay"]["urls"] == [LEAD["url"]]

    async def test_user_agent_resolves_from_the_listed_stream(self, env):
        _probed(env, 101)
        await _make_task(_make_prober(streams=[LEAD])).execute()

        env["resolver"].return_value.resolve.assert_awaited_once_with(LEAD, stream_id=101)

    async def test_samples_through_free_profile_with_rewritten_url(self, env):
        _probed(env, 101)
        prober = _make_prober(
            accounts=[_account(max_streams=2, profiles=[
                {"id": 11, "name": "Main", "max_streams": 1, "is_default": True, "is_active": True},
                {"id": 12, "name": "Second", "max_streams": 1, "is_default": False, "is_active": True,
                 "search_pattern": "provider.example", "replace_pattern": "second.example"},
            ])],
            active_channels=[{"channel_id": "uuid-other", "m3u_profile_id": 11}],
            streams=[LEAD],
        )
        result = await _make_task(prober).execute()

        assert result.success_count == 1
        assert env["relay"]["urls"] == ["http://second.example/101.ts"]

    async def test_unreadable_status_at_admission_skips_the_stream(self, env):
        _probed(env, 101)
        prober = _make_prober(streams=[LEAD])
        prober.client.get_channel_stats = AsyncMock(side_effect=httpx.ConnectError("down"))
        result = await _make_task(prober).execute()

        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "channel status unavailable"}
        ]
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()
        _assert_nothing_stored(env)

    async def test_malformed_status_skips_the_stream_and_the_run_continues(self, env):
        _probed(env, 101, 102)
        env["session"].query(StreamStats).filter_by(stream_id=102).one().playback_samples = "[]"
        env["session"].query(StreamStats).filter_by(stream_id=102).one().last_playback_probed = (
            datetime.utcnow() - timedelta(days=8)
        )
        env["session"].commit()
        prober = _make_prober()
        prober.client.get_channel_stats = _status_sequence([None], [])
        result = await _make_task(prober, playback_retest_days=7).execute()

        assert result.success is True
        assert [e["id"] for e in result.details["error_streams"]] == [101]
        assert [s["id"] for s in result.details["sampled_streams"]] == [102]

    async def test_stream_without_probe_stats_is_skipped_and_no_row_is_created(self, env):
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "no probe stats yet"}
        ]
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()
        assert env["session"].query(StreamStats).count() == 0

    async def test_skips_channel_that_is_playing(self, env):
        prober = _make_prober(active_channels=[{"channel_id": "uuid-7", "m3u_profile_id": 99}], streams=[LEAD])
        result = await _make_task(prober).execute()

        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "channel is playing"}
        ]
        assert not env["marker"].exists()


class TestProbeGuard:
    async def test_already_running_when_another_holder_has_the_guard(self, env):
        prober = _make_prober()
        assert prober.claim_probe_run("Black Screen Scan") is not None

        result = await _make_task(prober).execute()

        assert result.error == "ALREADY_RUNNING"
        assert prober._probing_in_progress is True
        assert not env["marker"].exists()

    async def test_probe_first_blocks_black_screen_scan(self, env, monkeypatch):
        _probed(env, 101)
        from tasks.black_screen_scan import BlackScreenScanTask

        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        task = _make_task(prober)
        run = asyncio.create_task(task.execute())
        await _wait_for(env["marker"].exists)

        scan = BlackScreenScanTask()
        scan.set_prober(prober)
        scan_result = await scan.execute()
        assert scan_result.success is False
        assert scan_result.error == "PROBE_RUNNING"

        task._cancel_requested = True
        result = await asyncio.wait_for(run, timeout=5)
        assert result.error == "CANCELLED"
        assert prober._probing_in_progress is False

    async def test_scan_first_blocks_playback_probe_and_releases_guard(self, env, monkeypatch):
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        env["session"].add(StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"))
        env["session"].commit()
        prober = _make_prober(streams=[LEAD])
        fetching = asyncio.Event()
        resume = asyncio.Event()

        async def blocked_fetch():
            fetching.set()
            await resume.wait()
            return []

        prober._fetch_all_streams = blocked_fetch
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(fetching.wait(), timeout=5)

        result = await _make_task(prober).execute()
        assert result.error == "ALREADY_RUNNING"
        assert not env["marker"].exists()

        resume.set()
        scan_result = await asyncio.wait_for(scan_run, timeout=5)
        assert scan_result.success is True
        assert prober._probing_in_progress is False

    async def test_cancel_probe_stops_black_screen_scan(self, env, monkeypatch):
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        env["session"].add(StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"))
        env["session"].commit()
        prober = _make_prober()
        prober._fetch_all_streams = AsyncMock(return_value=[LEAD])
        detecting = asyncio.Event()
        resume = asyncio.Event()

        async def blocked_detect(url, stream_id=None):
            detecting.set()
            await resume.wait()
            return False

        prober._detect_black_screen = blocked_detect
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(detecting.wait(), timeout=5)

        assert prober.cancel_probe()["status"] == "cancelling"
        resume.set()
        scan_result = await asyncio.wait_for(scan_run, timeout=5)

        assert scan_result.error == "CANCELLED"
        assert prober._probing_in_progress is False

    async def test_cancel_probe_stops_black_screen_scan_after_a_completed_prior_run(self, env, monkeypatch):
        """Review blocker: cancel_probe answered no_probe_running once any earlier run had completed."""
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        _probed(env, 101)
        prober = _make_prober()
        prober._probe_progress_status = "completed"
        prober._fetch_all_streams = AsyncMock(return_value=[LEAD])
        detecting = asyncio.Event()

        async def endless_detect(url, stream_id=None):
            detecting.set()
            await asyncio.Event().wait()

        prober._detect_black_screen = endless_detect
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(detecting.wait(), timeout=5)

        assert prober.cancel_probe()["status"] == "cancelling"
        scan_result = await asyncio.wait_for(scan_run, timeout=5)

        assert scan_result.error == "CANCELLED"
        assert prober._probing_in_progress is False
        assert not prober._probe_account_connections

    async def test_stop_waits_for_black_screen_ffmpeg_to_be_reaped(self, env, monkeypatch):
        """Review blocker: stop() returned while the scan's ffmpeg was still running."""
        import sys

        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        _probed(env, 101)
        prober = _make_prober()
        prober._fetch_all_streams = AsyncMock(return_value=[LEAD])
        spawned = {}
        started = asyncio.Event()

        async def detect_with_child(url, stream_id=None):
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
            spawned["process"] = process
            started.set()
            try:
                await process.wait()
            finally:
                if process.returncode is None:
                    process.kill()
                await asyncio.shield(process.wait())

        prober._detect_black_screen = detect_with_child
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(started.wait(), timeout=5)

        await asyncio.wait_for(prober.stop(), timeout=5)

        assert spawned["process"].returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(spawned["process"].pid, 0)
        await asyncio.gather(scan_run, return_exceptions=True)
        assert not prober._probe_account_connections

    async def test_scan_failure_releases_guard(self, env, monkeypatch):
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        env["session"].add(StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"))
        env["session"].commit()
        prober = _make_prober(streams=[LEAD])
        prober._fetch_all_streams = AsyncMock(side_effect=httpx.ConnectError("down"))
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)

        with pytest.raises(httpx.ConnectError):
            await scan.execute()
        assert prober._probing_in_progress is False

    async def test_pause_holds_black_screen_scan_until_resume(self, env, monkeypatch):
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        env["session"].add(StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"))
        env["session"].commit()
        prober = _make_prober()
        fetching = asyncio.Event()
        resume = asyncio.Event()

        async def blocked_fetch():
            fetching.set()
            await resume.wait()
            return [LEAD]

        prober._fetch_all_streams = blocked_fetch
        prober._detect_black_screen = AsyncMock(return_value=False)
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(fetching.wait(), timeout=5)

        assert prober.pause_probe()["status"] == "paused"
        resume.set()
        await asyncio.sleep(0.5)
        prober._detect_black_screen.assert_not_awaited()

        prober.resume_probe()
        scan_result = await asyncio.wait_for(scan_run, timeout=5)
        assert scan_result.success is True
        prober._detect_black_screen.assert_awaited_once()

    async def test_task_cancellation_releases_guard(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        run = asyncio.create_task(_make_task(prober).execute())
        await _wait_for(env["marker"].exists)
        assert prober._probing_in_progress is True

        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, timeout=5)
        assert prober._probing_in_progress is False

    async def test_cancel_probe_stops_the_run_and_releases_guard(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        run = asyncio.create_task(_make_task(prober).execute())
        await _wait_for(env["marker"].exists)

        prober.cancel_probe()
        result = await asyncio.wait_for(run, timeout=5)

        assert result.error == "CANCELLED"
        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "cancelled"}]
        assert prober._probing_in_progress is False

    # Dev's ownership model (enhancedchannelmanager-0m06f.6.5 fix-up): a force
    # reset stops the holder, but no other run can claim the prober until the
    # old holder has unwound, so a stale release can never free a newer claim.
    async def test_force_reset_stops_the_run_and_no_new_claim_until_it_exits(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        task = _make_task(prober)
        run = asyncio.create_task(task.execute())
        await _wait_for(env["marker"].exists)

        prober.force_reset_probe_state()
        assert await asyncio.create_task(_claim(prober)) is None
        result = await asyncio.wait_for(run, timeout=5)

        assert result.error == "CANCELLED"
        assert prober._probe_run_task is None
        owner = await asyncio.create_task(_claim(prober))
        assert owner is not None
        assert prober._probing_in_progress is True

    async def test_reset_owner_reads_cancelled_and_a_later_claim_does_not(self, env):
        prober = _make_prober()
        first = await asyncio.create_task(_claim(prober))
        prober.force_reset_probe_state()
        assert prober.probe_run_cancelled(first) is True
        prober.release_probe_run(first)
        second = await asyncio.create_task(_claim(prober))

        assert prober.probe_run_cancelled(first) is True
        assert prober.probe_run_cancelled(second) is False

    async def test_force_reset_stops_black_screen_scan_and_no_new_claim_until_it_exits(self, env, monkeypatch):
        from tasks import black_screen_scan

        monkeypatch.setattr(black_screen_scan, "get_session", lambda: env["session"])
        env["session"].add_all([
            StreamStats(stream_id=101, stream_name="NPO 1 HD", probe_status="success"),
            StreamStats(stream_id=102, stream_name="NPO 1 FHD", probe_status="success"),
        ])
        env["session"].commit()
        prober = _make_prober()
        prober._fetch_all_streams = AsyncMock(return_value=[LEAD, BACKUP])
        detecting = asyncio.Event()
        resume = asyncio.Event()
        detected = []

        async def blocked_detect(url, stream_id=None):
            detected.append(stream_id)
            detecting.set()
            await resume.wait()
            return False

        prober._detect_black_screen = blocked_detect
        scan = black_screen_scan.BlackScreenScanTask()
        scan.set_prober(prober)
        scan._max_concurrent_override = 1
        scan_run = asyncio.create_task(scan.execute())
        await asyncio.wait_for(detecting.wait(), timeout=5)

        prober.force_reset_probe_state()
        assert await asyncio.create_task(_claim(prober)) is None
        resume.set()
        scan_result = await asyncio.wait_for(scan_run, timeout=5)

        assert scan_result.error == "CANCELLED"
        assert len(detected) == 1
        assert prober._probe_run_task is None
        assert await asyncio.create_task(_claim(prober)) is not None

    async def test_set_prober_mid_sample_keeps_run_on_its_prober(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        first = _make_prober(streams=[LEAD])
        task = _make_task(first)
        run = asyncio.create_task(task.execute())
        await _wait_for(env["marker"].exists)

        second = _make_prober(streams=[LEAD])
        task.set_prober(second)
        assert second.claim_probe_run("Black Screen Scan") is not None
        first.cancel_probe()
        result = await asyncio.wait_for(run, timeout=5)

        assert result.error == "CANCELLED"
        assert first._probing_in_progress is False
        assert second._probing_in_progress is True

    async def test_pause_holds_the_next_sample_until_resume(self, env, monkeypatch):
        _probed(env, 101)
        # The first sample outlasts the pause call, so the pause is set while it runs.
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "1.5")
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", playback_samples="[]",
            last_playback_probed=datetime.utcnow() - timedelta(days=8),
        ))
        env["session"].commit()
        prober = _make_prober()
        run = asyncio.create_task(_make_task(prober).execute())
        await _wait_for(env["marker"].exists)

        assert prober.pause_probe()["status"] == "paused"
        await asyncio.sleep(2.5)
        assert len(env["marker"].read_text().split()) == 1
        assert not run.done()

        prober.resume_probe()
        result = await asyncio.wait_for(run, timeout=10)
        assert [s["id"] for s in result.details["sampled_streams"]] == [101, 102]


class TestSharedAdmission:
    """Playback samples go through dev's shared probe admission (0m06f.6.2/88yso).

    Added by the maintainer fix-up for enhancedchannelmanager-0m06f.6.5; each
    test pins one blocker from the review of GH #1035.
    """

    async def test_account_max_streams_is_not_a_cap_over_independent_profiles(self, env):
        # Dispatcharr copies account.max_streams to the DEFAULT profile; a
        # rewritten profile is a separate login with its own limit.
        _probed(env, 101)
        prober = _make_prober(
            accounts=[_account(max_streams=1, profiles=[
                {"id": 11, "name": "Main", "max_streams": 1, "is_default": True, "is_active": True},
                {"id": 12, "name": "Second", "max_streams": 1, "is_default": False, "is_active": True,
                 "search_pattern": "provider.example", "replace_pattern": "second.example"},
            ])],
            active_channels=[{"channel_id": "uuid-other", "m3u_profile_id": 11}],
            streams=[LEAD],
        )
        result = await _make_task(prober).execute()

        assert result.success_count == 1
        assert env["relay"]["urls"] == ["http://second.example/101.ts"]

    async def test_sample_holds_a_local_reservation_until_ffmpeg_exits(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(accounts=[_account(max_streams=1)], streams=[LEAD])
        task = _make_task(prober)
        run = asyncio.create_task(task.execute())
        await _wait_for(env["marker"].exists)

        assert prober._probe_account_connections == {1: 1}
        assert prober._probe_profile_connections == {11: 1}
        # Another ECM probe on the same one-login account is refused meanwhile.
        other = await prober.probe_stream(102, BACKUP["url"], "NPO 1 FHD", stream=BACKUP)
        assert other["probe_status"] == "skipped"

        task._cancel_requested = True
        await asyncio.wait_for(run, timeout=5)
        assert not prober._probe_account_connections
        assert not prober._probe_profile_connections

    async def test_server_group_account_is_deferred_without_media(self, env):
        _probed(env, 101)
        account = _account()
        account["server_group"] = 3
        result = await _make_task(_make_prober(accounts=[account], streams=[LEAD])).execute()

        assert result.details["skipped_streams"] == [{
            "id": 101, "name": "NPO 1 HD",
            "reason": "Probe skipped: shared server-group capacity cannot be verified",
        }]
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()

    async def test_stream_reassigned_since_listing_is_not_opened(self, env):
        _probed(env, 101)
        prober = _make_prober(streams=[LEAD])
        prober.client.get_stream = AsyncMock(return_value={**LEAD, "url": "http://moved.example/101.ts"})
        result = await _make_task(prober).execute()

        assert result.details["skipped_streams"] == [{
            "id": 101, "name": "NPO 1 HD",
            "reason": "Probe skipped: stream route capacity could not be verified",
        }]
        assert env["relay"]["urls"] == []

    async def test_profile_whose_pattern_does_not_match_is_never_used_unrewritten(self, env):
        _probed(env, 101)
        prober = _make_prober(
            accounts=[_account(max_streams=1, profiles=[
                {"id": 11, "name": "Main", "max_streams": 1, "is_default": True, "is_active": True},
                {"id": 12, "name": "Second", "max_streams": 1, "is_default": False, "is_active": True,
                 "search_pattern": "no-such-host", "replace_pattern": "second.example"},
            ])],
            active_channels=[{"channel_id": "uuid-other", "m3u_profile_id": 11}],
            streams=[LEAD],
        )
        result = await _make_task(prober).execute()

        assert [s["id"] for s in result.details["skipped_streams"]] == [101]
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()

    async def test_run_does_not_rebuild_the_probers_profile_maps(self, env):
        _probed(env, 101)
        prober = _make_prober(streams=[LEAD])
        sentinel = {99: 9}
        prober._profile_to_account_map = sentinel
        prober._load_m3u_account_profiles = AsyncMock(side_effect=AssertionError("must not be called"))
        result = await _make_task(prober).execute()

        assert result.success_count == 1
        assert prober._profile_to_account_map is sentinel


class TestSampleOutcomes:
    async def test_viewer_arrival_aborts_and_leaves_stored_window(self, env, monkeypatch):
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        window = [{"at": "2026-10-01T00:00:00Z", "seconds": 300, "discontinuities": 2, "reconnects": 1}]
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD", playback_samples=json.dumps(window),
            playback_seconds=300, playback_discontinuities=2, playback_reconnects=1,
            last_playback_probed=datetime(2026, 10, 1),
        ))
        env["session"].commit()

        prober = _make_prober(accounts=[_account(max_streams=2)], streams=[LEAD])
        # Baseline read at the channel check, then a viewer on the same account
        # (seen by shared admission, which still has a free login, and the polls).
        prober.client.get_channel_stats = _status_sequence(
            [], [{"channel_id": "uuid-other", "m3u_profile_id": 11}],
        )
        before = datetime.utcnow()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.success is True
        assert result.success_count == 0
        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "viewer"}]
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert json.loads(row.playback_samples) == window
        assert (row.playback_seconds, row.playback_discontinuities, row.playback_reconnects) == (300, 2, 1)
        assert row.playback_start_failures == 0
        # The attempt reached ffmpeg, so it stamps the retest clock (review M3/F4).
        assert before <= row.last_playback_probed <= datetime.utcnow()

    async def test_viewer_on_other_account_does_not_abort(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "0.3")
        prober = _make_prober(accounts=[
            _account(1, "Provider", max_streams=2),
            _account(2, "Other", max_streams=2),
        ], streams=[LEAD])
        prober.client.get_channel_stats = AsyncMock(
            return_value={"channels": [{"channel_id": "uuid-x", "m3u_profile_id": 21}]}
        )
        result = await _make_task(prober).execute()

        assert result.success_count == 1
        assert result.details["incomplete_streams"] == []

    async def test_viewer_replacing_another_aborts(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(accounts=[_account(max_streams=2)], streams=[LEAD])
        # The account's connection count stays at one, but the channel changes.
        prober.client.get_channel_stats = _status_sequence(
            [{"channel_id": "uuid-a", "m3u_profile_id": 11}],
            [{"channel_id": "uuid-b", "m3u_profile_id": 11}],
        )
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "viewer"}]

    async def test_unreadable_status_mid_sample_aborts_and_stores_nothing(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        # Channel check, shared admission, then the first poll fails.
        prober.client.get_channel_stats = _status_sequence([], [], httpx.ConnectError("down"))
        before = datetime.utcnow()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.details["incomplete_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "status_unavailable"}
        ]
        _assert_attempt_stamped_only(env, before)

    async def test_deadline_kills_hung_ffmpeg(self, env, monkeypatch):
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 0.3)
        prober = _make_prober()
        task = _make_task(prober)

        loop = asyncio.get_running_loop()
        started = loop.time()
        sample = await task._sample_stream(
            prober, "http://provider.example/101.ts", owner=prober.claim_probe_run("Playback Probe"),
            user_agent="TestAgent/1.0", sample_seconds=0, account_id=1, baseline=set(),
        )

        assert sample.outcome == "deadline"
        assert loop.time() - started < 5

    async def test_offset_0_retries_at_deadline_count_as_failed_start(self, env, monkeypatch):
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", "[http @ 0x2] Will reconnect at 0 in 1 second(s)\\n" * 3)
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 0.3)
        window = [{"at": "2026-10-01T00:00:00Z", "seconds": 300, "discontinuities": 0, "reconnects": 0}]
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD", playback_samples=json.dumps(window),
            playback_seconds=300, last_playback_probed=datetime(2026, 10, 1),
        ))
        env["session"].commit()
        task = _make_task(_make_prober(streams=[LEAD]))
        sample_stream = task._sample_stream

        async def short_sample(*args, **kwargs):
            # The task floors a sample at one minute; the subprocess still runs.
            return await sample_stream(*args, **{**kwargs, "sample_seconds": 0})

        monkeypatch.setattr(task, "_sample_stream", short_sample)
        before = datetime.utcnow()
        result = await asyncio.wait_for(task.execute(), timeout=10)

        [error] = result.details["error_streams"]
        assert error["error"].startswith("failed_start: ffmpeg did not exit within")
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_start_failures == 1
        assert json.loads(row.playback_samples) == window
        # Maintainer fix-up (0m06f.6.5): a failed start is a playback attempt
        # and starts the retest clock, so a start-failed stream is retested.
        assert before <= row.last_playback_probed <= datetime.utcnow()

    async def test_deadline_after_reconnect_is_not_a_failed_start(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", (
            "[http @ 0x2] Will reconnect at 2048 in 1 second(s)\\n"
            + "[http @ 0x2] Will reconnect at 0 in 1 second(s)\\n" * 2
        ))
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 0.3)
        task = _make_task(_make_prober(streams=[LEAD]))
        sample_stream = task._sample_stream

        async def short_sample(*args, **kwargs):
            return await sample_stream(*args, **{**kwargs, "sample_seconds": 0})

        monkeypatch.setattr(task, "_sample_stream", short_sample)
        before = datetime.utcnow()
        result = await asyncio.wait_for(task.execute(), timeout=10)

        [error] = result.details["error_streams"]
        assert error["error"].startswith("ffmpeg did not exit within")
        # Trade-off: a deadline only stamps the attempt.
        _assert_attempt_stamped_only(env, before)

    async def test_poll_error_reaps_ffmpeg(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        task = _make_task(_make_prober(streams=[LEAD]))

        async def broken_poll(*args):
            await _wait_for(lambda: env["marker"].exists() and env["marker"].read_text().strip())
            raise RuntimeError("poll broke")

        monkeypatch.setattr(task, "_poll_viewer", broken_poll)
        result = await asyncio.wait_for(task.execute(), timeout=10)

        assert [e["id"] for e in result.details["error_streams"]] == [101]
        pid = int(env["marker"].read_text().split()[0])
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_relay_failure_names_last_drop(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", "[http @ 0x2] Will reconnect at 2048 in 1 second(s)\\n")
        env["relay"]["failure"] = httpx.ReadError("upstream closed")
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.details["sampled_streams"][0]["reconnects"] == 1
        assert result.details["sampled_streams"][0]["drop_reason"] == "ReadError"

    @pytest.mark.parametrize("stderr, exit_code", [
        pytest.param("[tcp @ 0x1] Connection refused\\n", "1", id="nonzero-exit"),
        pytest.param(
            "[mpegts @ 0x1] timestamp discontinuity (stream id=256)\\n" * 12
            + "[http @ 0x2] Will reconnect at 0 in 1 second(s)\\n" * 3,
            "0", id="offset-0-reconnects-only",
        ),
    ])
    async def test_failed_start_counts_and_leaves_window(self, env, monkeypatch, stderr, exit_code):
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", stderr)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", exit_code)
        window = [{"at": "2026-10-01T00:00:00Z", "seconds": 300, "discontinuities": 0, "reconnects": 0}]
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD", playback_samples=json.dumps(window),
            playback_seconds=300, last_playback_probed=datetime(2026, 10, 1),
        ))
        env["session"].commit()
        before = datetime.utcnow()
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.success_count == 0
        assert [e["error"].split(":")[0] for e in result.details["error_streams"]] == ["failed_start"]
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_start_failures == 1
        assert json.loads(row.playback_samples) == window
        # A failed start starts the retest clock (maintainer fix-up, 0m06f.6.5).
        assert before <= row.last_playback_probed <= datetime.utcnow()

    async def test_nonzero_exit_after_reconnect_is_failed_with_redacted_line(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", (
            "[http @ 0x2] Will reconnect at 2048 in 1 second(s)\\n"
            "[http @ 0x2] Failed to open http://127.0.0.1:1/resource/token: Connection refused\\n"
        ))
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        before = datetime.utcnow()
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.details["error_streams"] == [{
            "id": 101, "name": "NPO 1 HD",
            "error": "failed: [http @ 0x2] Failed to open [REDACTED stream URL]: Connection refused",
        }]
        # A post-start death counts like a failed start (review M3/F4).
        _assert_counted_as_start_failure(env, before)

    async def test_clean_exit_before_sample_length_is_ended_early(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "1")
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 30)
        before = datetime.utcnow()
        result = await asyncio.wait_for(
            _make_task(_make_prober(streams=[LEAD]), sample_minutes=1).execute(), timeout=10,
        )

        assert result.success_count == 0
        assert result.details["error_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "error": "ended_early: no ffmpeg output"}
        ]
        _assert_counted_as_start_failure(env, before)


class TestSampleWindow:
    async def test_window_keeps_last_three_samples(self, env, monkeypatch):
        _probed(env, 101)
        before = datetime.utcnow()
        prober = _make_prober(streams=[LEAD])
        for discontinuities in (1, 2, 3, 4):
            monkeypatch.setenv(
                "FAKE_FFMPEG_STDERR",
                "[mpegts @ 0x1] timestamp discontinuity (stream id=256)\\n" * discontinuities,
            )
            result = await _make_task(prober).execute()
            assert result.success_count == 1

        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert [s["discontinuities"] for s in json.loads(row.playback_samples)] == [2, 3, 4]
        assert row.playback_discontinuities == 9
        assert row.playback_reconnects == 0
        assert before <= row.last_playback_probed <= datetime.utcnow()

    async def test_complete_sample_counts_nonzero_reconnects_and_clears_start_failures(self, env, monkeypatch):
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", (
            "[mpegts @ 0x1] timestamp discontinuity (stream id=256)\\n" * 3
            + "[http @ 0x2] Will reconnect at 1048576 in 1 second(s)\\n"
        ))
        env["session"].add(StreamStats(stream_id=101, stream_name="NPO 1 HD", playback_start_failures=2))
        env["session"].commit()
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.success_count == 1
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert (row.playback_discontinuities, row.playback_reconnects) == (3, 1)
        assert row.playback_start_failures == 0

    async def test_unreadable_window_is_an_error_and_the_run_continues(self, env):
        env["session"].add_all([
            StreamStats(stream_id=101, stream_name="NPO 1 HD", playback_samples="not json"),
            StreamStats(stream_id=102, stream_name="NPO 1 FHD", playback_samples="[]",
                        last_playback_probed=datetime.utcnow() - timedelta(days=8)),
        ])
        env["session"].commit()
        result = await _make_task(_make_prober(), playback_retest_days=7).execute()

        assert result.success is True
        assert [e["id"] for e in result.details["error_streams"]] == [101]
        assert [s["id"] for s in result.details["sampled_streams"]] == [102]

    async def test_retests_backup_stream_only_when_sample_is_stale(self, env):
        _probed(env, 101)
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", playback_samples="[]",
            last_playback_probed=datetime.utcnow() - timedelta(days=8),
        ))
        env["session"].commit()
        result = await _make_task(_make_prober(), playback_retest_days=7).execute()
        assert [s["id"] for s in result.details["sampled_streams"]] == [101, 102]

        result = await _make_task(_make_prober(), playback_retest_days=7).execute()
        assert [s["id"] for s in result.details["sampled_streams"]] == [101]

    def test_complete_sample_sets_is_unstable(self, env):
        prober = _make_prober()
        prober.playback_reconnect_threshold = 4.0
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD",
            playback_samples=json.dumps([
                {"at": "2026-10-20T01:00:00Z", "seconds": 300, "discontinuities": 1, "reconnects": 0},
                {"at": "2026-10-21T01:00:00Z", "seconds": 300, "discontinuities": 1, "reconnects": 0},
            ]),
        ))
        env["session"].commit()
        task = _make_task(prober)
        other = _make_prober()
        other.playback_reconnect_threshold = 100.0
        task.set_prober(other)  # the prober passed to _record_sample decides, not the installed one

        task._record_sample(101, playback_probe.PlaybackSample(
            outcome="complete", seconds=300, discontinuities=4, reconnects=2,
        ), prober)
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_seconds == 900
        assert row.playback_reconnects == 2
        assert row.is_unstable is True  # 2 reconnects over 900 s = 8 per hour, threshold 4

    async def test_incomplete_sample_leaves_is_unstable_untouched(self, env, monkeypatch):
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        # Stored data would classify as stable; the stored flag must survive the aborted sample.
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD", is_unstable=True,
            playback_samples=json.dumps([
                {"at": "2026-10-20T01:00:00Z", "seconds": 450, "discontinuities": 0, "reconnects": 0},
                {"at": "2026-10-21T01:00:00Z", "seconds": 450, "discontinuities": 0, "reconnects": 0},
            ]),
            playback_seconds=900, playback_reconnects=0,
        ))
        env["session"].commit()
        prober = _make_prober(accounts=[_account(max_streams=2)], streams=[LEAD])
        prober.client.get_channel_stats = _status_sequence(
            [], [{"channel_id": "uuid-other", "m3u_profile_id": 11}],
        )
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "viewer"}]
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.is_unstable is True

    def test_discontinuities_never_set_is_unstable(self, env):
        prober = _make_prober()
        prober.playback_reconnect_threshold = 4.0
        env["session"].add(StreamStats(
            stream_id=101, stream_name="NPO 1 HD",
            playback_samples=json.dumps([
                {"at": "2026-10-20T01:00:00Z", "seconds": 300, "discontinuities": 40, "reconnects": 0},
                {"at": "2026-10-21T01:00:00Z", "seconds": 300, "discontinuities": 40, "reconnects": 0},
            ]),
        ))
        env["session"].commit()

        _make_task(prober)._record_sample(101, playback_probe.PlaybackSample(
            outcome="complete", seconds=300, discontinuities=26, reconnects=0,
        ), prober)
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_discontinuities == 106
        assert row.is_unstable is False

    def test_repeated_failed_starts_set_is_unstable(self, env):
        prober = _make_prober()
        prober.playback_start_failure_threshold = 2
        _probed(env, 101)
        task = _make_task(prober)

        task._record_start_failure(101, prober)
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.is_unstable is None

        task._record_start_failure(101, prober)
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_start_failures == 2
        assert row.is_unstable is True


class TestTransport:
    """Review round 1, F1: reconnect counting only exists for the HTTP relay.

    ffmpeg's -reconnect* options belong to its HTTP protocol; a direct
    udp/rtp/rtmp input would refuse them, exit 1 and be misread as a failed
    start, so non-HTTP streams are skipped and never spawn ffmpeg.
    """

    async def test_http_relay_argv_carries_the_reconnect_flags(self, env, tmp_path, monkeypatch):
        _probed(env, 101)
        argv_file = tmp_path / "argv"
        monkeypatch.setenv("FAKE_FFMPEG_ARGV", str(argv_file))
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.success_count == 1
        argv = argv_file.read_text().split("\n")
        for flag in ("-reconnect", "-reconnect_streamed", "-reconnect_on_network_error",
                     "-reconnect_at_eof", "-reconnect_delay_max"):
            assert flag in argv
        assert argv[argv.index("-i") + 1] == _FakeRelayInput.argument
        assert argv[argv.index("-format_whitelist") + 1] == RELAY_FORMAT_WHITELIST
        assert argv.index("-format_whitelist") < argv.index("-i")

    @pytest.mark.parametrize("url", [
        "udp://239.0.0.1:1234", "rtmp://provider.example/live/101", "rtp://239.0.0.2:5004",
    ])
    async def test_non_http_stream_is_skipped_without_spawning_ffmpeg(self, env, url):
        _probed(env, 101)
        stream = {**LEAD, "url": url}
        prober = _make_prober(streams=[stream])
        result = await _make_task(prober).execute()

        assert result.success is True
        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "unsupported_transport"}
        ]
        assert result.details["unsupported_transport_count"] == 1
        assert result.details["error_streams"] == []
        assert env["relay"]["urls"] == []
        assert not env["marker"].exists()
        prober.client.get_stream.assert_not_awaited()
        _assert_nothing_stored(env)

    async def test_non_relay_input_after_admission_never_spawns_ffmpeg(self, env):
        prober = _make_prober()
        task = _make_task(prober)
        sample = await task._sample_stream(
            prober, "rtmp://provider.example/live/101", owner=prober.claim_probe_run("Playback Probe"),
            user_agent="TestAgent/1.0", sample_seconds=60, account_id=1, baseline=set(),
        )

        assert sample.outcome == "unsupported_transport"
        assert not env["marker"].exists()


class TestAttemptRecording:
    """Review round 1, M3/F4: what each outcome writes.

    Only complete samples and failed starts used to write anything, so the
    worst streams (dying after start, ending early, hanging) stayed unknown,
    sorted as healthy and, never stamped, stayed first in the queue.
    """

    async def test_relay_failure_after_admission_stamps_the_attempt(self, env):
        _probed(env, 101)
        env["relay"]["open_error"] = httpx.ConnectError("provider refused")
        before = datetime.utcnow()
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert [e["id"] for e in result.details["error_streams"]] == [101]
        assert not env["marker"].exists()
        _assert_attempt_stamped_only(env, before)

    async def test_not_admitted_stream_stores_nothing(self, env):
        _probed(env, 101)
        prober = _make_prober(
            accounts=[_account(max_streams=1)],
            active_channels=[{"channel_id": "uuid-other", "m3u_profile_id": 11}],
            streams=[LEAD],
        )
        await _make_task(prober).execute()

        _assert_nothing_stored(env)

    # Confirmation review: a provider drop caused by a viewer starting between
    # two polls must not count as a failed start; ffmpeg exits, then one
    # final bounded status read decides.
    _DIES_AFTER_RECONNECT = "[http @ 0x2] Will reconnect at 2048 in 1 second(s)\\n"

    async def test_exit_with_a_new_viewer_on_the_account_is_a_viewer_abort(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", self._DIES_AFTER_RECONNECT)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        prober = _make_prober(accounts=[_account(max_streams=2)], streams=[LEAD])
        # Channel check, shared admission, then the final read after ffmpeg exits.
        prober.client.get_channel_stats = _status_sequence(
            [], [], [{"channel_id": "uuid-other", "m3u_profile_id": 11}],
        )
        before = datetime.utcnow()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "viewer"}]
        assert result.details["error_streams"] == []
        _assert_attempt_stamped_only(env, before)

    async def test_exit_with_unreadable_status_is_status_unavailable(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", self._DIES_AFTER_RECONNECT)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        prober = _make_prober(streams=[LEAD])
        prober.client.get_channel_stats = _status_sequence([], [], httpx.ConnectError("down"))
        before = datetime.utcnow()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert result.details["incomplete_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "status_unavailable"}
        ]
        _assert_attempt_stamped_only(env, before)

    async def test_exit_without_a_new_viewer_still_counts_as_failed(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", self._DIES_AFTER_RECONNECT)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        prober = _make_prober(accounts=[_account(max_streams=2)], streams=[LEAD])
        before = datetime.utcnow()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert [e["error"].split(":")[0] for e in result.details["error_streams"]] == ["failed"]
        _assert_counted_as_start_failure(env, before)
        # The final read happened: check, admission, final poll.
        assert prober.client.get_channel_stats.await_count == 3

    async def test_final_status_read_is_bounded(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", self._DIES_AFTER_RECONNECT)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        monkeypatch.setattr(playback_probe, "VIEWER_POLL_TIMEOUT_SECONDS", 0.2)
        prober = _make_prober(streams=[LEAD])
        reads = []

        async def status():
            reads.append(1)
            if len(reads) >= 3:
                await asyncio.Event().wait()  # Dispatcharr never answers
            return {"channels": []}

        prober.client.get_channel_stats = status
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=10)

        assert loop.time() - started < 5
        assert result.details["incomplete_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": "status_unavailable"}
        ]

    async def test_probe_cancel_action_mid_sample_writes_nothing(self, env, monkeypatch):
        """cancel_probe cancels the sample's task at once, so no outcome is recorded."""
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        prober = _make_prober(streams=[LEAD])
        run = asyncio.create_task(_make_task(prober).execute())
        await _wait_for(env["marker"].exists)

        prober.cancel_probe()
        result = await asyncio.wait_for(run, timeout=5)

        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "cancelled"}]
        _assert_nothing_stored(env)

    async def test_task_stop_seen_at_a_poll_mid_sample_stamps_the_attempt(self, env, monkeypatch):
        """A stop noticed at the next status poll (task cancel, probe reset) ends ffmpeg there: stamp only."""
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_SLEEP", "30")
        task = _make_task(_make_prober(streams=[LEAD]))
        before = datetime.utcnow()
        run = asyncio.create_task(task.execute())
        await _wait_for(env["marker"].exists)

        task._cancel_requested = True
        result = await asyncio.wait_for(run, timeout=5)

        assert result.details["incomplete_streams"] == [{"id": 101, "name": "NPO 1 HD", "reason": "cancelled"}]
        _assert_attempt_stamped_only(env, before)

    async def test_streams_that_keep_ending_early_become_unstable(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 30)
        prober = _make_prober(streams=[LEAD])
        prober.playback_start_failure_threshold = 2
        for _ in range(2):
            await _make_task(prober).execute()

        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_start_failures == 2
        assert row.is_unstable is True

    async def test_failing_streams_do_not_hold_the_front_of_the_queue(self, env, monkeypatch):
        """Starvation: a stream that dies every run must not be first again next run."""
        _probed(env, 101)
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", probe_status="success", playback_start_failures=1,
        ))
        env["session"].commit()
        monkeypatch.setattr(playback_probe, "SAMPLE_DEADLINE_GRACE_SECONDS", 30)  # sleep 0 => ended_early

        def run_with_room_for_one():
            task = _make_task(_make_prober(), run_budget_minutes=5, sample_minutes=4, playback_retest_days=7)
            TestRunBudget._clock(task, 0, 0, 400)
            return task.execute()

        first = await run_with_room_for_one()
        assert [e["id"] for e in first.details["error_streams"]] == [101]
        assert [s["id"] for s in first.details["not_reached_streams"]] == [102]

        second = await run_with_room_for_one()
        assert [e["id"] for e in second.details["error_streams"]] == [102]
        assert [s["id"] for s in second.details["not_reached_streams"]] == [101]


class TestFailedStartRetest:
    """Review finding: a lead demoted for failed starts was never retested.

    The retest query only took streams with a complete-sample window, so a
    source that never completed a sample stayed unstable forever once Smart
    Sort moved it off the lead (maintainer fix-up, 0m06f.6.5).
    """

    async def test_demoted_start_failed_stream_without_a_window_is_retested(self, env):
        _probed(env, 101)
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", probe_status="success",
            playback_start_failures=2, is_unstable=True,
        ))
        env["session"].commit()
        result = await _make_task(_make_prober(), playback_retest_days=7).execute()

        assert sorted(s["id"] for s in result.details["sampled_streams"]) == [101, 102]
        row = env["session"].query(StreamStats).filter_by(stream_id=102).one()
        assert row.playback_start_failures == 0
        assert row.is_unstable is not True

    async def test_start_failed_stream_is_retested_on_the_retest_cadence(self, env, monkeypatch):
        _probed(env, 101)
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", probe_status="success",
            playback_start_failures=1, last_playback_probed=datetime.utcnow() - timedelta(days=8),
        ))
        env["session"].commit()
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", "[tcp @ 0x1] Connection refused\\n")

        first = await _make_task(_make_prober(), playback_retest_days=7).execute()
        assert sorted(e["id"] for e in first.details["error_streams"]) == [101, 102]
        assert env["session"].query(StreamStats).filter_by(stream_id=102).one().playback_start_failures == 2

        # Just failed again: not due until the retest interval has passed.
        second = await _make_task(_make_prober(), playback_retest_days=7).execute()
        assert [e["id"] for e in second.details["error_streams"]] == [101]


class TestRunBudget:
    """Run-wide wall-clock budget (maintainer fix-up, enhancedchannelmanager-0m06f.6.5).

    The budget guards provider connections: no sample starts unless it fits
    in what is left of the budget, and streams not reached go first next run.
    """

    @staticmethod
    def _clock(task, *readings):
        values = list(readings)

        def now():
            return values.pop(0) if len(values) > 1 else values[0]

        task._now = now

    def _two_due_streams(self, env):
        _probed(env, 101)
        env["session"].add(StreamStats(
            stream_id=102, stream_name="NPO 1 FHD", playback_samples="[]",
            last_playback_probed=datetime.utcnow() - timedelta(days=8),
        ))
        env["session"].commit()

    async def test_a_sample_that_would_overrun_the_budget_is_not_started(self, env):
        self._two_due_streams(env)
        task = _make_task(_make_prober(), run_budget_minutes=10, sample_minutes=5, playback_retest_days=7)
        # Run start, then before each stream: the second would end at 700 s > 600 s.
        self._clock(task, 0, 0, 400)
        result = await task.execute()

        assert [s["id"] for s in result.details["sampled_streams"]] == [101]
        assert result.details["not_reached_streams"] == [{"id": 102, "name": "NPO 1 FHD"}]
        assert result.details["run_budget_seconds"] == 600
        assert "1 not reached within the run budget" in result.message
        assert result.success is True
        assert len(env["marker"].read_text().split()) == 1

    async def test_streams_not_reached_are_sampled_first_on_the_next_run(self, env):
        self._two_due_streams(env)
        first = _make_task(_make_prober(), run_budget_minutes=5, sample_minutes=5, playback_retest_days=7)
        self._clock(first, 0, 0, 1)
        result = await first.execute()
        assert [s["id"] for s in result.details["sampled_streams"]] == [101]

        second = _make_task(_make_prober(), run_budget_minutes=5, sample_minutes=5, playback_retest_days=7)
        self._clock(second, 0, 0, 1)
        result = await second.execute()
        assert [s["id"] for s in result.details["sampled_streams"]] == [102]
        assert result.details["not_reached_streams"] == [{"id": 101, "name": "NPO 1 HD"}]

    async def test_budget_defaults_to_60_minutes(self, env):
        _probed(env, 101)
        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert result.details["run_budget_seconds"] == 3600
        assert result.details["not_reached_streams"] == []

    def test_budget_is_a_schedule_parameter_defaulting_to_60(self):
        from routers.tasks import TASK_PARAMETER_SCHEMAS

        [budget] = [p for p in TASK_PARAMETER_SCHEMAS["playback_probe"]["parameters"]
                    if p["name"] == "run_budget_minutes"]
        assert (budget["default"], budget["min"], budget["max"]) == (60, 1, 720)

    def test_budget_round_trips_through_task_config(self):
        task = PlaybackProbeTask()
        task.update_config({"run_budget_minutes": 45})
        assert task.get_config()["run_budget_minutes"] == 45


def test_playback_probe_has_the_same_privilege_tier_as_the_other_probe_tasks():
    """ECM is admin-only; the PO asked for the existing probe-task tier, not a new one."""
    # Every task route is admin-only (bead vrjwg); the one remaining tier is
    # whether the MCP principal is refused the task (bead 5k016).
    from routers.tasks import is_privileged_task_id

    for task_id in ("stream_probe", "black_screen_scan", "failed_stream_reprobe"):
        assert is_privileged_task_id("playback_probe") == is_privileged_task_id(task_id)


class TestUnsupportedFormat:
    """A media format ECM does not probe is no verdict on the stream
    (bead enhancedchannelmanager-043iy): no start failure, never unstable."""

    FORMAT_REFUSAL = (
        "[in#0 @ 0x55d0c502ee00] Format not on whitelist 'hls,mpegts'\\n"
        "[in#0 @ 0x55d0c502ee00] Error opening input: Invalid argument\\n"
    )

    def _assert_no_verdict(self, env, result, before):
        assert result.details["skipped_streams"] == [
            {"id": 101, "name": "NPO 1 HD", "reason": playback_probe.UNSUPPORTED_FORMAT}
        ]
        assert result.details["error_streams"] == []
        row = env["session"].query(StreamStats).filter_by(stream_id=101).one()
        assert row.playback_start_failures == 0
        assert row.is_unstable is None
        assert row.playback_samples is None
        # ffmpeg reached the provider: the retest clock starts.
        assert before <= row.last_playback_probed <= datetime.utcnow()

    async def test_format_refused_by_ffmpeg_is_not_a_start_failure(self, env, monkeypatch):
        _probed(env, 101)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", self.FORMAT_REFUSAL)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        prober = _make_prober(streams=[LEAD])
        prober.playback_start_failure_threshold = 1  # one failed start would mark it unstable
        before = datetime.utcnow()

        result = await _make_task(prober).execute()

        self._assert_no_verdict(env, result, before)

    async def test_manifest_refused_by_the_relay_is_not_a_start_failure(self, env, monkeypatch):
        _probed(env, 101)
        env["relay"]["failure"] = SSRFError(RELAY_MANIFEST_REFUSED)
        monkeypatch.setenv("FAKE_FFMPEG_STDERR", "[http @ 0x1] HTTP error 502 Bad Gateway\\n")
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")
        prober = _make_prober(streams=[LEAD])
        prober.playback_start_failure_threshold = 1
        before = datetime.utcnow()

        result = await _make_task(prober).execute()

        self._assert_no_verdict(env, result, before)

    async def test_other_relay_refusals_still_fail_the_sample(self, env, monkeypatch):
        _probed(env, 101)
        env["relay"]["failure"] = SSRFError("Stream destination is not permitted")
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")

        result = await _make_task(_make_prober(streams=[LEAD])).execute()

        assert [e["id"] for e in result.details["error_streams"]] == [101]
        assert result.details["skipped_streams"] == []

    async def test_a_denied_address_refusal_reports_fixed_text_and_logs_the_reason(
        self, env, monkeypatch, caplog,
    ):
        """Bead sfmql: the report shows fixed text; the host and address stay in the log."""
        from stream_prober import SSRF_REFUSAL_OPERATOR_TEXT

        _probed(env, 101)
        reason = "Host 'sfmql-relay.example' resolves to denied address 169.254.169.254"
        env["relay"]["failure"] = SSRFError(reason)
        monkeypatch.setenv("FAKE_FFMPEG_EXIT", "1")

        with caplog.at_level("WARNING", logger="tasks.playback_probe"):
            result = await _make_task(_make_prober(streams=[LEAD])).execute()

        [error] = result.details["error_streams"]
        assert error["error"] == SSRF_REFUSAL_OPERATOR_TEXT
        assert reason in caplog.text


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not installed (present in the ECM image)"
)
class TestUnsupportedFormatWithRealFfmpeg:
    """The image's real ffmpeg and the real relay; only the provider fetch is
    served in-process."""

    @pytest.fixture
    def real_ffmpeg_and_relay(self, env, monkeypatch, tmp_path):
        # Undo the fake ffmpeg on PATH and the fake relay from ``env``.
        monkeypatch.setenv("PATH", os.environ["PATH"].split(os.pathsep, 1)[1])
        monkeypatch.setattr(
            playback_probe, "validated_subprocess_input", stream_outbound.validated_subprocess_input
        )

        def serve(body, content_type):
            @asynccontextmanager
            async def fake_request(url, **_kwargs):
                yield _ProviderBody(body, content_type, url)

            monkeypatch.setattr(stream_outbound, "stream_request", fake_request)

        return serve

    @staticmethod
    def _media(tmp_path, *args):
        path = tmp_path / "body"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(path)],
            check=True, timeout=60,
        )
        return path.read_bytes()

    @pytest.mark.parametrize("shape", ["wav", "png-slate", "dash"])
    async def test_unlisted_format_leaves_start_failures_and_stability_alone(
        self, env, real_ffmpeg_and_relay, tmp_path, shape
    ):
        _probed(env, 101)
        if shape == "wav":
            body = self._media(tmp_path, "-f", "lavfi", "-i", "sine=duration=2", "-f", "wav")
        elif shape == "png-slate":
            body = self._media(
                tmp_path, "-f", "lavfi", "-i", "color=c=blue:s=64x64", "-frames:v", "1",
                "-f", "image2", "-c:v", "png",
            )
        else:
            body = (
                b'<?xml version="1.0"?>\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
                b'profiles="urn:mpeg:dash:profile:isoff-live:2011" type="static"></MPD>\n'
            )
        real_ffmpeg_and_relay(body, "application/octet-stream")
        prober = _make_prober(streams=[LEAD])
        prober.playback_start_failure_threshold = 1
        before = datetime.utcnow()

        result = await asyncio.wait_for(_make_task(prober).execute(), timeout=120)

        TestUnsupportedFormat()._assert_no_verdict(env, result, before)

    async def test_listed_format_still_plays(self, env, real_ffmpeg_and_relay, tmp_path):
        _probed(env, 101)
        body = self._media(
            tmp_path, "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "2",
            "-c:v", "libx264", "-preset", "ultrafast", "-f", "mpegts",
        )
        real_ffmpeg_and_relay(body, "video/mp2t")

        result = await asyncio.wait_for(_make_task(_make_prober(streams=[LEAD])).execute(), timeout=120)

        # ffmpeg accepted the format and played it (``env`` widens the
        # early-end tolerance, so the short body counts as a sample).
        assert result.details["skipped_streams"] == []
        assert [stream["id"] for stream in result.details["sampled_streams"]] == [101]


class _ProviderBody:
    def __init__(self, body, content_type, url):
        self._body = body
        self.status_code = 200
        self.headers = {"content-type": content_type}
        self.extensions = {"ssrf_logical_url": url}

    def raise_for_status(self):
        return None

    async def aiter_bytes(self, chunk_size=65536):
        for index in range(0, len(self._body), chunk_size):
            yield self._body[index:index + chunk_size]
