"""88yso: real admission policy, recorded account + synthetic finite profiles."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.unit.test_stream_probe_capacity import (
    URL,
    prepare_probe_all,
    unlimited_probe as unlimited_probe,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

_real_sleep = asyncio.sleep


async def _until(predicate, what, turns=10_000):
    """Step the event loop until ``predicate()`` holds; fail if it never does.

    The bound counts loop turns, not seconds. Every await on these paths is a
    mock or a gated capacity re-poll, so progress needs no real time, and a
    slow or loaded host cannot make a correct prober miss the bound.
    """
    for _ in range(turns):
        if predicate():
            return
        await _real_sleep(0)
    pytest.fail(f"never reached: {what}")


@pytest.fixture
def capacity_polls(monkeypatch):
    """Park each capacity re-poll (a non-zero sleep) until the test opens ``gate``.

    ``waiting`` counts probes parked in a re-poll: a probe there was refused
    admission and is waiting, which the test can assert instead of guessing
    from a short real-time sleep.
    """
    polls = SimpleNamespace(waiting=0, gate=asyncio.Event())

    async def parked(delay, result=None):
        if delay <= 0:
            return await _real_sleep(0, result)
        polls.waiting += 1
        try:
            await polls.gate.wait()
        finally:
            polls.waiting -= 1
        return await _real_sleep(0, result)

    monkeypatch.setattr(asyncio, "sleep", parked)
    return polls


async def _stop(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def finite_probe(unlimited_probe):
    prober, account, stream = unlimited_probe
    account["max_streams"] = account["profiles"][0]["max_streams"] = 2
    prober.max_concurrent_probes = 2
    prober.probe_capacity_wait_timeout = 0
    return prober, account, stream


def add_spare(account):
    spare = deepcopy(account["profiles"][0])
    spare.update(id=13, is_default=False, max_streams=1,
                 search_pattern="/user/password/", replace_pattern="/other/login/")
    account["profiles"].append(spare)
    return spare


async def test_finite_provider_with_one_free_slot_is_measured(finite_probe):
    prober, _, _ = finite_probe
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}]}
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"


@pytest.mark.parametrize("lane", ["single", "bulk", "all_parallel", "all_sequential"])
async def test_secondary_login_not_blocked_by_default_account_limit(finite_probe, lane):
    prober, account, _ = finite_probe
    account["max_streams"] = account["profiles"][0]["max_streams"] = 1
    add_spare(account)
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}]}
    prepare_probe_all(prober, lane != "all_sequential")
    if lane == "single":
        result = await prober.probe_stream(7, URL)
        assert result["probe_status"] == "success"
    elif lane == "bulk":
        assert (await prober.probe_streams_by_ids([7]))["status"] == "completed"
    else:
        assert (await prober.probe_all_streams(skip_m3u_refresh=True))["status"] == "completed"
    prober._run_ffprobe.assert_awaited_once_with(
        URL.replace("/user/password/", "/other/login/"), user_agent="VLC/3.0.20 LibVLC/3.0.20"
    )


async def test_wait_rechecks_then_measures_without_health_failure(finite_probe):
    prober, _, _ = finite_probe
    prober.probe_capacity_wait_timeout = 1
    prober.client.get_channel_stats.side_effect = [
        {"channels": [{"m3u_profile_id": 12}] * 2}, {"channels": []},
    ]
    result = await prober.probe_stream(7, URL)
    assert result["probe_status"] == "success"
    assert prober.client.get_channel_stats.await_count == 2
    assert prober._save_probe_result.call_count == 1


async def test_capacity_timeout_has_specific_reason_and_no_health_write(finite_probe):
    prober, _, _ = finite_probe
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    result = await prober.probe_stream(7, URL)
    assert result["probe_status"] == "skipped"
    assert "full" in result["deferred_reason"].lower()
    assert "profile 'HD Homerun Default': 2/2 connections" in result["deferred_reason"]
    assert "coordination" not in result["deferred_reason"]
    prober._save_probe_result.assert_not_called()
    prober._run_ffprobe.assert_not_awaited()


async def test_status_failure_uses_successful_snapshot_but_counts_local_probes(finite_probe):
    prober, _, _ = finite_probe
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    prober.client.get_channel_stats.side_effect = RuntimeError("unavailable")
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    prober._probe_profile_connections[12] = 2
    result = await prober.probe_stream(7, URL)
    assert result["probe_status"] == "skipped"


async def test_status_cache_expires_at_thirty_seconds(finite_probe, monkeypatch):
    prober, _, _ = finite_probe
    clock = [100.0]
    monkeypatch.setattr(prober, "_capacity_now", lambda: clock[0], raising=False)
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    prober.client.get_channel_stats.side_effect = RuntimeError("unavailable")
    clock[0] = 130.0
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    clock[0] = 130.001
    result = await prober.probe_stream(7, URL)
    assert result["probe_status"] == "skipped"
    assert "status" in result["deferred_reason"].lower()
    assert prober._run_ffprobe.await_count == 2


@pytest.mark.parametrize("lane", ["bulk", "all_parallel", "all_sequential", "quality", "queued"])
async def test_full_provider_wait_does_not_block_another_provider(finite_probe, lane, monkeypatch, capacity_polls):
    prober, account, stream = finite_probe
    # Wall-clock-independent (bead wmmrm): the capacity deadline runs on a
    # clock only the test advances, the full provider's re-polls park until
    # the test opens the gate, and progress is awaited by loop turns, so the
    # full provider stays queued however slow the host is.
    prober.probe_capacity_wait_timeout = 300
    clock = [0.0]
    monkeypatch.setattr(prober, "_capacity_now", lambda: clock[0])
    other = deepcopy(account)
    other["id"] = 20
    other["profiles"][0]["id"] = 21
    prober.client.get_m3u_accounts.return_value.append(other)
    second = {**stream, "id": 8, "m3u_account": 20}
    rows = [stream, {**stream, "id": 9}, {**stream, "id": 10}, second]
    prober._fetch_all_streams.return_value = rows
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    prepare_probe_all(prober, lane != "all_sequential")
    prober._fetch_channel_stream_ids.return_value = ({7, 8, 9, 10}, {}, {})
    measured = asyncio.Event()

    async def media(*args, **kwargs):
        measured.set()
        return {"streams": []}

    prober._run_ffprobe.side_effect = media
    if lane in ("quality", "queued"):
        from channel_pipeline_engine import ChannelPipelineEngine

        engine = ChannelPipelineEngine.__new__(ChannelPipelineEngine)
        engine._stream_stats_cache = {}
        engine._load_stream_stats = AsyncMock()
        contexts = [SimpleNamespace(stream_id=s["id"], stream_url=s["url"], stream_name=s["name"]) for s in rows]
        rule = SimpleNamespace(id=1, sort_field="quality", probe_on_sort=True)
        results = {"execution_log": [], "dry_run_results": []}
        if lane == "quality":
            operation = engine._probe_unprobed_streams([(ctx, rule, [], []) for ctx in contexts], [rule], results, False)
        else:
            operation = engine._batch_probe_streams({7, 8, 9, 10}, contexts, results, False)
        # Match production get_prober lookup without replacing admission.
        monkeypatch.setattr("stream_prober.get_prober", lambda: prober)
    else:
        operation = (prober.probe_streams_by_ids([7, 9, 10, 8]) if lane == "bulk"
                     else prober.probe_all_streams(skip_m3u_refresh=True))
    task = asyncio.create_task(operation)
    try:
        await _until(lambda: measured.is_set() or task.done(), "the other provider measured")
        assert measured.is_set(), "the other provider was not measured"
        assert not task.done(), "full provider should still be queued"
        assert capacity_polls.waiting >= 1, "the full provider is not in its capacity wait"
        clock[0] += 301  # expire the queued probes' capacity deadline
        capacity_polls.gate.set()
        await _until(task.done, "queued probes deferred after the deadline", turns=100_000)
        result = task.result()
        if lane in ("quality", "queued"):
            assert "3 skipped" in str(results["execution_log"])
        else:
            assert result["status"] == "deferred"
            assert prober.get_probe_progress()["success_count"] == 1
            assert prober.get_probe_progress()["skipped_count"] == 3
    finally:
        capacity_polls.gate.set()
        await _stop(task)


async def test_global_media_limit_applies_across_single_callers(finite_probe, capacity_polls):
    prober, _, stream = finite_probe
    prober.max_concurrent_probes = 1
    prober.probe_capacity_wait_timeout = 300
    release = asyncio.Event()
    active = 0
    peak = 0

    async def media(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await release.wait()
        active -= 1
        return {"streams": []}

    prober._run_ffprobe.side_effect = media
    first = asyncio.create_task(prober.probe_stream(7, URL))
    second = None
    try:
        await _until(lambda: active == 1 or first.done(), "first probe in media")
        assert active == 1, first.result()
        second = asyncio.create_task(prober.probe_stream(8, URL, stream={**stream, "id": 8}))
        # The second caller is refused on the global limit and parks in its
        # capacity wait; a regression admits it to media instead.
        await _until(lambda: capacity_polls.waiting == 1 or prober._run_ffprobe.await_count > 1,
                     "second probe refused or admitted")
        assert prober._run_ffprobe.await_count == 1
        release.set()
        await _until(first.done, "first probe finished")
        capacity_polls.gate.set()
        await _until(second.done, "second probe admitted after the first released")
        assert [first.result()["probe_status"], second.result()["probe_status"]] == ["success"] * 2
    finally:
        release.set()
        capacity_polls.gate.set()
        await _stop(*(t for t in (first, second) if t is not None))
    assert prober._run_ffprobe.await_count == 2
    assert peak == 1


async def test_round_robin_is_shared_by_single_calls(finite_probe):
    prober, account, _ = finite_probe
    add_spare(account)
    prober.profile_distribution_strategy = "round_robin"
    for _ in range(3):
        assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    assert [call.args[0] for call in prober._run_ffprobe.await_args_list] == [
        URL, URL.replace("/user/password/", "/other/login/"), URL,
    ]


@pytest.mark.parametrize("replacement", ["$1/other/login/$2", "$<host>/other/login/$<tail>"])
async def test_dispatcharr_javascript_backreferences_are_supported(finite_probe, replacement):
    prober, account, _ = finite_probe
    spare = add_spare(account)
    spare.update(search_pattern=r"(?<host>https://[^/]+)/user/password/(?<tail>.*)",
                 replace_pattern=replacement)
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    assert prober._run_ffprobe.await_args.args[0] == URL.replace("/user/password/", "/other/login/")


async def test_capacity_wait_is_cancellable(finite_probe):
    prober, _, _ = finite_probe
    prober.probe_capacity_wait_timeout = 300
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    runner = asyncio.create_task(prober.probe_stream(7, URL))
    await asyncio.sleep(0.01)
    assert not runner.done()
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 1)
    assert not prober._probe_account_connections
    assert not prober._probe_tasks


async def test_five_minute_capacity_deadline_with_virtual_clock(finite_probe, monkeypatch):
    prober, _, _ = finite_probe
    prober.probe_capacity_wait_timeout = 300
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    clock = [0.0]
    real_sleep = asyncio.sleep

    async def advance(seconds):
        clock[0] += seconds
        await real_sleep(0)

    monkeypatch.setattr(prober, "_capacity_now", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", advance)
    result = await prober.probe_stream(7, URL)
    assert result["probe_status"] == "skipped"
    assert clock[0] == 300
    assert prober.client.get_channel_stats.await_count > 1
    prober._run_ffprobe.assert_not_awaited()


@pytest.mark.parametrize("fault", ["no_snapshot", "changed_attribution", "malformed_status"])
async def test_unusable_counts_cannot_authorize_media(finite_probe, fault):
    prober, account, _ = finite_probe
    if fault != "no_snapshot":
        assert (await prober.probe_stream(7, URL))["probe_status"] == "success"
    if fault == "changed_attribution":
        other = deepcopy(account)
        other["id"] = 20
        other["profiles"][0]["id"] = 21
        prober.client.get_m3u_accounts.return_value.append(other)
    if fault == "malformed_status":
        prober.client.get_channel_stats.return_value = {"channels": [{}]}
        prober._probe_status_snapshot = None
    else:
        prober.client.get_channel_stats.side_effect = RuntimeError("unavailable")
    before = prober._run_ffprobe.await_count
    assert (await prober.probe_stream(7, URL))["probe_status"] == "skipped"
    assert prober._run_ffprobe.await_count == before


async def test_two_configured_probes_downshift_to_one_available_slot(finite_probe, capacity_polls):
    prober, _, stream = finite_probe
    prober.probe_capacity_wait_timeout = 300
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}]}
    release, started = asyncio.Event(), asyncio.Event()
    peak = 0

    async def media(*args, **kwargs):
        nonlocal peak
        peak = max(peak, sum(prober._probe_profile_connections.values()))
        started.set()
        await release.wait()
        return {"streams": []}

    prober._run_ffprobe.side_effect = media
    first = asyncio.create_task(prober.probe_stream(7, URL))
    second = None
    try:
        await _until(lambda: started.is_set() or first.done(), "first probe in media")
        assert started.is_set(), first.result()
        second = asyncio.create_task(prober.probe_stream(8, URL, stream={**stream, "id": 8}))
        # One viewer plus the first probe fill the 2-connection profile, so the
        # second probe parks in its capacity wait; a regression admits it.
        await _until(lambda: capacity_polls.waiting == 1 or prober._run_ffprobe.await_count > 1,
                     "second probe refused or admitted")
        assert prober._run_ffprobe.await_count == 1
        release.set()
        await _until(first.done, "first probe finished")
        capacity_polls.gate.set()
        await _until(second.done, "second probe admitted after the first released")
        results = [first.result(), second.result()]
    finally:
        release.set()
        capacity_polls.gate.set()
        await _stop(*(t for t in (first, second) if t is not None))
    assert all(r["probe_status"] == "success" for r in results)
    assert prober._run_ffprobe.await_count == 2
    assert peak == 1


async def test_scan_local_media_ceiling_is_not_held_by_capacity_waiters(finite_probe, capacity_polls):
    prober, account, stream = finite_probe
    prober.probe_capacity_wait_timeout = 300
    other = deepcopy(account)
    other["id"] = 20
    other["profiles"][0]["id"] = 21
    prober.client.get_m3u_accounts.return_value.append(other)
    prober._fetch_all_streams.return_value.append({**stream, "id": 8, "m3u_account": 20})
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    semaphore = asyncio.Semaphore(1)
    first = asyncio.create_task(prober.probe_stream(7, URL, _media_semaphore=semaphore))
    second = None
    try:
        # Bead wmmrm: the first probe is seen parked in its capacity wait
        # (no real sleep), and the second is awaited by loop turns, not 0.3 s.
        await _until(lambda: capacity_polls.waiting == 1 or first.done(), "first probe in its capacity wait")
        assert not first.done(), first.result()
        assert not semaphore.locked()
        second = asyncio.create_task(prober.probe_stream(8, URL, _media_semaphore=semaphore))
        await _until(second.done, "second probe measured while the first waits")
        assert second.result()["probe_status"] == "success"
        assert not first.done()
    finally:
        capacity_polls.gate.set()
        await _stop(*(t for t in (first, second) if t is not None))
    assert not semaphore.locked()


async def test_scan_cancellation_flag_stops_capacity_wait(finite_probe, capacity_polls):
    prober, _, _ = finite_probe
    prober.probe_capacity_wait_timeout = 300
    prober.client.get_channel_stats.return_value = {"channels": [{"m3u_profile_id": 12}] * 2}
    cancelled = False
    runner = asyncio.create_task(prober.probe_stream(7, URL, _cancel_check=lambda: cancelled))
    try:
        await _until(lambda: capacity_polls.waiting == 1 or runner.done(), "probe parked in its capacity wait")
        assert not runner.done(), runner.result()
        cancelled = True
        capacity_polls.gate.set()
        await _until(runner.done, "cancelled probe left its capacity wait")
    finally:
        capacity_polls.gate.set()
        await _stop(runner)
    result = runner.result()
    assert result["probe_status"] == "skipped"
    assert "cancelled" in result["error_message"]
    prober._run_ffprobe.assert_not_awaited()


async def test_unprovable_route_defers_immediately_not_after_five_minutes(finite_probe, capacity_polls):
    prober, _, _ = finite_probe
    prober.probe_capacity_wait_timeout = 300
    prober.client.get_stream.side_effect = None
    prober.client.get_stream.return_value = {"id": 7}  # Missing URL/account is not live-slot contention.
    # Bead wmmrm: "immediately" is checked as never entering a capacity
    # re-poll (a parked re-poll would wait for the gate), not as 0.3 s.
    runner = asyncio.create_task(prober.probe_stream(7, URL))
    try:
        await _until(lambda: runner.done() or capacity_polls.waiting > 0, "probe deferred or parked")
        assert capacity_polls.waiting == 0, "the unprovable route entered a capacity wait"
        assert runner.done()
    finally:
        capacity_polls.gate.set()
        await _stop(runner)
    result = runner.result()
    assert result["probe_status"] == "skipped"
    assert "route" in result["error_message"]
    prober.client.get_stream.assert_awaited_once()
    prober._run_ffprobe.assert_not_awaited()
