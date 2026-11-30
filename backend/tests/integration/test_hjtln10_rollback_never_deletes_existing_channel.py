"""Probe: a planned create can never be rolled back onto a pre-existing channel
(bead enhancedchannelmanager-hjtln.10).

The question from the wbqlf final review: at commit, the replay remaps each
planned create's temporary id to the id upstream returned. If a create could
resolve to an EXISTING channel, that channel's real id would land in the run's
``created_entities`` and rollback would delete an operator's channel.

The probe drives the production path end to end: ``commit_auto_creation_pipeline``
runs the real ``replay_write_plan`` through the real ``DispatcharrClient`` over a
controlled ``httpx.MockTransport``, and then the real
``ChannelPipelineEngine.rollback_execution`` reverts it. The arrangement is
the adversarial one:

* the plan's ``create_channel`` names a channel that ALREADY EXISTS upstream at
  commit time (channel 7, "ESPN");
* an earlier ``create_logo`` in the same plan resolves to an existing logo
  whose id is ALSO 7, so a temporary id that was remapped through the wrong
  create, or reused rows counted as created, would put 7 in the created list.

Why it cannot reproduce, as read from the code (this test pins it):

* ``DispatcharrClient.create_channel`` and ``create_channel_group`` are plain
  POSTs with no find-or-reuse branch, so a replayed channel or group create
  always yields a NEW row. Only ``create_logo`` can resolve an existing row,
  and logos are never in ``created_entities`` (``ExecutionContext.add_result``
  tracks only ``channel`` and ``group``) and never deleted by rollback
  (``_rollback_created_entity`` handles only those two types).
* ``PlanningDispatcharrClient`` and ``replay_write_plan`` draw temporary ids
  from ONE counter over every ``create_*`` write, in plan order, so a
  channel's temporary id always maps to that channel create's own result.
* Separately, commit recomputes the plan on live state and refuses it on any
  decision drift, so a matching channel that appears between prepare and
  commit normally stops the commit before any write. This test does not rely
  on that: it bypasses the recompute and replays the create anyway.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from models import ChannelPipelineExecution

EXISTING_ID = 7
LOGO_URL = "http://logos.invalid/espn.png"


def _upstream(record):
    channels = {
        EXISTING_ID: {"id": EXISTING_ID, "name": "ESPN", "streams": [1], "channel_group_id": 3},
    }
    next_id = {"value": 101}

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        record.append((method, path, body))
        if path == "/api/channels/logos/" and method == "GET":
            # The logo already exists, with the same numeric id as channel 7.
            return httpx.Response(200, json={
                "count": 1, "next": None,
                "results": [{"id": EXISTING_ID, "name": "ESPN", "url": LOGO_URL}],
            })
        if path == "/api/channels/channels/" and method == "POST":
            new_id = next_id["value"]
            next_id["value"] += 1
            channels[new_id] = {"id": new_id, **body}
            return httpx.Response(201, json=channels[new_id])
        if path.startswith("/api/channels/channels/"):
            channel_id = int(path.rstrip("/").split("/")[-1])
            if method == "DELETE":
                channels.pop(channel_id, None)
                return httpx.Response(204)
            if method == "GET" and channel_id in channels:
                return httpx.Response(200, json=channels[channel_id])
            if method == "GET":
                return httpx.Response(404, json={"detail": "Not found."})
        raise AssertionError(f"unexpected upstream call: {method} {path}")

    client = DispatcharrClient(
        DispatcharrSettings(
            url="http://dispatcharr", auth_method="api_key",
            # Long and unique: registered with the process-global redactor.
            api_key="test-only-hjtln10-api-key-7c1e9b3d5a",
        )
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, channels


def _payload():
    return {
        "request": {"m3u_account_ids": None, "rule_ids": [1]},
        "result": {
            "event_sync": [], "planned_review_candidates": [], "execution_log": [],
            "failed_actions": [], "channels_created": 1,
            # The planner's view: the run created the channel with temp id -2.
            "created_entities": [{"type": "channel", "id": -2, "name": "ESPN"}],
            "modified_entities": [],
        },
        "write_plan": {
            "writes": [
                {"method": "create_logo", "args": [{"name": "ESPN", "url": LOGO_URL}],
                 "kwargs": {}, "event_sync": None},
                {"method": "create_channel",
                 "args": [{"name": "ESPN", "logo_id": -1, "streams": [5]}],
                 "kwargs": {}, "event_sync": None},
            ],
            "channel_preconditions": {}, "group_preconditions": {}, "profile_preconditions": {},
        },
        "snapshot": [],
    }


@pytest.mark.asyncio
async def test_rollback_deletes_only_the_channel_the_run_created(test_engine):
    from routers import channel_pipeline as router
    from services import mutation_plan_store as store
    from services.mutation_plan_store import canonical_hash
    import channel_pipeline_engine as engine_module

    payload = _payload()
    fresh_store = store.MutationPlanStore()
    plan = fresh_store.create(
        "channel_pipeline", payload,
        canonical_hash(router._canonical_pipeline_decision(payload)),
    )
    record: list = []
    client, channels = _upstream(record)
    commit_engine = SimpleNamespace(
        client=client, _load_rules=AsyncMock(return_value=[]), _update_rule_stats=AsyncMock(),
    )
    session_factory = sessionmaker(bind=test_engine)

    try:
        with patch.object(store, "mutation_plan_store", fresh_store), \
             patch.object(router, "_ensure_engine", AsyncMock(return_value=commit_engine)), \
             patch.object(router, "_compute_pipeline_plan_payload", AsyncMock(return_value=payload)), \
             patch.object(router.journal, "log_entries", return_value=True), \
             patch.object(router, "get_session", session_factory):
            response = await router.commit_auto_creation_pipeline(
                router.CommitPipelinePlanRequest(
                    plan_id=plan.plan_id, plan_hash=plan.payload_hash, phase="execute",
                ),
                _admin=None,
            )
        assert response.status_code == 202
        execution_id = json.loads(response.body)["execution_id"]

        # The create made a NEW channel even though "ESPN" already existed,
        # and the reused logo's id did not leak into the created list.
        session = session_factory()
        try:
            execution = session.get(ChannelPipelineExecution, execution_id)
            created = execution.get_created_entities()
        finally:
            session.close()
        new_ids = sorted(set(channels) - {EXISTING_ID})
        assert new_ids == [101]
        assert [(e["type"], e["id"]) for e in created] == [("channel", 101)]

        with patch.object(engine_module, "get_session", session_factory):
            rollback_engine = engine_module.ChannelPipelineEngine(client)
            result = await rollback_engine.rollback_execution(
                execution_id, rolled_back_by="test", confirm=True,
            )
    finally:
        await client._client.aclose()

    deletes = [path for method, path, _ in record if method == "DELETE"]
    assert deletes == ["/api/channels/channels/101/"], result
    assert EXISTING_ID in channels
    assert channels[EXISTING_ID]["name"] == "ESPN"


@pytest.mark.asyncio
async def test_the_planner_numbers_every_create_from_one_counter_in_plan_order():
    """The other half of the remap: the planner's temporary ids line up with
    the order in which replay assigns them, across logo, channel and group
    creates. If they did not, a channel's temporary id could resolve to a
    logo's (possibly reused, pre-existing) id."""
    from services.pipeline_write_plan import PlanningDispatcharrClient

    planner = PlanningDispatcharrClient(SimpleNamespace())
    logo = await planner.create_logo({"name": "ESPN", "url": LOGO_URL})
    channel = await planner.create_channel({"name": "ESPN", "logo_id": logo["id"]})
    group = await planner.create_channel_group("Sports")

    assert (logo["id"], channel["id"], group["id"]) == (-1, -2, -3)
    assert [w.method for w in planner.plan.writes] == [
        "create_logo", "create_channel", "create_channel_group",
    ]
