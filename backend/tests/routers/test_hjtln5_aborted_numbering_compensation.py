"""An aborted bulk commit never leaves an unexplained duplicate channel number.

Bead ``enhancedchannelmanager-hjtln.5``. With ``continueOnError=false`` a
failing operation that is NOT a numbering write stops the batch. If a numbering
write had already landed on a number whose holder was going to move later in
the same batch, the two channels now share it. No numbering write was recorded
as failed, so ``NumberingCompensator.half_applied`` stayed false, nothing was
written back, and ``numberingRecovery`` was empty: the duplicate had no
explanation at all. The data-integrity review hit it in 99 of 2400 fuzzed runs.

The invariant from bead ic884.3 these tests hold the executor to:

    A failure part way through a numbering plan leaves either the prior state,
    or a state the operator is given exact, deterministic steps to finish or
    undo. Never an unexplained middle.

The fuzz case at the end is the reviewer's probe shape
(``probe/hjtln_probe3.py``), seeded, with a mock Dispatcharr that keeps the real
lineup state.
"""
import collections
import random
from unittest.mock import AsyncMock, patch

import pytest

from routers.channels import BulkCommitRequest, _run_bulk_commit


def _lineup(n):
    return [
        {"id": i, "name": f"C{i}", "channel_number": i, "streams": []}
        for i in range(1, n + 1)
    ]


def _client(n=5, refuse=lambda channel_id, data: False):
    """A Dispatcharr fake whose lineup state moves with every landed PATCH."""
    lineup = _lineup(n)
    state = {ch["id"]: ch["channel_number"] for ch in lineup}
    client = AsyncMock()
    client.get_channels.return_value = {"results": lineup, "next": None}
    client.get_streams_by_ids.side_effect = lambda ids: []
    client.get_channel_groups.return_value = []
    client.assign_channel_numbers.return_value = {}

    async def update_channel(channel_id, data):
        if refuse(channel_id, data):
            raise RuntimeError(f"upstream refused channel {channel_id}")
        if "channel_number" in data:
            state[channel_id] = data["channel_number"]
        return {"id": channel_id, **data}

    client.update_channel.side_effect = update_channel
    client.state = state
    return client


def _renumber(channel_id, number, expected):
    return {
        "type": "updateChannel", "channelId": channel_id,
        "data": {"channel_number": number}, "expectedNumber": {"number": expected},
    }


def _rename(channel_id):
    return {"type": "updateChannel", "channelId": channel_id, "data": {"name": "x"}}


async def _run(client, operations, continue_on_error=False):
    request = BulkCommitRequest(operations=operations, continueOnError=continue_on_error)
    with patch("routers.channels.get_client", return_value=client), \
         patch("routers.channels.journal"):
        return await _run_bulk_commit(request, batch_id="batch-hjtln5")


def _unexplained_duplicates(state, initial, result):
    """Channels sharing a number that this run moved there and did not name."""
    named = {entry["channelId"] for entry in (result.get("numberingRecovery") or [])}
    counts = collections.Counter(state.values())
    return sorted(
        channel_id for channel_id, number in state.items()
        if counts[number] > 1 and state[channel_id] != initial[channel_id]
        and channel_id not in named
    )


class TestAbortAfterALandedNumberWrite:

    @pytest.mark.asyncio
    async def test_the_landed_write_is_put_back(self):
        """The reviewer's first example, reduced: 2 moves onto 5 before 5 has
        left, then an unrelated rename fails and the batch stops."""
        client = _client(refuse=lambda cid, data: cid == 1 and "name" in data)
        initial = dict(client.state)

        result = await _run(client, [
            _renumber(2, 5, expected=2),
            _rename(1),
            _renumber(5, 8, expected=5),
        ])

        assert result["success"] is False
        assert client.state == initial
        numbering = [
            (call.args[0], call.args[1]["channel_number"])
            for call in client.update_channel.await_args_list
            if "channel_number" in call.args[1]
        ]
        assert numbering == [(2, 5), (2, 2)]

    @pytest.mark.asyncio
    async def test_a_failed_write_back_is_named_in_numbering_recovery(self):
        def refuse(cid, data):
            return (cid == 1 and "name" in data) or (cid == 2 and data.get("channel_number") == 2)

        client = _client(refuse=refuse)
        initial = dict(client.state)

        result = await _run(client, [
            _renumber(2, 5, expected=2),
            _rename(1),
            _renumber(5, 8, expected=5),
        ])

        assert client.state[2] == 5 and client.state[5] == 5
        recovery = result["numberingRecovery"]
        assert [(e["channelId"], e["currentNumber"], e["targetNumber"]) for e in recovery] == [(2, 5, 2)]
        assert _unexplained_duplicates(client.state, initial, result) == []

    @pytest.mark.asyncio
    async def test_an_abort_after_every_number_write_landed_writes_nothing_back(self):
        """The numbering finished; only a later edit failed. Nothing to undo."""
        client = _client(refuse=lambda cid, data: cid == 1 and "name" in data)

        result = await _run(client, [
            _renumber(5, 8, expected=5),
            _renumber(2, 5, expected=2),
            _rename(1),
        ])

        assert client.state[2] == 5 and client.state[5] == 8
        assert not result.get("numberingRecovery")
        assert len([c for c in client.update_channel.await_args_list
                    if "channel_number" in c.args[1]]) == 2

    @pytest.mark.asyncio
    async def test_continue_on_error_still_finishes_the_numbering(self):
        client = _client(refuse=lambda cid, data: cid == 1 and "name" in data)

        result = await _run(client, [
            _renumber(2, 5, expected=2),
            _rename(1),
            _renumber(5, 8, expected=5),
        ], continue_on_error=True)

        assert client.state[2] == 5 and client.state[5] == 8
        assert not result.get("numberingRecovery")


def _fuzz_ops(rng, n):
    """The reviewer's probe generator: renumbers with occasional intermediate
    hops and interleaved renames, final numbers distinct across the lineup."""
    channels = list(range(1, n + 1))
    subset = rng.sample(channels, rng.randint(2, n))
    free = list(range(1, n + 4))
    others = {c: c for c in channels if c not in subset}
    available = [number for number in free if number not in others.values()]
    finals = dict(zip(subset, rng.sample(available, len(subset))))
    sequence = []
    for c in subset:
        if rng.random() < 0.35:
            sequence.append((c, rng.choice(free)))
        sequence.append((c, finals[c]))
    rng.shuffle(sequence)
    pending = {}
    for c in subset:
        numbers = [number for (cc, number) in sequence if cc == c]
        if finals[c] in numbers:
            numbers.remove(finals[c])
        numbers.append(finals[c])
        pending[c] = numbers
    current = {c: c for c in channels}
    ops = []
    for c, _ in sequence:
        number = pending[c].pop(0)
        if rng.random() < 0.2:
            ops.append(_rename(rng.choice(channels)))
        ops.append(_renumber(c, number, expected=current[c]))
        current[c] = number
    return ops


@pytest.mark.asyncio
async def test_fuzzed_aborts_leave_no_unexplained_duplicate():
    """Seeded fuzz over the probe shape: every channel the run left sharing a
    number is named in numberingRecovery."""
    n = 5
    failures = []
    for seed in range(800):
        for mode, p in enumerate((0.15, 0.3, 0.5)):
            rng = random.Random(seed)
            ops = _fuzz_ops(rng, n)
            fail_rng = random.Random(seed * 7919 + mode)
            client = _client(n=n, refuse=lambda _cid, _data: fail_rng.random() < p)
            initial = dict(client.state)
            result = await _run(client, ops)
            unexplained = _unexplained_duplicates(client.state, initial, result)
            if unexplained:
                failures.append((seed, mode, unexplained, dict(client.state)))
    assert failures == [], f"{len(failures)} run(s), first: {failures[:3]}"
