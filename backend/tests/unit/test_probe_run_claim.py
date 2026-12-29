"""Task-engine probe holders on dev's shared admission/cancel model.

Black Screen Scan and Playback Probe claim the prober's run ownership the
same way probe_all_streams does, and run each stream through the shared
probe_stream admission as a cancellable child (enhancedchannelmanager-0m06f.6.5).

Account shape: recorded Dispatcharr 0.27.2 response (tests/fixtures/bd_igqcy).
Media is a disposable Python child process; no provider traffic.
"""

import asyncio
import os
import sys

import pytest

from tests.unit.test_stream_probe_capacity import (  # noqa: F401 - pytest fixtures
    URL,
    capacity_probe,
    unlimited_probe,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("vlc_stream_user_agent")]


async def _sleeping_media(record):
    """A media operation that owns a real child process until it is reaped."""

    async def operation(stream_id, url, stream):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)",
        )
        record["process"] = process
        record["url"] = url
        record["started"].set()
        try:
            await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
            await asyncio.shield(process.wait())
        return {"stream_id": stream_id, "probe_status": "success"}

    return operation


def _record():
    return {"started": asyncio.Event()}


def _assert_reaped(process):
    assert process.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


class TestClaim:
    async def test_claim_is_refused_while_another_holder_owns_the_run(self, unlimited_probe):
        prober, _, _ = unlimited_probe
        owner = prober.claim_probe_run("Playback Probe")
        assert owner is asyncio.current_task()

        async def second():
            return prober.claim_probe_run("Black Screen Scan")

        assert await asyncio.create_task(second()) is None
        prober.release_probe_run(owner)
        assert await asyncio.create_task(second()) is not None

    async def test_claim_is_refused_while_a_probe_all_run_is_in_progress(self, unlimited_probe):
        prober, _, _ = unlimited_probe
        prober._probing_in_progress = True
        assert prober.claim_probe_run("Playback Probe") is None

    async def test_claim_is_refused_after_retirement(self, unlimited_probe):
        prober, _, _ = unlimited_probe
        await prober.stop()
        assert prober.claim_probe_run("Playback Probe") is None

    async def test_claim_is_visible_to_probe_all_and_schedule_probe(self, unlimited_probe):
        prober, _, _ = unlimited_probe
        owner = prober.claim_probe_run("Playback Probe")
        assert prober.schedule_probe()["status"] == "already_running"
        assert (await prober.probe_all_streams(skip_m3u_refresh=True))["status"] == "already_running"
        assert prober.get_probe_progress()["in_progress"] is True
        prober.release_probe_run(owner)
        assert prober.get_probe_progress()["in_progress"] is False

    async def test_stale_owner_release_is_a_no_op(self, unlimited_probe):
        prober, _, _ = unlimited_probe

        async def claim_and_return():
            return prober.claim_probe_run("Black Screen Scan")

        stale = await asyncio.create_task(claim_and_return())
        prober.release_probe_run(stale)
        owner = prober.claim_probe_run("Playback Probe")
        prober.release_probe_run(stale)
        assert prober._probe_run_task is owner
        assert prober._probing_in_progress is True


class TestCancel:
    async def test_cancel_probe_reaches_a_holder_after_a_completed_prior_run(self, unlimited_probe):
        """Review blocker: cancel_probe said no_probe_running once a prior run finished."""
        prober, _, _ = unlimited_probe
        prober._probe_progress_status = "completed"
        owner = prober.claim_probe_run("Playback Probe")

        assert prober.cancel_probe()["status"] == "cancelling"
        assert prober.probe_run_cancelled(owner) is True

    async def test_cancel_probe_cancels_the_in_flight_child_and_reaps_media(self, unlimited_probe):
        prober, _, stream = unlimited_probe
        record = _record()
        operation = await _sleeping_media(record)

        async def holder():
            owner = prober.claim_probe_run("Playback Probe")
            try:
                return await prober.probe_stream_in_run(
                    7, URL, "Test", stream=stream, _media_operation=operation,
                )
            finally:
                prober.release_probe_run(owner)

        runner = asyncio.create_task(holder())
        await asyncio.wait_for(record["started"].wait(), 5)
        assert prober._probe_account_connections == {11: 1}

        assert prober.cancel_probe()["status"] == "cancelling"
        result = await asyncio.wait_for(runner, 5)

        assert result["probe_status"] == "cancelled"
        _assert_reaped(record["process"])
        assert not prober._probe_account_connections
        assert not prober._probe_profile_connections
        assert not prober._bulk_probe_tasks
        assert prober._probe_run_task is None
        assert prober.get_probe_progress()["status"] == "cancelled"

    async def test_media_runs_on_the_admitted_fresh_url(self, unlimited_probe):
        prober, _, stream = unlimited_probe
        seen = {}

        async def operation(stream_id, url, fresh):
            seen.update(url=url, fresh=fresh)
            return {"stream_id": stream_id, "probe_status": "success"}

        owner = prober.claim_probe_run("Playback Probe")
        try:
            result = await prober.probe_stream_in_run(7, URL, "Test", stream=stream, _media_operation=operation)
        finally:
            prober.release_probe_run(owner)

        assert result["probe_status"] == "success"
        assert seen["url"] == URL
        assert seen["fresh"]["_selected_profile"]["id"] == 12
        prober.client.get_stream.assert_awaited_with(7)


class TestStopAndReset:
    async def test_stop_waits_for_holder_media_to_be_reaped(self, unlimited_probe):
        prober, _, stream = unlimited_probe
        record = _record()
        operation = await _sleeping_media(record)

        async def holder():
            owner = prober.claim_probe_run("Black Screen Scan")
            try:
                return await prober.probe_stream_in_run(
                    7, URL, "Test", stream=stream, _media_operation=operation,
                )
            finally:
                prober.release_probe_run(owner)

        runner = asyncio.create_task(holder())
        await asyncio.wait_for(record["started"].wait(), 5)

        await asyncio.wait_for(prober.stop(), 5)

        _assert_reaped(record["process"])
        assert runner.done()
        assert not prober._probe_account_connections

    async def test_force_reset_stops_holder_and_no_new_run_starts_until_it_exits(self, unlimited_probe):
        prober, _, _ = unlimited_probe
        exit_holder = asyncio.Event()
        claimed = asyncio.Event()
        observed = {}

        async def holder():
            owner = prober.claim_probe_run("Playback Probe")
            claimed.set()
            try:
                await exit_holder.wait()
                observed["cancelled"] = prober.probe_run_cancelled(owner)
            finally:
                prober.release_probe_run(owner)

        runner = asyncio.create_task(holder())
        await asyncio.wait_for(claimed.wait(), 5)

        prober.force_reset_probe_state()
        # Resetting progress cannot make another start available while the
        # old owner is still unwinding (dev's schedule_probe contract).
        assert prober.claim_probe_run("Black Screen Scan") is None
        assert prober.schedule_probe()["status"] == "already_running"

        exit_holder.set()
        await asyncio.wait_for(runner, 5)
        assert observed["cancelled"] is True
        owner = prober.claim_probe_run("Black Screen Scan")
        assert owner is not None
        prober.release_probe_run(owner)


class TestCapacityWait:
    async def test_zero_wait_override_skips_a_saturated_route_immediately(self, capacity_probe):
        prober, _, stream = capacity_probe
        prober.probe_capacity_wait_timeout = 300
        prober.client.get_channel_stats.return_value = {
            "channels": [{"m3u_profile_id": 12}, {"m3u_profile_id": 12}], "count": 2,
        }
        called = []

        async def operation(*args):
            called.append(args)
            return {"probe_status": "success"}

        owner = prober.claim_probe_run("Playback Probe")
        try:
            result = await asyncio.wait_for(prober.probe_stream_in_run(
                7, URL, "Test", stream=stream, _media_operation=operation, _capacity_wait_timeout=0,
            ), 5)
        finally:
            prober.release_probe_run(owner)

        assert result["probe_status"] == "skipped"
        assert "capacity is full" in result["error_message"]
        assert called == []
