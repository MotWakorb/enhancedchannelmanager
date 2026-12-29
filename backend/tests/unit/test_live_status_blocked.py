"""A blocked Dispatcharr live status page stops a probe run once, not per stream.

Bead enhancedchannelmanager-f2pw9. Field debug bundle (ECM 0.18.2-0203): the
operator's Dispatcharr URL sits behind an authentication gateway that passes
/api/* but answers every ``GET /proxy/ts/status`` with ``302 Found`` to
``/auth/resource/<uuid>?redirect=...`` (and, on the internal URL earlier, 401).
Probe admission needs that page to verify provider capacity, so every stream
waited out the whole capacity wait (300 s) before being skipped, and the run
was later reported "Task completed successfully".

The fake Dispatcharr below is the real ``DispatcharrClient`` over an
``httpx.MockTransport``: the 302/401 reach ``get_channel_stats`` exactly as
they do in the field, through ``_request`` and ``raise_for_status``. Capacity
waits run on a virtual clock (``_on_virtual_clock``), so "promptly" is counted
in capacity-wait seconds and read attempts, never in host wall-clock time.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from dispatcharr_client import (
    DispatcharrClient,
    DispatcharrSettings,
    classify_live_status_failure,
)
from task_scheduler import TaskOutcome, task_outcome

from tests._virtual_clock import on_virtual_clock as _on_virtual_clock
from tests.unit.test_stream_probe_capacity import (
    unlimited_probe as unlimited_probe,  # noqa: PLC0414 - pytest fixture re-export
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]

DISPATCHARR = "https://dispatcharr.example.invalid"
# The shape the field gateway sent: an auth resource with an opaque id and the
# original URL carried back in the query string.
LOGIN_LOCATION = (
    "https://dispatcharr.example.invalid/auth/resource/"
    "dde05db4-9bea-487f-82e9-9df2b5593695"
    "?redirect=https%3A%2F%2Fdispatcharr.example.invalid%2Fproxy%2Fts%2Fstatus"
)
WAIT = 300


def _fake_dispatcharr(status_response):
    """A real DispatcharrClient whose live status page answers ``status_response``."""
    calls = {"status": 0}

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/proxy/ts/status":
            calls["status"] += 1
            return status_response()
        raise AssertionError(request.url.path)

    client = DispatcharrClient(
        DispatcharrSettings(url=DISPATCHARR, auth_method="api_key", api_key="synthetic-f2pw9-key")
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    return client, calls


def _login_redirect():
    return httpx.Response(302, headers={"Location": LOGIN_LOCATION})


def _other_redirect():
    return httpx.Response(301, headers={"Location": "https://elsewhere.example.invalid/"})


def _status(code):
    return lambda: httpx.Response(code, json={"detail": "nope"})


async def _status_error(make_response):
    client, _ = _fake_dispatcharr(make_response)
    try:
        await client.get_channel_stats()
    except Exception as exc:  # noqa: BLE001 - the test inspects whatever the client raised
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError("get_channel_stats did not raise")


# --- Classification -------------------------------------------------------


@pytest.mark.parametrize(
    ("make_response", "kind", "words"),
    [
        (_login_redirect, "login_redirect", "redirected ECM to a login page"),
        (_other_redirect, "redirect", "redirected ECM to a different address"),
        (_status(401), "unauthorized", "rejected ECM's login"),
        (_status(403), "forbidden", "refused ECM's access"),
        (_status(404), "not_found", "has no live status page"),
    ],
)
async def test_redirect_and_auth_refusals_are_permanent(make_response, kind, words):
    blocked = classify_live_status_failure(await _status_error(make_response))
    assert blocked is not None
    assert blocked.kind == kind
    assert words in blocked.detail
    assert "/proxy/ts/status" in blocked.detail


async def test_permanent_detail_never_echoes_the_redirect_target():
    blocked = classify_live_status_failure(await _status_error(_login_redirect))
    for leaked in ("auth/resource", "dde05db4", "redirect=", "%2F", "example.invalid"):
        assert leaked not in blocked.detail


@pytest.mark.parametrize("code", [500, 502, 503])
async def test_server_errors_are_transient(code):
    assert classify_live_status_failure(await _status_error(_status(code))) is None


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("refused"),
        TimeoutError(),
        httpx.HTTPStatusError(
            "Client error '429 Too Many Requests'",
            request=httpx.Request("GET", f"{DISPATCHARR}/proxy/ts/status"),
            response=httpx.Response(429),
        ),
    ],
)
async def test_timeouts_connection_errors_and_rate_limits_are_transient(exc):
    assert classify_live_status_failure(exc) is None


# --- Probe admission ------------------------------------------------------


@pytest.fixture
def blocked_probe(unlimited_probe):
    """A finite account, so admission must read live status before any media."""
    prober, account, stream = unlimited_probe
    account["max_streams"] = account["profiles"][0]["max_streams"] = 2
    prober.probe_capacity_wait_timeout = WAIT
    prober.max_concurrent_probes = 1
    prober.parallel_probing_enabled = True
    prober.skip_recently_probed_hours = 0
    prober.refresh_m3us_before_probe = False
    prober.auto_reorder_after_probe = False
    return prober, account, stream


def _wire_status(prober, make_response):
    """Route the prober's live status reads through the fake Dispatcharr."""
    holder = {}

    async def get_channel_stats():
        if "client" not in holder:
            holder["client"], holder["calls"] = _fake_dispatcharr(make_response)
        return await holder["client"].get_channel_stats()

    prober.client.get_channel_stats.side_effect = get_channel_stats
    prober.client.get_channel_stats.return_value = None
    return holder


def _streams(prober, stream, count):
    rows = [{**stream, "id": 100 + n, "name": f"Stream {n}"} for n in range(count)]
    prober._fetch_all_streams.return_value = rows
    prober._resolve_channel_group_ids = AsyncMock(return_value=None)
    prober._fetch_channel_stream_ids = AsyncMock(
        return_value=({r["id"] for r in rows}, {r["id"]: ["Channel"] for r in rows},
                      {r["id"]: n for n, r in enumerate(rows, start=1)})
    )
    return rows


async def _timed(prober, run):
    async def scenario():
        loop = asyncio.get_running_loop()
        prober._capacity_now = loop.time
        started = loop.time()
        result = await asyncio.wait_for(run(), WAIT * 10)
        return result, loop.time() - started

    return await _on_virtual_clock(scenario)


@pytest.mark.parametrize("make_response", [_login_redirect, _status(401)])
async def test_single_probe_stops_at_first_permanent_read(blocked_probe, make_response):
    prober, _, stream = blocked_probe
    holder = _wire_status(prober, make_response)

    result, elapsed = await _timed(prober, lambda: prober.probe_stream(7, stream["url"], stream=stream))

    assert result["probe_status"] == "skipped"
    assert result["error_message"].startswith("Stream probing stopped: ")
    assert holder["calls"]["status"] == 1
    assert elapsed < 1, elapsed
    prober._run_ffprobe.assert_not_awaited()


async def test_transient_live_status_failure_keeps_the_bounded_wait(blocked_probe):
    prober, _, stream = blocked_probe
    holder = _wire_status(prober, _status(503))

    result, elapsed = await _timed(prober, lambda: prober.probe_stream(7, stream["url"], stream=stream))

    assert result["probe_status"] == "skipped"
    assert not result["error_message"].startswith("Stream probing stopped")
    assert "live status" in result["error_message"]
    # Retried for the whole wait, about one read every half second.
    assert WAIT <= elapsed < WAIT + 5, elapsed
    assert holder["calls"]["status"] > 100
    prober._run_ffprobe.assert_not_awaited()


@pytest.mark.parametrize("make_response", [_login_redirect, _status(401)])
async def test_probe_all_stops_once_and_accounts_for_every_stream(blocked_probe, make_response):
    prober, _, stream = blocked_probe
    _streams(prober, stream, 5)
    holder = _wire_status(prober, make_response)

    result, elapsed = await _timed(
        prober, lambda: prober.probe_all_streams(skip_m3u_refresh=True, allow_reorder_after_probe=False)
    )

    assert result["status"] == "failed"
    assert result["error"].startswith("Stream probing stopped: ")
    # One read stopped the whole run: no per-stream wait, no per-stream read.
    assert holder["calls"]["status"] == 1
    assert elapsed < 1, elapsed
    progress = prober.get_probe_progress()
    assert (progress["total"], progress["success_count"], progress["failed_count"],
            progress["skipped_count"]) == (5, 0, 0, 5)
    reasons = {row["reason"] for row in prober.get_probe_results()["skipped_streams"]}
    assert reasons == {result["error"]}
    assert prober._probe_history[0]["status"] == "failed"
    assert prober._probe_history[0]["error"] == result["error"]
    prober._run_ffprobe.assert_not_awaited()
    assert not prober._probe_account_connections


async def test_bulk_probe_stops_once_and_accounts_for_every_stream(blocked_probe):
    prober, _, stream = blocked_probe
    rows = _streams(prober, stream, 5)
    holder = _wire_status(prober, _login_redirect)

    result, elapsed = await _timed(
        prober,
        lambda: prober.probe_streams_by_ids([r["id"] for r in rows], allow_reorder_after_probe=False),
    )

    assert result["status"] == "failed"
    assert holder["calls"]["status"] == 1
    assert elapsed < 1, elapsed
    progress = prober.get_probe_progress()
    assert (progress["total"], progress["success_count"], progress["failed_count"],
            progress["skipped_count"]) == (5, 0, 0, 5)


async def test_probe_all_transient_failure_still_defers_after_the_wait(blocked_probe):
    prober, _, stream = blocked_probe
    _streams(prober, stream, 2)
    _wire_status(prober, _status(503))

    result, elapsed = await _timed(
        prober, lambda: prober.probe_all_streams(skip_m3u_refresh=True, allow_reorder_after_probe=False)
    )

    assert result["status"] == "deferred"
    assert elapsed >= WAIT, elapsed


# --- Task reports ---------------------------------------------------------


async def test_scheduled_probe_reports_failure_with_the_reason(blocked_probe):
    from tasks.stream_probe import StreamProbeTask

    prober, _, stream = blocked_probe
    _streams(prober, stream, 5)
    _wire_status(prober, _login_redirect)
    task = StreamProbeTask()
    task.set_prober(prober)

    result, _ = await _timed(prober, task.execute)

    assert result.success is False
    assert task_outcome(result) is TaskOutcome.ERROR
    assert "redirected ECM to a login page" in result.error
    assert "5 stream(s): 0 ok, 0 failed, 5 skipped" in result.message
    assert (result.total_items, result.success_count, result.failed_count,
            result.skipped_count) == (5, 0, 0, 5)


def _stub_prober(status, *, total, ok=0, failed=0, skipped=0, error=None):
    """The probe-run envelope a task reads after ``probe_all_streams`` returns."""
    prober = SimpleNamespace(
        _probing_in_progress=False, probe_timeout=15, max_concurrent_probes=3,
        _probe_progress_total=total, _probe_progress_current=ok + failed + skipped,
        _probe_progress_status=status, _probe_progress_current_stream="",
        _probe_progress_success_count=ok, _probe_progress_failed_count=failed,
        _probe_progress_skipped_count=skipped, _probe_progress_black_screen_count=0,
        _probe_progress_low_fps_count=0, _probe_progress_low_bitrate_count=0,
        _probe_success_streams=[], _probe_failed_streams=[],
        _failure_breakdown=lambda: [], refresh_m3us_before_probe=False,
        cancel_probe=lambda: None,
    )
    envelope = {"status": status, "probed": ok + failed + skipped}
    if error:
        envelope["error"] = error
    prober.probe_all_streams = AsyncMock(return_value=envelope)
    return prober


async def test_run_cancelled_from_the_probe_page_is_not_reported_as_success():
    """The field run: cancelled from the UI after 636 of 1261 streams were skipped."""
    from tasks.stream_probe import StreamProbeTask

    task = StreamProbeTask()
    task.set_prober(_stub_prober("cancelled", total=1261, skipped=636))

    result = await task.execute()

    assert task_outcome(result) is TaskOutcome.CANCELLED
    assert "1261 stream(s): 0 ok, 0 failed, 636 skipped, 625 not started" in result.message


async def test_failed_stream_reprobe_reports_the_stop(test_session):
    from unittest.mock import patch

    from models import StreamStats
    from tasks.failed_stream_reprobe import FailedStreamReprobeTask

    test_session.add(StreamStats(stream_id=10, stream_name="s10", probe_status="failed"))
    test_session.commit()
    reason = "Stream probing stopped: Dispatcharr's live status page said no."
    task = FailedStreamReprobeTask()
    task.set_prober(_stub_prober("failed", total=1, skipped=1, error=reason))

    with patch("tasks.failed_stream_reprobe.get_session", return_value=test_session):
        result = await task.execute()

    assert task_outcome(result) is TaskOutcome.ERROR
    assert result.error == reason
    assert "1 stream(s): 0 ok, 0 failed, 1 skipped" in result.message


async def test_failed_stream_reprobe_cancelled_from_the_probe_page(test_session):
    from unittest.mock import patch

    from models import StreamStats
    from tasks.failed_stream_reprobe import FailedStreamReprobeTask

    test_session.add(StreamStats(stream_id=10, stream_name="s10", probe_status="failed"))
    test_session.commit()
    task = FailedStreamReprobeTask()
    task.set_prober(_stub_prober("cancelled", total=1))

    with patch("tasks.failed_stream_reprobe.get_session", return_value=test_session):
        result = await task.execute()

    assert task_outcome(result) is TaskOutcome.CANCELLED
