"""A cancelled planned replay still runs its own compensation
(bead enhancedchannelmanager-hjtln.25, path 1).

``replay_write_plan`` undoes the writes it already made when a later write
fails. It caught only ``Exception``, and ``asyncio.CancelledError`` is a
``BaseException``. When the request running the replay was cancelled (the
request timeout, or event-loop teardown at shutdown), the compensation never ran: a
channel the replay had just created stayed behind, and the caller had no
record of what was applied.

The compensation now runs in its own task, awaited through
``asyncio.shield``. A cancellation, or a second cancellation that arrives
while compensation is running, stops the replay's own task but not the
compensation. ``ReplayOutcome.compensation`` is that task, and its result is
the ``PartialReplayError`` describing what was applied, so the caller can
record it once compensation finishes. The replay re-raises the cancellation
rather than turning it into an ordinary error.
"""
import asyncio

import pytest

from services.pipeline_write_plan import (
    PartialReplayError, PipelineWritePlan, PlannedWrite, ReplayOutcome, replay_write_plan,
)

CREATED_ID = 501


class BlockingClient:
    """A Dispatcharr whose ``update_channel`` (and optionally its
    ``delete_channel``) waits until the test releases it."""

    def __init__(self, *, block_delete=False, fail_update=False):
        self.calls = []
        self.fail_update = fail_update
        self.update_started = asyncio.Event()
        self.release_update = asyncio.Event()
        self.delete_started = asyncio.Event()
        self.release_delete = asyncio.Event()
        if not block_delete:
            self.release_delete.set()

    async def create_channel(self, payload):
        self.calls.append(("create_channel", payload["name"]))
        return {"id": CREATED_ID, **payload}

    async def update_channel(self, channel_id, payload):
        self.calls.append(("update_channel", channel_id))
        self.update_started.set()
        if self.fail_update:
            raise RuntimeError("upstream refused the update")
        await self.release_update.wait()
        return {"id": channel_id, **payload}

    async def delete_channel(self, channel_id):
        self.calls.append(("delete_channel", channel_id))
        self.delete_started.set()
        await self.release_delete.wait()


def _plan():
    """Create a channel, then update an existing one."""
    return PipelineWritePlan(writes=[
        PlannedWrite("create_channel", [{"name": "New Sports"}], {}),
        PlannedWrite("update_channel", [7, {"name": "Renamed"}], {}),
    ])


async def _start(client, outcome):
    task = asyncio.create_task(replay_write_plan(
        client, _plan(), read_set_validated=True, outcome=outcome,
    ))
    await asyncio.wait_for(client.update_started.wait(), 2)
    return task


async def _settled(task):
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_cancelled_replay_compensates_and_re_raises_the_cancellation():
    client = BlockingClient()
    outcome = ReplayOutcome()
    task = await _start(client, outcome)

    task.cancel()
    await _settled(task)

    # The channel the replay created before it was cancelled is deleted.
    assert ("delete_channel", CREATED_ID) in client.calls
    assert outcome.compensation is not None and outcome.compensation.done()
    report = outcome.compensation.result()
    assert isinstance(report, PartialReplayError)
    assert report.failed_index == 1
    assert report.completed == [f"create_channel#0->{CREATED_ID}"]
    assert report.compensation_errors == []


@pytest.mark.asyncio
async def test_a_second_cancellation_does_not_stop_the_compensation():
    client = BlockingClient(block_delete=True)
    outcome = ReplayOutcome()
    task = await _start(client, outcome)

    task.cancel()
    await asyncio.wait_for(client.delete_started.wait(), 2)
    # Cancelled again while the compensation's delete is still in flight.
    task.cancel()
    await _settled(task)

    compensation = outcome.compensation
    assert compensation is not None and not compensation.done()
    client.release_delete.set()
    report = await asyncio.wait_for(compensation, 2)
    assert isinstance(report, PartialReplayError)
    assert report.completed == [f"create_channel#0->{CREATED_ID}"]


@pytest.mark.asyncio
async def test_compensation_survives_an_anyio_cancel_scope():
    """Starlette runs a request under anyio, whose cancel scope re-cancels the
    task at every await. Compensation awaited inline would stop there."""
    import anyio

    client = BlockingClient(block_delete=True)
    outcome = ReplayOutcome()
    scopes = []

    async def request():
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await replay_write_plan(client, _plan(), read_set_validated=True, outcome=outcome)

    task = asyncio.create_task(request())
    await asyncio.wait_for(client.update_started.wait(), 2)
    scopes[0].cancel()
    await asyncio.wait_for(client.delete_started.wait(), 2)
    await asyncio.wait_for(task, 2)  # the scope absorbs its own cancellation

    assert not outcome.compensation.done()
    client.release_delete.set()
    report = await asyncio.wait_for(outcome.compensation, 2)
    assert report.completed == [f"create_channel#0->{CREATED_ID}"]


@pytest.mark.asyncio
async def test_a_cancellation_during_ordinary_compensation_does_not_stop_it():
    """A write fails, compensation starts, then the request is cancelled."""
    client = BlockingClient(block_delete=True, fail_update=True)
    outcome = ReplayOutcome()
    task = asyncio.create_task(replay_write_plan(
        client, _plan(), read_set_validated=True, outcome=outcome,
    ))
    await asyncio.wait_for(client.delete_started.wait(), 2)

    task.cancel()
    await _settled(task)

    client.release_delete.set()
    report = await asyncio.wait_for(outcome.compensation, 2)
    assert isinstance(report, PartialReplayError)
    assert ("delete_channel", CREATED_ID) in client.calls


@pytest.mark.asyncio
async def test_an_ordinary_failure_still_raises_partial_replay_error():
    client = BlockingClient(fail_update=True)
    outcome = ReplayOutcome()

    with pytest.raises(PartialReplayError) as raised:
        await replay_write_plan(client, _plan(), read_set_validated=True, outcome=outcome)

    assert raised.value.failed_index == 1
    assert ("delete_channel", CREATED_ID) in client.calls
    assert outcome.compensation.result() is raised.value


@pytest.mark.asyncio
async def test_a_replay_that_succeeds_has_no_compensation():
    client = BlockingClient()
    client.release_update.set()
    outcome = ReplayOutcome()

    await replay_write_plan(client, _plan(), read_set_validated=True, outcome=outcome)

    assert outcome.compensation is None
    assert ("delete_channel", CREATED_ID) not in client.calls
