"""probe_all_streams and probe_streams_by_ids bound their overall fan-out.

Follow-up to GH #1074 (bead enhancedchannelmanager-0tse9). Both runs allowed
``max_concurrent_probes`` (1-16) streams per M3U account inside probe
admission with no overall cap. A stream inside admission polls Dispatcharr
(get_stream every ~0.5 s, plus the account/status reads), so four accounts at
8 put 32 pollers on the shared 20-connection client. Both runs now share the
Black Screen Scan's overall cap (``PROBE_MAX_IN_FLIGHT``) and per-account
rules, and defer a provider-saturated account after one wait window.

Like test_black_screen_scan_fanout.py, these run the real StreamProber
admission and run claim over the recorded Dispatcharr 0.27.2 account
(tests/fixtures/bd_igqcy). Media is a stub; no provider traffic.
"""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
import stream_prober

from tests.unit.test_black_screen_scan_fanout import (
    _YieldingSleepAsyncio,
    _counter,
    _enter,
    _leave,
    _orphans,
    _until,
)
from tests.unit.test_stream_probe_capacity import unlimited_probe  # noqa: F401 - pytest fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

ACCOUNT_IDS = (11, 21, 31, 41)


@pytest.fixture
def run_env(unlimited_probe, monkeypatch):
    """A real prober over four unlimited M3U accounts, with instrumented reads.

    ``admissions`` counts streams inside probe_stream (capacity wait + media),
    ``requests`` counts concurrent Dispatcharr reads made by admission
    (get_stream, get_m3u_accounts, get_channel_stats), ``media`` counts
    admitted measurements. Streams of one account get consecutive channel
    numbers, so a strict channel-order scheduler would run accounts in turn.
    """
    prober, account, _ = unlimited_probe

    def accounts_for(ids):
        rows = []
        for aid in ids:
            row = deepcopy(account)
            row["id"] = aid
            row["profiles"][0]["id"] = aid + 1
            rows.append(row)
        return rows

    prober.auto_reorder_after_probe = False
    prober.skip_recently_probed_hours = 0
    prober.refresh_m3us_before_probe = False
    prober.parallel_probing_enabled = True
    prober.probe_capacity_wait_timeout = 300
    monkeypatch.setattr(stream_prober, "asyncio", _YieldingSleepAsyncio())

    state = {"admissions": _counter(), "requests": _counter(), "media": _counter(),
             "measured": {}, "calls": []}
    known = {}

    def load(per_account, account_ids=ACCOUNT_IDS):
        """``per_account`` streams on each account, or a {account: count} map."""
        counts = per_account if isinstance(per_account, dict) else dict.fromkeys(account_ids, per_account)
        prober.client.get_m3u_accounts.return_value = accounts_for(counts)
        streams = [
            {"id": aid * 1000 + n, "name": f"S{aid}-{n}",
             "url": f"https://provider.invalid/{aid}/{n}.ts", "m3u_account": aid}
            for aid, count in counts.items() for n in range(count)
        ]
        known.update({s["id"]: s for s in streams})
        prober._fetch_all_streams.return_value = streams
        ids = {s["id"] for s in streams}
        prober._resolve_channel_group_ids = AsyncMock(return_value=None)
        prober._fetch_channel_stream_ids = AsyncMock(return_value=(
            ids,
            {s["id"]: [f"Channel {s['id']}"] for s in streams},
            {s["id"]: index + 1 for index, s in enumerate(streams)},
        ))
        return streams

    def counted(name, inner):
        async def call(*args, **kwargs):
            _enter(state, "requests", name)
            try:
                await asyncio.sleep(0)
                return await inner(*args, **kwargs)
            finally:
                _leave(state, "requests", name)
        return call

    async def get_stream(stream_id):
        return deepcopy(known[stream_id])

    accounts_reply = prober.client.get_m3u_accounts
    status_reply = prober.client.get_channel_stats

    async def get_m3u_accounts():
        return deepcopy(accounts_reply.return_value)

    async def get_channel_stats():
        return deepcopy(status_reply.return_value)

    prober.client.get_stream.side_effect = counted("get_stream", get_stream)
    prober.client.get_m3u_accounts.side_effect = counted("get_m3u_accounts", get_m3u_accounts)
    prober.client.get_channel_stats.side_effect = counted("get_channel_stats", get_channel_stats)

    original_probe_stream = prober.probe_stream

    async def counted_probe_stream(stream_id, *args, **kwargs):
        account_id = stream_id // 1000
        _enter(state, "admissions", account_id)
        try:
            result = await original_probe_stream(stream_id, *args, **kwargs)
        finally:
            _leave(state, "admissions", account_id)
        state["calls"].append({
            "account": account_id,
            "fast": kwargs.get("_provider_wait_timeout") == 0,
            "skipped": result.get("probe_status") == "skipped",
            "expired": bool(result.get("capacity_wait_expired")),
            "reason": result.get("error_message"),
        })
        return result

    prober.probe_stream = counted_probe_stream

    async def ffprobe(url, **kwargs):
        account_id = int(url.split("/")[3])
        _enter(state, "media", account_id)
        try:
            for _ in range(5):
                await asyncio.sleep(0)
        finally:
            _leave(state, "media", account_id)
        state["measured"][account_id] = state["measured"].get(account_id, 0) + 1
        return {"streams": []}

    prober._run_ffprobe.side_effect = ffprobe
    return prober, state, load


def _saturate(prober, *account_ids, monkeypatch, wait):
    """A live viewer on each 1-connection account, and ``wait``-second capacity waits.

    The waits run on the clock of the caller's event loop: the real clock,
    unless the caller runs its scenario through _on_virtual_clock.
    """
    for account in prober.client.get_m3u_accounts.return_value:
        if account["id"] in account_ids:
            account["max_streams"] = account["profiles"][0]["max_streams"] = 1
    prober.client.get_channel_stats.return_value = {
        "channels": [{"m3u_profile_id": aid + 1} for aid in account_ids],
        "count": len(account_ids),
    }
    prober.probe_capacity_wait_timeout = wait
    monkeypatch.setattr(stream_prober, "asyncio", asyncio)


def _probe_all(prober):
    return prober.probe_all_streams(skip_m3u_refresh=True, allow_reorder_after_probe=False)


def _probe_bulk(prober, streams):
    return prober.probe_streams_by_ids([s["id"] for s in streams], allow_reorder_after_probe=False)


def _run(prober, streams, kind):
    return _probe_all(prober) if kind == "all" else _probe_bulk(prober, streams)


def _successes(prober):
    return prober.get_probe_progress()["success_count"]


def _assert_released(prober):
    assert prober._probe_run_task is None
    assert prober._probing_in_progress is False
    assert not prober._bulk_probe_tasks
    assert not prober._probe_tasks
    assert not prober._probe_account_connections
    assert not prober._probe_profile_connections


RUNS = ["all", "bulk"]


@pytest.mark.parametrize("kind", RUNS)
@pytest.mark.parametrize("max_probes", [8, 16])
async def test_run_bounds_admissions_and_requests_overall_and_per_account(run_env, kind, max_probes):
    """4 accounts x max_concurrent_probes waiters (32 or 64) exceeded the 20-connection pool."""
    prober, state, load = run_env
    prober.max_concurrent_probes = max_probes
    streams = load(40)
    cap = stream_prober.PROBE_MAX_IN_FLIGHT
    per_account = min(max_probes, cap // 2)

    result = await asyncio.wait_for(_run(prober, streams, kind), 30)

    assert result["status"] == "completed", result
    assert _successes(prober) == len(streams)
    assert state["measured"] == {aid: 40 for aid in ACCOUNT_IDS}
    # Before the fix: peak admissions 4 x max_probes.
    assert state["admissions"]["peak_total"] <= cap
    assert state["requests"]["peak_total"] <= cap
    assert max(state["admissions"]["peak_per"].values()) <= per_account
    # The cap is used, not undershot: all four accounts ran side by side.
    assert state["admissions"]["peak_total"] == cap
    assert len(state["admissions"]["peak_per"]) == len(ACCOUNT_IDS)
    # Media concurrency still reaches the global setting when it fits the cap.
    assert state["media"]["peak_total"] <= min(max_probes, cap)
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
async def test_every_account_progresses_while_others_still_have_work(run_env, kind):
    """Clustered channel numbers must not run accounts one after another."""
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    streams = load(60)
    first_done = {}
    inner = prober._run_ffprobe.side_effect

    async def ffprobe(url, **kwargs):
        result = await inner(url, **kwargs)
        if not first_done and any(n == 60 for n in state["measured"].values()):
            first_done.update(state["measured"])
        return result

    prober._run_ffprobe.side_effect = ffprobe

    result = await asyncio.wait_for(_run(prober, streams, kind), 30)

    assert result["status"] == "completed", result
    # When the first account finished, every other account had made progress.
    assert set(first_done) == set(ACCOUNT_IDS), first_done
    assert min(first_done.values()) >= 10, first_done
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
@pytest.mark.parametrize("max_probes,expected", [(8, 8), (16, None)])
async def test_single_account_library_uses_full_concurrency_up_to_the_cap(run_env, kind, max_probes, expected):
    prober, state, load = run_env
    prober.max_concurrent_probes = max_probes
    streams = load(80, (11,))
    cap = stream_prober.PROBE_MAX_IN_FLIGHT

    result = await asyncio.wait_for(_run(prober, streams, kind), 30)

    assert result["status"] == "completed", result
    assert state["admissions"]["peak_per"][11] == (expected or cap)
    assert state["requests"]["peak_total"] <= cap
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
async def test_lopsided_library_keeps_full_concurrency_after_small_accounts_finish(run_env, kind):
    """The half-cap must not throttle the last account left with work."""
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    # Two tiny accounts and one large one: three accounts, so the half-cap
    # (5) applies at the start, but the large account ends up alone.
    streams = load({11: 2, 21: 2, 31: 80})

    result = await asyncio.wait_for(_run(prober, streams, kind), 30)

    assert result["status"] == "completed", result
    assert state["measured"][31] == 80
    assert state["admissions"]["peak_per"][31] == 8
    assert state["admissions"]["peak_total"] <= stream_prober.PROBE_MAX_IN_FLIGHT
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
async def test_cancel_mid_run_releases_the_claim_and_leaves_no_workers(run_env, kind):
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    streams = load(50)
    before = asyncio.all_tasks()
    runner = asyncio.create_task(_run(prober, streams, kind))
    await _until(lambda: sum(state["measured"].values()) >= 20)

    assert prober.cancel_probe()["status"] == "cancelling"
    result = await asyncio.wait_for(runner, 5)

    assert result["status"] == "cancelled"
    assert sum(state["measured"].values()) < len(streams)
    _assert_released(prober)
    assert not _orphans(before)


@pytest.mark.parametrize("kind", RUNS)
async def test_task_cancellation_mid_run_joins_workers(run_env, kind):
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    streams = load(50)

    async def hung_media(url, **kwargs):
        await asyncio.Event().wait()

    prober._run_ffprobe.side_effect = hung_media
    before = asyncio.all_tasks()
    runner = asyncio.create_task(_run(prober, streams, kind))
    # Admitted media hangs, so the rest of the overall slots fill with waiters.
    await _until(lambda: state["admissions"]["total"] == stream_prober.PROBE_MAX_IN_FLIGHT)

    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)

    _assert_released(prober)
    assert not _orphans(before)


# Capacity windows: a saturated waiter holds its slot for a window.


@pytest.mark.parametrize("kind", RUNS)
async def test_two_saturated_accounts_do_not_stall_healthy_accounts(run_env, monkeypatch, kind):
    """Two saturated accounts at the half-cap hold every overall slot; defer them after one window."""
    prober, state, load = run_env
    prober.max_concurrent_probes = 16
    monkeypatch.setattr(stream_prober, "RAMP_INITIAL_LIMIT", 4)
    streams = load(20)
    wait = 1.0
    _saturate(prober, 11, 21, monkeypatch=monkeypatch, wait=wait)

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(prober, "_capacity_now", loop.time)
        started = loop.time()
        result = await asyncio.wait_for(_run(prober, streams, kind), wait * 10)
        return result, loop.time() - started

    # Runs on a virtual clock, so elapsed counts capacity windows, not host
    # speed: a loaded host stretched the real-clock run past the bound.
    result, elapsed = await _on_virtual_clock(scenario)

    # Before: 20 streams / 5 workers = 4 windows per saturated account.
    assert elapsed < wait * 2.5, elapsed
    assert result["status"] == "deferred", result
    assert state["measured"] == {31: 20, 41: 20}
    assert prober.get_probe_progress()["skipped_count"] == 40
    assert state["admissions"]["peak_total"] <= stream_prober.PROBE_MAX_IN_FLIGHT
    assert any(call["fast"] for call in state["calls"])
    assert not any(call["fast"] for call in state["calls"] if call["account"] in (31, 41))
    _assert_released(prober)


async def test_ramp_wait_expiry_never_marks_an_account_saturated(run_env, monkeypatch):
    """Ramp and backoff are ECM pacing: their refusals are provider-scoped but not viewers."""
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    load(12, (11,))
    monkeypatch.setattr(stream_prober, "asyncio", asyncio)
    prober.probe_capacity_wait_timeout = 0.3
    inner = prober._run_ffprobe.side_effect

    async def slow_ffprobe(url, **kwargs):
        await asyncio.sleep(0.5)
        return await inner(url, **kwargs)

    prober._run_ffprobe.side_effect = slow_ffprobe

    await asyncio.wait_for(_probe_all(prober), 30)

    ramp = [c for c in state["calls"] if c["reason"] == stream_prober.PROBE_RAMP_FULL_REASON]
    assert ramp and all(c["expired"] for c in ramp)  # waits did run out on the ramp
    assert not any(call["fast"] for call in state["calls"])
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
async def test_backoff_wait_expiry_never_marks_an_account_saturated(run_env, monkeypatch, kind):
    """Overload backoff is ECM pacing too (review L3)."""
    prober, state, load = run_env
    streams = load(6, (11,))
    monkeypatch.setattr(stream_prober, "asyncio", asyncio)
    prober.probe_capacity_wait_timeout = 0.3
    # The account stays in its overload hold for the whole run.
    monkeypatch.setattr(prober, "_is_account_held", lambda account_id: True)

    await asyncio.wait_for(_run(prober, streams, kind), 30)

    backoff = [c for c in state["calls"] if c["reason"] == stream_prober.PROBE_BACKOFF_REASON]
    assert len(backoff) == 6 and all(c["expired"] for c in backoff)
    assert not any(call["fast"] for call in state["calls"])
    _assert_released(prober)


class _VirtualClockLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock moves only when no task can run.

    When every task is waiting, time jumps straight to the next timer instead
    of passing in real time. Deadlines, ``asyncio.sleep`` and
    ``asyncio.timeout`` all read this one clock, so how long the host takes to
    run each step (a loaded runner, a descheduled process) cannot move a
    capacity window relative to the work done inside it (bead za6ta).
    """

    def __init__(self):
        super().__init__()
        self._virtual_now = 0.0
        select = self._selector.select

        def virtual_select(timeout=None):
            events = select(0)
            if not events and timeout:
                self._virtual_now += timeout  # idle: jump to the next timer
            elif not events and timeout is None:
                events = select(0.01)  # no timer at all: wait for real I/O
            return events

        self._selector.select = virtual_select

    def time(self):
        return self._virtual_now


async def _on_virtual_clock(scenario):
    """Run ``scenario()`` on a _VirtualClockLoop, in a worker thread."""
    return await asyncio.to_thread(asyncio.run, scenario(), loop_factory=_VirtualClockLoop)


async def test_marked_account_is_not_deferred_by_ramp_after_the_viewer_leaves(run_env, monkeypatch):
    """Review M1: the fast path drops the provider wait, never ECM's own pacing wait.

    A viewer holds the 1-connection account for the first window, marking it.
    The viewer then leaves; the remaining streams are refused by the probe
    ramp (starting at RAMP_INITIAL_LIMIT) while they take turns, and must wait
    for it instead of being deferred at their first ramp refusal.

    Runs on a virtual clock: on the real clock a stall longer than the 0.5 s
    window cut first-window waits short as "could not be verified", which
    never marks the account, so more streams ran before the mark (za6ta).
    """
    prober, state, load = run_env
    prober.max_concurrent_probes = 8
    load(20, (11,))
    _saturate(prober, 11, monkeypatch=monkeypatch, wait=0.5)
    record = prober.probe_stream

    async def leave_after_first_expiry(stream_id, *args, **kwargs):
        result = await record(stream_id, *args, **kwargs)
        if result.get("capacity_wait_expired") and prober.client.get_channel_stats.return_value["count"]:
            prober.client.get_channel_stats.return_value = {"channels": [], "count": 0}
            prober.probe_capacity_wait_timeout = 30  # the viewer is gone; normal waits
        return result

    prober.probe_stream = leave_after_first_expiry

    async def scenario():
        monkeypatch.setattr(prober, "_capacity_now", asyncio.get_running_loop().time)
        return await asyncio.wait_for(_probe_all(prober), 60)

    result = await _on_virtual_clock(scenario)

    first_window = [c for c in state["calls"] if not c["fast"]]
    fast = [c for c in state["calls"] if c["fast"]]
    # Exactly the first window's waiters ran before the mark: each ran out on
    # the viewer, and every stream started after it took the fast path.
    assert len(first_window) == prober.max_concurrent_probes, state["calls"]
    assert all(c["expired"] and "profile capacity is full" in c["reason"] for c in first_window)
    assert len(fast) == 20 - prober.max_concurrent_probes, "the account was not marked saturated"
    # Before the fix most of these were deferred with the ramp reason.
    assert not any(c["skipped"] for c in fast), [c["reason"] for c in fast if c["skipped"]]
    skipped = sum(c["skipped"] for c in state["calls"])
    assert state["measured"][11] == 20 - skipped
    assert result["status"] == "deferred"  # the streams waited out under the viewer
    _assert_released(prober)


@pytest.mark.parametrize("kind", RUNS)
async def test_status_read_failure_never_marks_an_account_saturated(run_env, monkeypatch, kind):
    prober, state, load = run_env
    streams = load(6, (11, 21))
    _saturate(prober, monkeypatch=monkeypatch, wait=0.5)
    prober.client.get_channel_stats.side_effect = RuntimeError("status read failed")

    await asyncio.wait_for(_run(prober, streams, kind), 30)

    assert prober.get_probe_progress()["skipped_count"] == 12
    assert not any(call["fast"] or call["expired"] for call in state["calls"])
    _assert_released(prober)


# L1 (52lid review): ECM-local refusals happen before the account and
# live-status reads. Each attempt's stream refresh (get_stream) stays first:
# it is part of a waiter's identity check, outside the admission lock.


def _account_and_status_reads(prober):
    return prober.client.get_m3u_accounts.await_count + prober.client.get_channel_stats.await_count


async def test_full_media_semaphore_refuses_without_account_or_status_reads(unlimited_probe):
    prober, _, stream = unlimited_probe
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()

    result = await prober.probe_stream(7, stream["url"], "Test", stream=stream, _media_semaphore=semaphore)

    assert result["probe_status"] == "skipped"
    assert "media concurrency capacity is full" in result["error_message"]
    assert prober.client.get_stream.await_count == 1
    assert _account_and_status_reads(prober) == 0


async def test_full_global_probe_capacity_refuses_without_account_or_status_reads(unlimited_probe):
    prober, _, stream = unlimited_probe
    prober._probe_account_connections[99] = prober.max_concurrent_probes

    result = await prober.probe_stream(7, stream["url"], "Test", stream=stream)

    assert result["probe_status"] == "skipped"
    assert "global probe capacity is full" in result["error_message"]
    assert prober.client.get_stream.await_count == 1
    assert _account_and_status_reads(prober) == 0
    prober._probe_account_connections.clear()


async def test_capacity_filled_during_the_stream_read_skips_account_and_status_reads(unlimited_probe):
    prober, _, stream = unlimited_probe
    fetch = prober.client.get_stream.side_effect

    async def fill_while_reading(stream_id):
        prober._probe_account_connections[99] = prober.max_concurrent_probes
        return await fetch(stream_id)

    prober.client.get_stream.side_effect = fill_while_reading

    result = await prober.probe_stream(7, stream["url"], "Test", stream=stream)

    assert "global probe capacity is full" in result["error_message"]
    assert prober.client.get_stream.await_count == 1
    assert prober.client.get_m3u_accounts.await_count == 0
    assert prober.client.get_channel_stats.await_count == 0
    prober._probe_account_connections.clear()


async def test_local_refusal_still_waits_and_then_admits(unlimited_probe, monkeypatch):
    """The early local check refuses one attempt; it does not end the wait."""
    prober, _, stream = unlimited_probe
    prober.probe_capacity_wait_timeout = 5
    monkeypatch.setattr(stream_prober, "asyncio", _YieldingSleepAsyncio())
    prober._probe_account_connections[99] = prober.max_concurrent_probes
    attempts = 0
    inner_now = prober._capacity_now

    def now():
        nonlocal attempts
        attempts += 1
        if attempts == 6:
            prober._probe_account_connections.clear()
        return inner_now()

    prober._capacity_now = now

    result = await prober.probe_stream(7, stream["url"], "Test", stream=stream)

    assert result["probe_status"] == "success", result
    assert not prober._probe_account_connections
