"""A revert and a pipeline run never overlap (bead enhancedchannelmanager-hjtln.26).

The hjtln.20 claim and the hjtln.22 status check work per execution row. A
rollback of completed run N could proceed while run N+1 was writing the same
channels, and a new run could start mid-revert: the revert wrote N's pre-run
state over channels N+1 was changing, and N+1 could record the revert as its
own "previous" values.

Policy decision (2026-12-02): one pipeline-wide mutex, in both directions.

* A revert (rollback or snapshot restore) is refused while any pipeline run
  is in flight, and while a planned run's replay compensation (hjtln.25) is
  still writing. HTTP 409; nothing read or written.
* A run is not started while a revert is in flight: HTTP 409 for the routes
  (/run, /run-selected, /rules/{id}/run, /run/commit), and a logged,
  recorded skip for the scheduled and post-refresh runs.
* Runs do not exclude each other: the mutex is revert-versus-run only.

Dispatcharr is faked; everything else is the real engine, routers and task
against the test database.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineRule
from routers import channel_pipeline as router
from services import pipeline_write_plan
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    NumberedDispatcharr, _record_run,
)
from tests.unit.test_hjtln20_rollback_lock import Gate, _gated, _number_record, _writes

WAIT = 5
RUN_REFUSED = "a rollback is in progress"
REVERT_REFUSED = "a pipeline run is in progress"
COMPENSATING = "compensation is still writing"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _revertable_run(factory):
    """A completed run that renumbered channel 7 (50 -> 2001) and created 900."""
    return _record_run(
        factory,
        created=[{"type": "channel", "id": 900, "name": "New Sports"}],
        modified=[_number_record(7, 50, 2001)],
    )


def _numbered_client():
    return NumberedDispatcharr({7: [], 900: []}, existing_streams=set(), numbers={7: 2001})


class HeldRollback:
    """A real rollback, parked at its first Dispatcharr delete until released."""

    def __init__(self, factory):
        self.execution_id = _revertable_run(factory)
        self.client = _numbered_client()
        self.gate = Gate()
        self.client.delete_channel.side_effect = _gated(self.client._delete, self.gate)
        self.engine = ChannelPipelineEngine(self.client)
        self.task = None

    async def __aenter__(self):
        self.task = asyncio.create_task(self.engine.rollback_execution(self.execution_id))
        await asyncio.wait_for(self.gate.reached[0].wait(), WAIT)
        return self

    async def finish(self):
        self.gate.release[0].set()
        return await asyncio.wait_for(self.task, WAIT)

    async def __aexit__(self, *exc):
        if not self.task.done():
            await self.finish()
        return False


class HeldRun:
    """Stands in for ``engine.run_pipeline``: parks every call until released."""

    def __init__(self, error=None):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []
        self.error = error

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        self.started.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        return {"success": True, "status": "completed", "streams_evaluated": 0,
                "execution_id": kwargs.get("execution_id")}


async def _drain_background():
    """Wait for every supervised background run the router started."""
    pending = [task for task in list(router._BACKGROUND_TASKS) if not task.done()]
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), WAIT)
    await asyncio.sleep(0)


def _execution_count(factory):
    session = factory()
    try:
        return session.query(ChannelPipelineExecution).count()
    finally:
        session.close()


def _broad_task():
    from tasks.channel_pipeline import ChannelPipelineTask

    task = ChannelPipelineTask()
    task._enabled = True
    task.set_run_trigger("scheduled")
    task.prepare_invocation_parameters("scheduled", 17, {"run_all_rules": True})
    return task


def _selected_task():
    from tasks.channel_pipeline import ChannelPipelineTask

    task = ChannelPipelineTask()
    task._enabled = True
    task.set_run_trigger("scheduled")
    task.prepare_invocation_parameters("scheduled", 18, {"rule_ids": [3]})
    task.update_config({"rule_ids": [3]})
    return task


def _pipeline_mock(run_pipeline):
    async def run(**kwargs):
        return await run_pipeline(**kwargs)

    pipeline = MagicMock()
    pipeline.run_pipeline = AsyncMock(side_effect=run)
    pipeline.start_selected_execution = AsyncMock(return_value=55)
    pipeline.fail_selected_execution = AsyncMock()
    return pipeline


def _selected_rule():
    rule = MagicMock(id=3)
    rule.name = "Rule 3"
    rule.is_event_sync.return_value = False
    return rule


@pytest.fixture
def factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


# ---------------------------------------------------------------------------
# (a) A revert while a run is in flight is refused and writes nothing
# ---------------------------------------------------------------------------

class TestARevertWaitsForRuns:

    @pytest.mark.asyncio
    async def test_a_rollback_during_an_http_run_gets_409_and_writes_nothing(
        self, async_client, factory,
    ):
        execution_id = _revertable_run(factory)
        client = _numbered_client()
        engine = ChannelPipelineEngine(client)
        held = HeldRun()
        engine.run_pipeline = held

        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()) as journal:
            started = await async_client.post("/api/channel-pipeline/run", json={})
            assert started.status_code == 202
            await asyncio.wait_for(held.started.wait(), WAIT)

            for path in ("rollback", "restore-snapshot"):
                refused = await async_client.post(
                    f"/api/channel-pipeline/executions/{execution_id}/{path}?confirm=true"
                )
                assert refused.status_code == 409, path
                assert REVERT_REFUSED in refused.json()["detail"].lower()
            assert _writes(client) == 0
            assert client.numbers[7] == 2001
            journal.log_entry.assert_not_called()

            held.release.set()
            await _drain_background()

            allowed = await async_client.post(
                f"/api/channel-pipeline/executions/{execution_id}/rollback"
            )
        assert allowed.status_code == 200
        assert client.numbers[7] == 50
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_rollback_during_a_scheduled_run_is_refused(self, db, monkeypatch):
        execution_id = _revertable_run(db)
        client = _numbered_client()
        held = HeldRun()
        monkeypatch.setattr(
            "channel_pipeline_engine.get_channel_pipeline_engine",
            lambda: _pipeline_mock(held),
        )
        scheduled = asyncio.create_task(_broad_task().execute())
        await asyncio.wait_for(held.started.wait(), WAIT)

        refused = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert refused["success"] is False
        assert refused["pipeline_run_in_progress"] is True
        assert REVERT_REFUSED in refused["error"].lower()
        assert _writes(client) == 0
        assert _status(db, execution_id) == "completed"

        held.release.set()
        assert (await asyncio.wait_for(scheduled, WAIT)).success is True
        allowed = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert allowed["success"] is True

    @pytest.mark.asyncio
    async def test_a_dry_run_also_holds_reverts_off(self, async_client, factory):
        # PO: "while ANY pipeline run is in flight". A dry run is a run.
        execution_id = _revertable_run(factory)
        client = _numbered_client()
        engine = ChannelPipelineEngine(client)
        held = HeldRun()
        engine.run_pipeline = held
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            started = await async_client.post("/api/channel-pipeline/run", json={"dry_run": True})
            assert started.status_code == 202
            await asyncio.wait_for(held.started.wait(), WAIT)
            refused = await async_client.post(
                f"/api/channel-pipeline/executions/{execution_id}/rollback"
            )
            held.release.set()
            await _drain_background()
        assert refused.status_code == 409
        assert _writes(client) == 0


# ---------------------------------------------------------------------------
# (b) A run start while a revert is in flight is refused or skipped
# ---------------------------------------------------------------------------

class TestARunWaitsForReverts:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", ["/api/channel-pipeline", "/api/auto-creation"])
    async def test_run_gets_409_and_starts_nothing(self, async_client, factory, mount):
        run_engine = MagicMock()
        run_engine.run_pipeline = AsyncMock()
        async with HeldRollback(factory) as rollback:
            before = _execution_count(factory)
            with patch("channel_pipeline_engine.get_channel_pipeline_engine",
                       return_value=run_engine):
                response = await async_client.post(f"{mount}/run", json={})
            assert response.status_code == 409
            assert RUN_REFUSED in response.json()["detail"].lower()
            assert _execution_count(factory) == before
            run_engine.run_pipeline.assert_not_called()
            result = await rollback.finish()
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_run_selected_gets_409(self, async_client, factory):
        run_engine = MagicMock()
        run_engine.run_pipeline = AsyncMock()
        async with HeldRollback(factory):
            before = _execution_count(factory)
            with patch("channel_pipeline_engine.get_channel_pipeline_engine",
                       return_value=run_engine), \
                 patch("selected_pipeline_rules.load_selected_rule_snapshots",
                       return_value=[_selected_rule()]):
                response = await async_client.post(
                    "/api/channel-pipeline/run-selected", json={"rule_ids": [3]},
                )
            assert response.status_code == 409
            assert RUN_REFUSED in response.json()["detail"].lower()
            assert _execution_count(factory) == before
            run_engine.run_pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_rule_run_gets_409(self, async_client, factory):
        session = factory()
        session.add(ChannelPipelineRule(
            id=3, name="Rule 3", enabled=True,
            conditions='{"type":"and","children":[]}', actions='[]',
        ))
        session.commit()
        session.close()
        run_engine = MagicMock()
        run_engine.run_rule = AsyncMock()
        async with HeldRollback(factory):
            before = _execution_count(factory)
            with patch("channel_pipeline_engine.get_channel_pipeline_engine",
                       return_value=run_engine):
                response = await async_client.post("/api/channel-pipeline/rules/3/run")
            assert response.status_code == 409
            assert RUN_REFUSED in response.json()["detail"].lower()
            assert _execution_count(factory) == before
            run_engine.run_rule.assert_not_called()

    @pytest.mark.asyncio
    async def test_commit_gets_409_before_the_plan_is_consumed(self, db, monkeypatch):
        from services import mutation_plan_store as store
        from services.mutation_plan_store import canonical_hash

        payload = {"request": {"m3u_account_ids": None, "rule_ids": [7]},
                   "result": {}, "write_plan": {"writes": [], "channel_preconditions": {}},
                   "snapshot": []}
        fresh = store.MutationPlanStore()
        plan = fresh.create("channel_pipeline", payload, canonical_hash(payload["write_plan"]))
        monkeypatch.setattr(store, "mutation_plan_store", fresh)
        ensure = AsyncMock()
        monkeypatch.setattr(router, "_ensure_engine", ensure)

        async with HeldRollback(db):
            with pytest.raises(HTTPException) as refused:
                await router.commit_auto_creation_pipeline(
                    router.CommitPipelinePlanRequest(
                        plan_id=plan.plan_id, plan_hash=plan.payload_hash, phase="execute",
                    ),
                    _admin=None,
                )
        assert refused.value.status_code == 409
        assert RUN_REFUSED in refused.value.detail.lower()
        ensure.assert_not_called()
        # Not consumed: the same plan can still be committed after the revert.
        assert fresh.consume(
            plan.plan_id, "channel_pipeline", plan.payload_hash, principal="api",
        ) is not None
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_scheduled_broad_run_is_skipped_and_recorded(self, db, monkeypatch, caplog):
        pipeline = _pipeline_mock(HeldRun())
        monkeypatch.setattr("channel_pipeline_engine.get_channel_pipeline_engine", lambda: pipeline)
        async with HeldRollback(db):
            with caplog.at_level("WARNING"):
                result = await asyncio.wait_for(_broad_task().execute(), WAIT)
        assert result.success is False
        assert result.error == "ROLLBACK_IN_PROGRESS"
        assert result.details["skipped"] is True
        assert result.details["reason"] == "rollback_in_progress"
        assert RUN_REFUSED in result.message.lower()
        pipeline.run_pipeline.assert_not_called()
        assert any(RUN_REFUSED in r.getMessage().lower() for r in caplog.records
                   if r.levelname == "WARNING")

    @pytest.mark.asyncio
    async def test_a_scheduled_selected_run_is_skipped_before_its_row(self, db, monkeypatch):
        pipeline = _pipeline_mock(HeldRun())
        monkeypatch.setattr("channel_pipeline_engine.get_channel_pipeline_engine", lambda: pipeline)
        async with HeldRollback(db):
            with patch("selected_pipeline_rules.load_selected_rule_snapshots",
                       return_value=[_selected_rule()]):
                result = await asyncio.wait_for(_selected_task().execute(), WAIT)
        assert result.success is False
        assert result.error == "ROLLBACK_IN_PROGRESS"
        assert result.details["reason"] == "rollback_in_progress"
        assert result.details["schedule_id"] == 18
        pipeline.start_selected_execution.assert_not_called()
        pipeline.run_pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_post_refresh_run_is_deferred_without_consuming_the_refresh(self, db):
        from tests.unit.test_decouple_refresh_channel_pipeline import (
            _patch_settings, _rule, _run_autofire,
        )

        settings = _patch_settings(
            last_m3u_refresh_completed_at="2026-01-02T00:00:00+00:00",
            last_auto_creation_consumed_refresh_at="2026-01-01T00:00:00+00:00",
        )
        async with HeldRollback(db):
            result, engine, save = await asyncio.wait_for(
                _run_autofire(settings, rules=[_rule()]), WAIT,
            )
        assert result.success is True
        assert result.details["skipped"] is True
        assert result.details["reason"] == "rollback_in_progress"
        engine.run_pipeline.assert_not_called()
        # The next tick runs it: the refresh is still pending.
        assert settings.last_auto_creation_consumed_refresh_at == "2026-01-01T00:00:00+00:00"
        save.assert_not_called()

        result, engine, _ = await _run_autofire(settings, rules=[_rule()])
        engine.run_pipeline.assert_awaited_once()


# ---------------------------------------------------------------------------
# (c) Simultaneous starts: exactly one side wins, in each order
# ---------------------------------------------------------------------------

def _suspending(client):
    """Make each fake write really suspend, so neither side finishes in one step."""
    deletes, updates = client._delete, client._update

    async def delete(cid):
        await asyncio.sleep(0)
        return await deletes(cid)

    async def update(cid, payload):
        await asyncio.sleep(0)
        return await updates(cid, payload)

    client.delete_channel.side_effect = delete
    client.update_channel.side_effect = update
    return client


async def _suspending_run(**kwargs):
    for _ in range(5):
        await asyncio.sleep(0)
    return {"success": True, "status": "completed", "streams_evaluated": 0}


class TestSimultaneousStarts:

    @pytest.mark.asyncio
    async def test_rollback_first_the_scheduled_run_is_skipped(self, db, monkeypatch):
        execution_id = _revertable_run(db)
        client = _suspending(_numbered_client())
        pipeline = _pipeline_mock(_suspending_run)
        monkeypatch.setattr("channel_pipeline_engine.get_channel_pipeline_engine", lambda: pipeline)

        revert, run = await asyncio.wait_for(asyncio.gather(
            ChannelPipelineEngine(client).rollback_execution(execution_id),
            _broad_task().execute(),
        ), WAIT)

        assert revert["success"] is True
        assert run.error == "ROLLBACK_IN_PROGRESS"
        pipeline.run_pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_first_the_rollback_is_refused(self, db, monkeypatch):
        execution_id = _revertable_run(db)
        client = _suspending(_numbered_client())
        pipeline = _pipeline_mock(_suspending_run)
        monkeypatch.setattr("channel_pipeline_engine.get_channel_pipeline_engine", lambda: pipeline)

        run, revert = await asyncio.wait_for(asyncio.gather(
            _broad_task().execute(),
            ChannelPipelineEngine(client).rollback_execution(execution_id),
        ), WAIT)

        assert run.success is True
        assert revert["pipeline_run_in_progress"] is True
        assert _writes(client) == 0
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rollback_first", [True, False])
    async def test_http_run_and_rollback_together_one_wins(
        self, async_client, factory, rollback_first,
    ):
        # Over HTTP each request passes the middleware stack before its
        # handler, so both sides are made slow enough to overlap in time.
        execution_id = _revertable_run(factory)
        client = _numbered_client()
        deletes, updates = client._delete, client._update

        async def slow_delete(cid):
            await asyncio.sleep(0.2)
            return await deletes(cid)

        async def slow_update(cid, payload):
            await asyncio.sleep(0.2)
            return await updates(cid, payload)

        client.delete_channel.side_effect = slow_delete
        client.update_channel.side_effect = slow_update

        async def slow_run(**kwargs):
            await asyncio.sleep(0.5)
            return {"success": True}

        engine = ChannelPipelineEngine(client)
        engine.run_pipeline = slow_run
        rollback_url = f"/api/channel-pipeline/executions/{execution_id}/rollback"
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()):
            calls = [async_client.post(rollback_url),
                     async_client.post("/api/channel-pipeline/run", json={})]
            if not rollback_first:
                calls.reverse()
            responses = await asyncio.wait_for(asyncio.gather(*calls), WAIT)
            await _drain_background()
        codes = sorted(response.status_code for response in responses)
        # Exactly one wins: a 200 rollback with a 409 run, or a 202 run with
        # a 409 rollback. Never both.
        assert codes in ([200, 409], [202, 409])
        if codes == [202, 409]:
            assert _writes(client) == 0


# ---------------------------------------------------------------------------
# (d) The registry is released on exception and on cancellation
# ---------------------------------------------------------------------------

class TestTheRegistryIsReleased:

    @pytest.mark.asyncio
    async def test_an_http_run_that_raises_releases_its_claim(self, async_client, factory):
        engine = ChannelPipelineEngine(_numbered_client())
        held = HeldRun(error=RuntimeError("boom"))
        engine.run_pipeline = held
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            assert (await async_client.post("/api/channel-pipeline/run", json={})).status_code == 202
            await asyncio.wait_for(held.started.wait(), WAIT)
            assert len(channel_pipeline_engine._RUNS_IN_FLIGHT) == 1
            held.release.set()
            await _drain_background()
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_cancelled_background_run_releases_its_claim(self, async_client, factory):
        engine = ChannelPipelineEngine(_numbered_client())
        held = HeldRun()
        engine.run_pipeline = held
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            assert (await async_client.post("/api/channel-pipeline/run", json={})).status_code == 202
            await asyncio.wait_for(held.started.wait(), WAIT)
            for task in list(router._BACKGROUND_TASKS):
                task.cancel()
            await _drain_background()
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_background_task_cancelled_before_it_starts_releases_its_claim(self):
        claim = channel_pipeline_engine.claim_pipeline_run("test")
        assert claim is not None

        async def never_awaited():
            raise AssertionError("must not run")

        coro = never_awaited()
        task = router._supervise_background_pipeline(
            coro, execution_id=987654, label="test", run_claim=claim,
        )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        coro.close()
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_handler_that_fails_before_hand_off_releases_its_claim(
        self, async_client, monkeypatch,
    ):
        def boom(**kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(router, "_create_pending_execution", boom)
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=MagicMock()):
            response = await async_client.post("/api/channel-pipeline/run", json={})
        assert response.status_code == 500
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_commit_that_fails_releases_its_claim(self, monkeypatch):
        from services import mutation_plan_store as store

        monkeypatch.setattr(store, "mutation_plan_store", store.MutationPlanStore())
        with pytest.raises(HTTPException) as refused:
            await router.commit_auto_creation_pipeline(
                router.CommitPipelinePlanRequest(plan_id="nope", plan_hash="x", phase="execute"),
                _admin=None,
            )
        assert refused.value.status_code == 409
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ending", ["raises", "cancelled"])
    async def test_a_scheduled_run_releases_its_claim(self, monkeypatch, ending):
        held = HeldRun(error=RuntimeError("boom") if ending == "raises" else None)
        pipeline = _pipeline_mock(held)
        monkeypatch.setattr("channel_pipeline_engine.get_channel_pipeline_engine", lambda: pipeline)
        scheduled = asyncio.create_task(_broad_task().execute())
        await asyncio.wait_for(held.started.wait(), WAIT)
        assert len(channel_pipeline_engine._RUNS_IN_FLIGHT) == 1
        if ending == "raises":
            held.release.set()
            with pytest.raises(RuntimeError):
                await asyncio.wait_for(scheduled, WAIT)
        else:
            scheduled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await scheduled
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_post_refresh_run_that_raises_releases_its_claim(self):
        from tests.unit.test_decouple_refresh_channel_pipeline import (
            _patch_settings, _rule, _run_autofire,
        )

        settings = _patch_settings(
            last_m3u_refresh_completed_at="2026-01-02T00:00:00+00:00",
            last_auto_creation_consumed_refresh_at="2026-01-01T00:00:00+00:00",
        )
        with patch("tasks.channel_pipeline.ChannelPipelineTask._run_post_refresh_pipeline",
                   AsyncMock(side_effect=RuntimeError("boom"))):
            with pytest.raises(RuntimeError):
                await _run_autofire(settings, rules=[_rule()])
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_cancelled_rollback_lets_runs_start_again(self, db):
        rollback = HeldRollback(db)
        await rollback.__aenter__()
        assert channel_pipeline_engine.claim_pipeline_run("test") is None
        rollback.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await rollback.task
        claim = channel_pipeline_engine.claim_pipeline_run("test")
        assert claim is not None
        channel_pipeline_engine.release_pipeline_run(claim)
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}


# ---------------------------------------------------------------------------
# (e) Runs still run concurrently with each other
# ---------------------------------------------------------------------------

class TestRunsDoNotExcludeEachOther:

    @pytest.mark.asyncio
    async def test_two_http_runs_both_start(self, async_client):
        engine = ChannelPipelineEngine(_numbered_client())
        held = HeldRun()
        engine.run_pipeline = held
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine):
            first = await async_client.post("/api/channel-pipeline/run", json={})
            await asyncio.wait_for(held.started.wait(), WAIT)
            second = await async_client.post("/api/channel-pipeline/run", json={"dry_run": True})
            for _ in range(5):
                await asyncio.sleep(0)
            assert first.status_code == 202 and second.status_code == 202
            assert len(held.calls) == 2
            assert len(channel_pipeline_engine._RUNS_IN_FLIGHT) == 2
            held.release.set()
            await _drain_background()
        assert channel_pipeline_engine._RUNS_IN_FLIGHT == {}

    @pytest.mark.asyncio
    async def test_a_scheduled_run_starts_while_an_http_run_is_in_flight(
        self, async_client,
    ):
        engine = ChannelPipelineEngine(_numbered_client())
        held = HeldRun()
        engine.run_pipeline = held
        with patch(
            "channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine,
        ) as get_engine:
            assert (await async_client.post("/api/channel-pipeline/run", json={})).status_code == 202
            await asyncio.wait_for(held.started.wait(), WAIT)
            pipeline = _pipeline_mock(_suspending_run)
            # Retarget the patch already in place. A monkeypatch of the same
            # attribute here would undo AFTER this ``with`` exits and put the
            # mock back for every later test (bead enhancedchannelmanager-q0xgi).
            get_engine.return_value = pipeline
            result = await asyncio.wait_for(_broad_task().execute(), WAIT)
            assert result.success is True
            pipeline.run_pipeline.assert_awaited_once()
            held.release.set()
            await _drain_background()


# ---------------------------------------------------------------------------
# (f) A revert is refused while a replay compensation (hjtln.25) is writing
# ---------------------------------------------------------------------------

class TestARevertWaitsForCompensation:

    @pytest.fixture
    async def compensating(self):
        release = asyncio.Event()
        task = asyncio.create_task(release.wait())
        pipeline_write_plan._COMPENSATION_TASKS.add(task)
        task.add_done_callback(pipeline_write_plan._COMPENSATION_TASKS.discard)
        yield release
        release.set()
        await task

    @pytest.mark.asyncio
    async def test_engine_refuses_both_reverts(self, db, compensating):
        execution_id = _revertable_run(db)
        client = _numbered_client()
        engine = ChannelPipelineEngine(client)

        rollback = await engine.rollback_execution(execution_id)
        restore = await engine.restore_snapshot(execution_id)

        for refused in (rollback, restore):
            assert refused["success"] is False
            assert refused["compensation_in_progress"] is True
            assert COMPENSATING in refused["error"].lower()
        assert _writes(client) == 0
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()

        compensating.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert (await engine.rollback_execution(execution_id))["success"] is True

    @pytest.mark.asyncio
    async def test_routes_answer_409(self, async_client, factory, compensating):
        execution_id = _revertable_run(factory)
        client = _numbered_client()
        engine = ChannelPipelineEngine(client)
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()) as journal:
            for path in ("rollback", "restore-snapshot"):
                response = await async_client.post(
                    f"/api/channel-pipeline/executions/{execution_id}/{path}?confirm=true"
                )
                assert response.status_code == 409, path
                assert COMPENSATING in response.json()["detail"].lower()
        assert _writes(client) == 0
        journal.log_entry.assert_not_called()


# ---------------------------------------------------------------------------
# Reverts of different executions exclude each other too
# ---------------------------------------------------------------------------

OTHER_REVERT = "another rollback"


class TestRevertsOfDifferentExecutionsExcludeEachOther:

    @pytest.mark.asyncio
    async def test_a_revert_of_another_execution_is_refused_and_writes_nothing(self, db):
        other_run = _record_run(db, modified=[_number_record(8, 60, 2002)])
        other_client = NumberedDispatcharr({8: []}, existing_streams=set(), numbers={8: 2002})
        other = ChannelPipelineEngine(other_client)
        async with HeldRollback(db) as held:
            rollback = await other.rollback_execution(other_run)
            restore = await other.restore_snapshot(other_run)
            for refused in (rollback, restore):
                assert refused["success"] is False
                assert refused["other_revert_in_progress"] is True
                assert OTHER_REVERT in refused["error"].lower()
                assert f"execution {held.execution_id}" in refused["error"]
                assert "already in progress" not in refused["error"]
            assert _writes(other_client) == 0
            assert _status(db, other_run) == "completed"
            assert channel_pipeline_engine._REVERTS_IN_PROGRESS == {held.execution_id}
            assert (await held.finish())["success"] is True
        assert (await other.rollback_execution(other_run))["success"] is True
        assert other_client.numbers[8] == 60

    @pytest.mark.asyncio
    async def test_the_same_execution_keeps_its_hjtln20_response(self, db):
        async with HeldRollback(db) as held:
            again = await held.engine.rollback_execution(held.execution_id)
        assert again["rollback_in_progress"] is True
        assert "already in progress" in again["error"]
        assert "other_revert_in_progress" not in again

    @pytest.mark.asyncio
    @pytest.mark.parametrize("second", ["rollback", "restore"])
    async def test_two_reverts_started_together_one_wins(self, db, second):
        first_run = _revertable_run(db)
        other_run = _record_run(db, modified=[_number_record(8, 60, 2002)])
        client = _suspending(NumberedDispatcharr(
            {7: [], 8: [], 900: []}, existing_streams=set(), numbers={7: 2001, 8: 2002},
        ))
        engine = ChannelPipelineEngine(client)
        other_call = (engine.rollback_execution(other_run) if second == "rollback"
                      else engine.restore_snapshot(other_run))

        first, other = await asyncio.wait_for(asyncio.gather(
            engine.rollback_execution(first_run), other_call,
        ), WAIT)

        assert first["success"] is True
        assert other["other_revert_in_progress"] is True
        assert client.numbers[8] == 2002  # the refused revert wrote nothing
        assert _status(db, other_run) == "completed"
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()

    @pytest.mark.asyncio
    async def test_a_revert_that_raises_releases_the_claim_for_others(self, db):
        first_run = _revertable_run(db)
        other_run = _record_run(db, modified=[_number_record(8, 60, 2002)])
        client = NumberedDispatcharr({7: [], 8: [], 900: []}, existing_streams=set(),
                                     numbers={7: 2001, 8: 2002})
        failing = ChannelPipelineEngine(client)

        async def boom(*args, **kwargs):
            raise RuntimeError("database is locked")

        failing._rollback_execution_claimed = boom
        with pytest.raises(RuntimeError):
            await failing.rollback_execution(first_run)
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()

        result = await asyncio.wait_for(
            ChannelPipelineEngine(client).rollback_execution(other_run), WAIT,
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_the_routes_answer_409(self, async_client, factory):
        other_run = _record_run(factory, modified=[_number_record(8, 60, 2002)])
        other_client = NumberedDispatcharr({8: []}, existing_streams=set(), numbers={8: 2002})
        engine = ChannelPipelineEngine(other_client)
        async with HeldRollback(factory):
            with patch("channel_pipeline_engine.get_channel_pipeline_engine",
                       return_value=engine), \
                 patch("routers.channel_pipeline.journal", MagicMock()) as journal:
                for path in ("rollback", "restore-snapshot"):
                    response = await async_client.post(
                        f"/api/channel-pipeline/executions/{other_run}/{path}?confirm=true"
                    )
                    assert response.status_code == 409, path
                    assert OTHER_REVERT in response.json()["detail"].lower()
        assert _writes(other_client) == 0
        journal.log_entry.assert_not_called()


# ---------------------------------------------------------------------------
# Messages stay distinct from the other revert 409s
# ---------------------------------------------------------------------------

def test_refusal_texts_do_not_collide_with_the_older_409s():
    run_refused = channel_pipeline_engine._pipeline_run_in_flight_result()["error"]
    compensating = channel_pipeline_engine._compensation_in_flight_result()["error"]
    other_revert = channel_pipeline_engine._other_revert_in_progress_result(42)["error"]
    assert OTHER_REVERT in other_revert.lower() and "execution 42" in other_revert
    # The MCP tools tell these refusals apart by phrase, so the newest one
    # must not carry any other refusal's phrase.
    for phrase in (REVERT_REFUSED, COMPENSATING, RUN_REFUSED):
        assert phrase not in other_revert.lower()
    for text in (run_refused, compensating, other_revert,
                 channel_pipeline_engine.ROLLBACK_BLOCKS_RUN_DETAIL):
        # The MCP tools tell the hjtln.20 and hjtln.22 refusals apart by these.
        assert "already in progress" not in text
        assert "is still running" not in text
    assert REVERT_REFUSED in run_refused.lower()
    assert COMPENSATING in compensating.lower()
    assert RUN_REFUSED in channel_pipeline_engine.ROLLBACK_BLOCKS_RUN_DETAIL.lower()
