"""Black screen scan must bound probe fan-out, like probe_streams_by_ids.

Regression (GH #1074): the scan started one coroutine per stream (2000+ in
production), so probe admission ran for all of them at once and flooded the
20-connection Dispatcharr client with wait_for-wrapped API calls. Mass
cancellation leaked httpx pool slots and every Dispatcharr call in ECM then
failed with PoolTimeout until the container was restarted.

The bound has to cover capacity WAITERS, not only media: a stream inside
probe_stream's shared admission polls get_stream (and the account/status reads)
until a slot frees. These tests run the real StreamProber admission and run
claim; account shape is the recorded Dispatcharr 0.27.2 response
(tests/fixtures/bd_igqcy). No provider traffic: detection is a stub.
"""

import asyncio
from copy import deepcopy

import pytest
import stream_prober
from models import StreamStats
from sqlalchemy.orm import sessionmaker

from tests._virtual_clock import on_virtual_clock
from tests.unit.test_stream_probe_capacity import unlimited_probe  # noqa: F401 - pytest fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

ACCOUNT_IDS = (11, 21, 31, 41)


def _enter(state, kind, account):
    total = state[kind]["total"] = state[kind]["total"] + 1
    per = state[kind]["per"][account] = state[kind]["per"].get(account, 0) + 1
    state[kind]["peak_total"] = max(state[kind]["peak_total"], total)
    state[kind]["peak_per"][account] = max(state[kind]["peak_per"].get(account, 0), per)


def _leave(state, kind, account):
    state[kind]["total"] -= 1
    state[kind]["per"][account] -= 1


def _counter():
    return {"total": 0, "per": {}, "peak_total": 0, "peak_per": {}}


class _YieldingSleepAsyncio:
    """``asyncio`` for stream_prober only, with every sleep reduced to a yield."""

    _sleep = staticmethod(asyncio.sleep)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay, result=None):
        return await self._sleep(0, result)


@pytest.fixture
def scan_env(unlimited_probe, test_engine, monkeypatch):
    """A real prober with four unlimited M3U accounts and instrumented reads.

    ``admissions`` counts streams inside probe_stream (capacity wait + media);
    ``reads`` counts concurrent get_stream status reads against Dispatcharr.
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

    prober.client.get_m3u_accounts.return_value = accounts_for(ACCOUNT_IDS)
    prober.auto_reorder_after_probe = False
    # Production waits for a media slot (default budget > 0); the fixture's 0
    # would turn every busy slot into an immediate skip. Keep the budget real
    # but make the 0.5 s re-poll sleeps yield-only, for stream_prober alone.
    prober.probe_capacity_wait_timeout = 300
    monkeypatch.setattr(stream_prober, "asyncio", _YieldingSleepAsyncio())
    sessions = sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr("tasks.black_screen_scan.get_session", sessions)

    state = {"admissions": _counter(), "reads": _counter(), "detected": {}}
    known = {}

    def load(per_account, account_ids=ACCOUNT_IDS):
        prober.client.get_m3u_accounts.return_value = accounts_for(account_ids)
        streams = [
            {"id": aid * 1000 + n, "name": f"S{aid}-{n}",
             "url": f"https://provider.invalid/{aid}/{n}.ts", "m3u_account": aid}
            for aid in account_ids for n in range(per_account)
        ]
        known.update({s["id"]: s for s in streams})
        prober._fetch_all_streams.return_value = streams
        with sessions() as session:
            session.add_all(
                StreamStats(stream_id=s["id"], stream_name=s["name"], probe_status="success")
                for s in streams
            )
            session.commit()
        return streams

    async def get_stream(stream_id):
        account_id = stream_id // 1000
        _enter(state, "reads", account_id)
        try:
            await asyncio.sleep(0)
            return deepcopy(known[stream_id])
        finally:
            _leave(state, "reads", account_id)

    prober.client.get_stream.side_effect = get_stream

    original_probe_stream = prober.probe_stream

    async def counted_probe_stream(stream_id, *args, **kwargs):
        account_id = stream_id // 1000
        _enter(state, "admissions", account_id)
        try:
            return await original_probe_stream(stream_id, *args, **kwargs)
        finally:
            _leave(state, "admissions", account_id)

    prober.probe_stream = counted_probe_stream

    async def detect(url, *, stream_id, **kwargs):
        await asyncio.sleep(0)
        account_id = stream_id // 1000
        state["detected"][account_id] = state["detected"].get(account_id, 0) + 1
        return False

    prober._detect_black_screen = detect
    return prober, state, load


def _saturate(prober, *account_ids, monkeypatch=None, wait=300):
    """One live upstream channel on each 1-connection account: admission must wait.

    With ``monkeypatch`` the capacity wait runs on the event loop's clock
    (``wait`` seconds, 0.5 s re-polls), so a waiter really holds its slot for a
    full window instead of the yield-only stand-in hiding it. Callers run the
    scan through _timed_on_virtual_clock, so that clock is the virtual one.
    """
    for account in prober.client.get_m3u_accounts.return_value:
        if account["id"] in account_ids:
            account["max_streams"] = account["profiles"][0]["max_streams"] = 1
    prober.client.get_channel_stats.return_value = {
        "channels": [{"m3u_profile_id": aid + 1} for aid in account_ids],
        "count": len(account_ids),
    }
    prober.probe_capacity_wait_timeout = wait
    if monkeypatch is not None:
        monkeypatch.setattr(stream_prober, "asyncio", asyncio)
        # Local caps must not make healthy streams re-poll on the real clock.
        prober.parallel_probing_enabled = True
        prober.max_concurrent_probes = 16


def _scan(prober, max_concurrent=None):
    from tasks.black_screen_scan import BlackScreenScanTask

    task = BlackScreenScanTask()
    task.set_prober(prober)
    if max_concurrent is not None:
        task._max_concurrent_override = max_concurrent
    return task


async def _until(predicate, timeout=10):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


def _assert_released(prober):
    assert prober._probe_run_task is None
    assert prober._probing_in_progress is False
    assert not prober._bulk_probe_tasks
    assert not prober._probe_tasks
    assert not prober._probe_account_connections
    assert not prober._probe_profile_connections


def _orphans(before):
    return {t for t in asyncio.all_tasks() - before if not t.done() and t is not asyncio.current_task()}


@pytest.mark.parametrize("max_concurrent", [None, 10])
async def test_scan_bounds_admissions_and_reads_per_account_and_in_total(scan_env, max_concurrent):
    from tasks.black_screen_scan import SCAN_MAX_IN_FLIGHT

    prober, state, load = scan_env
    streams = load(500)  # 2000 streams over four accounts
    # At most half the overall cap per account, so max_concurrent=10 gives 5.
    per_account = min(max_concurrent or 3, SCAN_MAX_IN_FLIGHT // 2)

    result = await _scan(prober, max_concurrent).execute()

    assert result.success, result.message
    assert result.total_items == result.success_count == len(streams)
    assert state["detected"] == {aid: 500 for aid in ACCOUNT_IDS}
    for kind in ("admissions", "reads"):
        # Before the fix every stream was inside admission at once (peak 2000).
        assert state[kind]["peak_total"] <= SCAN_MAX_IN_FLIGHT, kind
        assert max(state[kind]["peak_per"].values()) <= per_account, kind
    # Accounts still run side by side, not one at a time.
    assert state["admissions"]["peak_total"] > per_account or per_account >= SCAN_MAX_IN_FLIGHT
    assert len(state["admissions"]["peak_per"]) == len(ACCOUNT_IDS)
    _assert_released(prober)


async def test_single_account_library_uses_the_full_concurrency_setting(scan_env):
    """The half-cap only protects other accounts; with one account there are none."""
    from tasks.black_screen_scan import SCAN_MAX_IN_FLIGHT

    prober, state, load = scan_env
    load(500, (11,))

    result = await _scan(prober, max_concurrent=10).execute()

    assert result.success, result.message
    assert result.success_count == 500
    assert state["admissions"]["peak_per"][11] == 10
    assert state["admissions"]["peak_total"] <= SCAN_MAX_IN_FLIGHT
    assert state["reads"]["peak_total"] <= SCAN_MAX_IN_FLIGHT
    _assert_released(prober)


async def test_saturated_account_waiters_are_bounded_and_do_not_starve_others(scan_env):
    prober, state, load = scan_env
    load(50)
    _saturate(prober, 11)
    before = asyncio.all_tasks()
    scan = asyncio.create_task(_scan(prober).execute())

    # Every unsaturated account finishes while account 11 is still waiting.
    await _until(lambda: all(state["detected"].get(aid) == 50 for aid in (21, 31, 41)))
    assert 11 not in state["detected"]
    assert state["admissions"]["per"][11] <= 3
    assert state["admissions"]["peak_per"][11] <= 3

    assert prober.cancel_probe()["status"] == "cancelling"
    result = await asyncio.wait_for(scan, 5)

    assert result.error == "CANCELLED"
    _assert_released(prober)
    assert not _orphans(before)


async def test_task_cancel_stops_remaining_work(scan_env):
    from tasks.black_screen_scan import SCAN_MAX_IN_FLIGHT

    prober, state, load = scan_env
    load(100)
    task = _scan(prober)
    detect = prober._detect_black_screen

    async def detect_then_cancel(*args, **kwargs):
        task._cancel_requested = True
        return await detect(*args, **kwargs)

    prober._detect_black_screen = detect_then_cancel
    before = asyncio.all_tasks()
    result = await asyncio.wait_for(task.execute(), 5)

    assert result.error == "CANCELLED"
    # Each worker finishes at most the stream it already started.
    assert sum(state["detected"].values()) <= SCAN_MAX_IN_FLIGHT
    _assert_released(prober)
    assert not _orphans(before)


async def test_stop_mid_scan_joins_waiting_workers_and_releases_the_claim(scan_env):
    prober, state, load = scan_env
    load(50)
    _saturate(prober, 11)
    before = asyncio.all_tasks()
    scan = asyncio.create_task(_scan(prober).execute())
    await _until(lambda: state["admissions"]["per"].get(11, 0) > 0)

    await asyncio.wait_for(prober.stop(), 5)

    assert scan.done()
    _assert_released(prober)
    assert not _orphans(before)


# Capacity windows (review M1/M2): a saturated waiter holds its overall slot
# for the whole wait, so these run the real waits and 0.5 s re-polls. They run
# on the virtual clock (tests/_virtual_clock.py): elapsed time counts capacity
# windows, not host speed. On the real clock a loaded CI runner stretched a
# correct run past the bound (bead bov0q: 2.55 s and 2.61 s against 2.5 s).


async def _timed_on_virtual_clock(prober, monkeypatch, run):
    """Run ``run()`` on the virtual clock; return (result, elapsed virtual seconds)."""

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(prober, "_capacity_now", loop.time)
        started = loop.time()
        result = await run()
        return result, loop.time() - started

    return await on_virtual_clock(scenario)


async def test_saturated_account_at_max_concurrency_leaves_slots_for_others(scan_env, monkeypatch):
    """max_concurrent=10 equalled the overall cap: one saturated account took every slot."""
    prober, state, load = scan_env
    load(10)
    wait = 3.0
    _saturate(prober, 11, monkeypatch=monkeypatch, wait=wait)

    async def run():
        scan = asyncio.create_task(_scan(prober, max_concurrent=10).execute())
        # Healthy accounts finish well inside the saturated account's first window.
        await _until(lambda: all(state["detected"].get(aid) == 10 for aid in (21, 31, 41)),
                     timeout=wait * 0.7)
        assert state["admissions"]["peak_per"][11] <= 5
        return await asyncio.wait_for(scan, wait * 3)

    result, _ = await _timed_on_virtual_clock(prober, monkeypatch, run)
    assert result.error == "PROBE_DEFERRED"
    assert result.skipped_count == 10
    _assert_released(prober)


async def test_saturated_account_defers_its_remaining_streams_after_one_window(scan_env, monkeypatch):
    """A 1-connection account with a viewer must not hold the run for streams x window."""
    prober, state, load = scan_env
    load(40, (11, 21))
    wait = 1.0
    _saturate(prober, 11, monkeypatch=monkeypatch, wait=wait)

    # Before: 40 streams / 3 workers x 1 s windows, about 14 s.
    result, elapsed = await _timed_on_virtual_clock(
        prober, monkeypatch, lambda: asyncio.wait_for(_scan(prober).execute(), wait * 6))

    assert elapsed < wait * 2.5, elapsed
    assert result.error == "PROBE_DEFERRED"
    assert result.skipped_count == 40  # every stream of the saturated account, deferred
    assert result.success_count == 40
    assert state["detected"] == {21: 40}
    _assert_released(prober)


def _record_admissions(prober):
    """Record each probe_stream call's wait overrides and skip results."""
    calls = []
    inner = prober.probe_stream

    async def recorded(stream_id, *args, **kwargs):
        result = await inner(stream_id, *args, **kwargs)
        calls.append({
            "fast": kwargs.get("_capacity_wait_timeout") == 0 or kwargs.get("_provider_wait_timeout") == 0,
            "skipped": result.get("probe_status") == "skipped",
            "expired": bool(result.get("capacity_wait_expired")),
            "reason": result.get("error_message"),
        })
        return result

    prober.probe_stream = recorded
    return calls


@pytest.mark.parametrize("parallel,max_probes", [(False, 1), (True, 2)])
async def test_local_capacity_limits_never_mark_a_healthy_account_saturated(
    scan_env, monkeypatch, parallel, max_probes,
):
    """Review: a wait that ran out on ECM's own limits skipped whole healthy accounts."""
    prober, state, load = scan_env
    load(15, (11, 21))
    monkeypatch.setattr(stream_prober, "asyncio", asyncio)
    prober.probe_capacity_wait_timeout = 1.0
    prober.parallel_probing_enabled = parallel
    prober.max_concurrent_probes = max_probes
    calls = _record_admissions(prober)
    detect = prober._detect_black_screen

    async def slow_detect(*args, **kwargs):
        await asyncio.sleep(0.3)
        return await detect(*args, **kwargs)

    prober._detect_black_screen = slow_detect
    result, _ = await _timed_on_virtual_clock(
        prober, monkeypatch, lambda: asyncio.wait_for(_scan(prober).execute(), 60))

    # Streams may still run out of their own window on a local limit, but
    # no account is treated as provider-saturated and fast-pathed.
    assert not any(call["fast"] for call in calls)
    assert not any(call["expired"] for call in calls)
    assert result.success_count + result.skipped_count == 30
    assert result.success_count == sum(state["detected"].values())
    _assert_released(prober)


async def test_live_status_read_failure_does_not_mark_an_account_saturated(scan_env, monkeypatch):
    prober, state, load = scan_env
    load(6, (11, 21))
    _saturate(prober, monkeypatch=monkeypatch, wait=0.5)
    prober.client.get_channel_stats.side_effect = RuntimeError("status read failed")
    calls = _record_admissions(prober)

    result, _ = await _timed_on_virtual_clock(
        prober, monkeypatch, lambda: asyncio.wait_for(_scan(prober).execute(), 30))

    assert result.skipped_count == 12
    assert not any(call["fast"] for call in calls)
    assert not any(call["expired"] for call in calls)
    assert all("live status" in call["reason"] for call in calls)
    _assert_released(prober)


async def test_provider_saturated_account_fast_path_still_waits_for_local_capacity(scan_env, monkeypatch):
    """A viewer-saturated account is fast-pathed; its no-wait attempt drops only the provider wait."""
    prober, state, load = scan_env
    load(12, (11, 21))
    wait = 1.0
    _saturate(prober, 11, monkeypatch=monkeypatch, wait=wait)
    calls = _record_admissions(prober)

    result, elapsed = await _timed_on_virtual_clock(
        prober, monkeypatch, lambda: asyncio.wait_for(_scan(prober).execute(), wait * 6))

    assert elapsed < wait * 2.5, elapsed
    assert result.skipped_count == 12 and result.success_count == 12
    account_11 = [c for c in calls if "profile capacity is full" in (c["reason"] or "")]
    assert len(account_11) == 12 and all(c["expired"] for c in account_11)
    assert any(c["fast"] for c in calls)
    # Healthy account 21 was never fast-pathed.
    assert state["detected"] == {21: 12}
    _assert_released(prober)


async def test_several_saturated_accounts_at_default_concurrency_do_not_stall_healthy_ones(
    scan_env, monkeypatch,
):
    """Four saturated accounts x 3 workers exceed the overall cap of 10."""
    prober, state, load = scan_env
    load(10, (11, 21, 31, 41, 51))
    wait = 1.0
    _saturate(prober, 11, 21, 31, 41, monkeypatch=monkeypatch, wait=wait)

    # Before: each saturated account took ceil(10 / 3) = 4 windows in turn.
    result, elapsed = await _timed_on_virtual_clock(
        prober, monkeypatch, lambda: asyncio.wait_for(_scan(prober).execute(), wait * 8))

    assert state["detected"] == {51: 10}
    assert result.skipped_count == 40
    assert elapsed < wait * 3.5, elapsed
    assert state["admissions"]["peak_total"] <= 10
    _assert_released(prober)


async def test_a_denied_address_refusal_reports_fixed_text_and_logs_the_reason(scan_env, caplog):
    """Bead sfmql: the scan report shows fixed text; the host and address stay in the log."""
    from security.ssrf import SSRFError

    prober, _state, load = scan_env
    load(1, (11,))
    reason = "Host 'sfmql-scan.example' resolves to denied address 169.254.169.254"

    async def refused(url, *, stream_id, **kwargs):
        raise SSRFError(reason)

    prober._detect_black_screen = refused

    with caplog.at_level("WARNING", logger="tasks.black_screen_scan"):
        result = await asyncio.wait_for(_scan(prober).execute(), 30)

    [error] = result.details["error_streams"]
    assert error["error"] == stream_prober.SSRF_REFUSAL_OPERATOR_TEXT
    assert reason in caplog.text
    _assert_released(prober)
