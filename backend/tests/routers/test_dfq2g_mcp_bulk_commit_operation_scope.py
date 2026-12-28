"""bead enhancedchannelmanager-dfq2g: the MCP sidecar cannot use bulk commit to
reach a write its allow-list refuses.

THE PROBLEM
-----------

``POST /api/channels/bulk-commit`` is on ``MCP_ALLOWED_ROUTES``, and bulk commit
applies thirteen operation types, each of which mirrors a direct route (bead
eh1s2 lists them). Four of those direct routes are not on the allow-list, so
before this bead the sidecar could stage, for example, ``clearStreamStats`` and
clear probe stats although ``POST /api/stream-stats/clear`` refuses it.

THE RULE
--------

``auth.mcp_capabilities.MCP_BULK_COMMIT_OPERATION_ROUTES`` maps every operation
type to the direct route it mirrors. The sidecar may apply an operation type
through bulk commit only when that route is on ``MCP_ALLOWED_ROUTES``; an
operation type with no entry is refused. A request carrying any refused
operation is refused whole, before any work, in validate-only and apply shapes
alike and in every auth posture, with a 403 that names the refused operation
types. Human callers are unaffected.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware, a real projected
sidecar credential and a signed claim, and real JWTs for a real admin row.
``_run_bulk_commit`` is replaced with a recorder, so a refusal is proved by the
recorder staying empty, and the allowed operation types prove the payloads are
otherwise valid. One test runs unpatched and checks the probe stats survive.
"""

import ast
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, Union, get_args, get_origin
from unittest.mock import AsyncMock, patch
import uuid

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_BULK_COMMIT_OPERATION_ROUTES,
    mcp_bulk_commit_refused_operations,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import StreamStats, User
from route_resolution import iter_api_routes
from routers import channels as channels_router


BULK_COMMIT = "/api/channels/bulk-commit"
MCP_TOOLS_CHANNELS = Path(__file__).resolve().parents[3] / "mcp-server" / "tools" / "channels.py"

PUBLIC_KEY = "synthetic-inbound-client-key-dfq2g"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

# The decision, pinned per operation type: the direct route each one mirrors
# (the same routes eh1s2's test calls) and whether the sidecar may apply it.
EXPECTED = {
    "updateChannel": (("PATCH", "/api/channels/{channel_id}"), "allowed"),
    "addStreamToChannel": (("POST", "/api/channels/{channel_id}/add-stream"), "allowed"),
    "removeStreamFromChannel": (("POST", "/api/channels/{channel_id}/remove-stream"), "allowed"),
    "reorderChannelStreams": (("POST", "/api/channels/{channel_id}/reorder-streams"), "allowed"),
    "bulkAssignChannelNumbers": (("POST", "/api/channels/assign-numbers"), "allowed"),
    "createChannel": (("POST", "/api/channels"), "allowed"),
    "deleteChannel": (("DELETE", "/api/channels/{channel_id}"), "allowed"),
    "createGroup": (("POST", "/api/channel-groups"), "allowed"),
    "deleteChannelGroup": (("DELETE", "/api/channel-groups/{group_id}"), "allowed"),
    # Allowed since bead spdn1 allow-listed the route for rename_channel_group.
    "renameChannelGroup": (("PATCH", "/api/channel-groups/{group_id}"), "allowed"),
    "setProfileMembership": (
        ("PATCH", "/api/channel-profiles/{profile_id}/channels/{channel_id}"),
        "refused",
    ),
    "restoreChannelGroup": (("POST", "/api/channel-groups/{group_id}/restore"), "refused"),
    "clearStreamStats": (("POST", "/api/stream-stats/clear"), "refused"),
}

# A valid operation of each type (the payloads eh1s2's test uses).
OPERATIONS = {
    "updateChannel": {"type": "updateChannel", "channelId": 11, "data": {"name": "Renamed"}},
    "addStreamToChannel": {"type": "addStreamToChannel", "channelId": 11, "streamId": 21},
    "removeStreamFromChannel": {"type": "removeStreamFromChannel", "channelId": 11, "streamId": 21},
    "reorderChannelStreams": {"type": "reorderChannelStreams", "channelId": 11, "streamIds": [21, 22]},
    "bulkAssignChannelNumbers": {
        "type": "bulkAssignChannelNumbers",
        "channelIds": [11],
        "startingNumber": 500,
        "expectedNumbers": {"11": 5},
    },
    "createChannel": {"type": "createChannel", "tempId": -1, "name": "New Channel"},
    "deleteChannel": {"type": "deleteChannel", "channelId": 11},
    "createGroup": {"type": "createGroup", "name": "New Group"},
    "deleteChannelGroup": {"type": "deleteChannelGroup", "groupId": 31},
    "renameChannelGroup": {"type": "renameChannelGroup", "groupId": 31, "newName": "Renamed Group"},
    "setProfileMembership": {"type": "setProfileMembership", "profileId": 41, "channelId": 11, "enabled": False},
    "restoreChannelGroup": {"type": "restoreChannelGroup", "groupId": 31},
    "clearStreamStats": {"type": "clearStreamStats", "streamIds": [21, 22]},
}

ALLOWED = sorted(op for op, (_route, verdict) in EXPECTED.items() if verdict == "allowed")
REFUSED = sorted(op for op, (_route, verdict) in EXPECTED.items() if verdict == "refused")


def _bulk_operation_types() -> set[str]:
    """Every ``type`` literal the bulk-commit request model accepts."""
    union = channels_router.BulkOperation
    assert get_origin(union) is Union
    types = set()
    for model in get_args(union):
        annotation = model.model_fields["type"].annotation
        assert get_origin(annotation) is Literal, model
        types.update(get_args(annotation))
    return types


@pytest.fixture
def sidecar(tmp_path):
    """Project real sidecar credentials and pin the posture at every read site."""
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__(
                "settings", AuthSettings(**POSTURES[name])
            ),
        )


@pytest.fixture
def executor():
    """Record every call into the bulk-commit work function."""
    recorder = AsyncMock(return_value={"success": True, "operationsApplied": 0, "operationsFailed": 0})
    with patch.object(channels_router, "_run_bulk_commit", recorder):
        yield recorder


async def _post_as_sidecar(async_client, credentials, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.post(
        BULK_COMMIT,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "POST", BULK_COMMIT, body),
        },
    )


def _admin_token(test_session) -> str:
    user = User(
        username=f"admin-{uuid.uuid4().hex[:8]}",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


class TestEveryOperationTypeHasAnMCPDecision:

    def test_every_bulk_operation_type_has_an_mcp_route(self):
        """A new operation type fails here until someone names its direct route."""
        assert set(MCP_BULK_COMMIT_OPERATION_ROUTES) == _bulk_operation_types()

    def test_every_operation_type_is_pinned_here(self):
        assert set(EXPECTED) == _bulk_operation_types()

    @pytest.mark.parametrize("op_type", sorted(EXPECTED))
    def test_each_operation_mirrors_the_expected_direct_route(self, op_type):
        route, _verdict = EXPECTED[op_type]
        assert MCP_BULK_COMMIT_OPERATION_ROUTES[op_type] == route

    @pytest.mark.parametrize("op_type", sorted(EXPECTED))
    def test_each_mirrored_route_is_registered(self, op_type):
        from main import app

        registered = {
            (method, route.path)
            for route in iter_api_routes(app.routes)
            for method in route.methods
        }
        assert MCP_BULK_COMMIT_OPERATION_ROUTES[op_type] in registered

    @pytest.mark.parametrize("op_type", sorted(EXPECTED))
    def test_the_verdict_follows_the_direct_route_allow_list(self, op_type):
        route, verdict = EXPECTED[op_type]
        assert (route in MCP_ALLOWED_ROUTES) == (verdict == "allowed")
        refused = mcp_bulk_commit_refused_operations([op_type])
        assert refused == ([] if verdict == "allowed" else [op_type])

    def test_an_operation_type_with_no_decision_is_refused(self):
        assert mcp_bulk_commit_refused_operations(["someFutureOperation", "createChannel"]) == [
            "someFutureOperation"
        ]

    def test_the_mcp_tool_advertises_exactly_the_allowed_operation_types(self):
        """``bulk_commit_channels`` lists the types it supports in its docstring,
        which is the tool description the agent reads. It must not offer one the
        server refuses, and must offer every one it allows."""
        tree = ast.parse(MCP_TOOLS_CHANNELS.read_text())
        docstrings = [
            ast.get_docstring(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "bulk_commit_channels"
        ]
        assert len(docstrings) == 1
        match = re.search(r"Supported operation types:(.*?)\.\n", docstrings[0], re.S)
        assert match is not None, docstrings[0]
        advertised = {name.strip() for name in match.group(1).split(",")}
        assert advertised == set(ALLOWED)


class TestTheSidecarIsRefusedOperationsOffItsAllowList:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("validate_only", [False, True], ids=["apply", "validate-only"])
    @pytest.mark.parametrize("op_type", REFUSED)
    async def test_refused_operation_type(
        self, async_client, sidecar, executor, op_type, validate_only
    ):
        response = await _post_as_sidecar(
            async_client,
            sidecar.credentials,
            {"operations": [OPERATIONS[op_type]], "validateOnly": validate_only},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert op_type in detail
        assert "MCP service principal" in detail
        executor.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("op_type", ALLOWED)
    async def test_allowed_operation_type_reaches_the_executor(
        self, async_client, sidecar, executor, op_type
    ):
        response = await _post_as_sidecar(
            async_client,
            sidecar.credentials,
            {"operations": [OPERATIONS[op_type]], "validateOnly": True},
        )
        assert response.status_code == 200, response.text
        executor.assert_awaited_once()
        submitted = executor.await_args.args[0]
        assert [op.type for op in submitted.operations] == [op_type]

    @pytest.mark.asyncio
    async def test_one_refused_operation_refuses_the_whole_batch(
        self, async_client, sidecar, executor
    ):
        operations = [OPERATIONS[op] for op in ALLOWED] + [OPERATIONS["clearStreamStats"]]
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, {"operations": operations}
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert "clearStreamStats" in detail
        for op_type in ALLOWED:
            assert op_type not in detail
        executor.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_refused_in_every_posture(
        self, async_client, sidecar, executor, posture
    ):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(
            async_client,
            sidecar.credentials,
            {"operations": [OPERATIONS["clearStreamStats"]]},
        )
        assert response.status_code == 403, response.text
        assert "clearStreamStats" in response.json()["detail"]
        executor.assert_not_called()

    @pytest.mark.asyncio
    async def test_staged_probe_stats_clear_leaves_probe_stats_in_place(
        self, async_client, test_session, sidecar
    ):
        """The bead's own case, unpatched."""
        test_session.add_all([
            StreamStats(stream_id=21, stream_name="Stream A"),
            StreamStats(stream_id=22, stream_name="Stream B"),
        ])
        test_session.commit()

        response = await _post_as_sidecar(
            async_client,
            sidecar.credentials,
            {"operations": [OPERATIONS["clearStreamStats"]]},
        )
        assert response.status_code == 403, response.text
        assert "job_id" not in response.json()

        test_session.expire_all()
        remaining = sorted(
            row.stream_id
            for row in test_session.query(StreamStats).filter(StreamStats.stream_id.in_([21, 22]))
        )
        assert remaining == [21, 22]


class TestHumanCallersAreUnaffected:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("op_type", REFUSED)
    async def test_admin_reaches_the_executor(
        self, async_client, test_session, sidecar, executor, op_type
    ):
        response = await async_client.post(
            BULK_COMMIT,
            json={"operations": [OPERATIONS[op_type]], "validateOnly": True},
            headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        executor.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_anonymous_caller_with_auth_disabled_reaches_the_executor(
        self, async_client, sidecar, executor
    ):
        sidecar.set_posture("auth-disabled")
        response = await async_client.post(
            BULK_COMMIT,
            json={"operations": [OPERATIONS["clearStreamStats"]], "validateOnly": True},
        )
        assert response.status_code == 200, response.text
        executor.assert_awaited_once()
