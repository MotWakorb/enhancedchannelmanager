"""bead enhancedchannelmanager-eh1s2: a non-admin cannot reach an admin-only
write through the Edit Mode bulk commit.

THE QUESTION
------------

Edit Mode's "Reset probe status" does not call ``POST /api/stream-stats/clear``.
It stages a ``clearStreamStats`` operation that is applied later through
``POST /api/channels/bulk-commit``. Since bead 5k016 the direct probe and
clear-stats routes refuse a non-admin, so the staged path must refuse one too,
or the UI gate added in n9vo6 is only cosmetic. The same holds for every other
operation type bulk commit can apply: each has its own admin-only direct route.

THE ANSWER
----------

``POST /api/channels/bulk-commit`` is the only route that runs
``_run_bulk_commit`` and it carries ``RequireAdminIfEnabled``, so a non-admin
is refused the whole request, every operation type, before any operation is
parsed into work. This file pins that per operation type, in both the
validate-only and the apply shape, and fails when a new operation type is
added without being listed here, so whoever adds one has to say which direct
route it mirrors.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware and the real admin
dependency. Humans authenticate with real JWTs for real ``User`` rows; only
the auth-settings posture is pinned. ``_run_bulk_commit`` is replaced with a
recorder, so a refusal is proved by the recorder staying empty, and the admin
control proves each payload is a valid request that would otherwise reach it.
"""

from types import SimpleNamespace
from typing import Literal, Union, get_args, get_origin
from unittest.mock import AsyncMock, patch
import uuid

import pytest

from auth.tokens import create_access_token
from models import StreamStats, User
from routers import channels as channels_router


BULK_COMMIT = "/api/channels/bulk-commit"


# operation type -> (a valid operation, the admin-only direct route it mirrors)
OPERATIONS = {
    "updateChannel": (
        {"type": "updateChannel", "channelId": 11, "data": {"name": "Renamed"}},
        ("PATCH", "/api/channels/11", {"name": "Renamed"}),
    ),
    "addStreamToChannel": (
        {"type": "addStreamToChannel", "channelId": 11, "streamId": 21},
        ("POST", "/api/channels/11/add-stream", {"stream_id": 21}),
    ),
    "removeStreamFromChannel": (
        {"type": "removeStreamFromChannel", "channelId": 11, "streamId": 21},
        ("POST", "/api/channels/11/remove-stream", {"stream_id": 21}),
    ),
    "reorderChannelStreams": (
        {"type": "reorderChannelStreams", "channelId": 11, "streamIds": [21, 22]},
        ("POST", "/api/channels/11/reorder-streams", {"stream_ids": [21, 22]}),
    ),
    "bulkAssignChannelNumbers": (
        {
            "type": "bulkAssignChannelNumbers",
            "channelIds": [11],
            "startingNumber": 500,
            "expectedNumbers": {"11": 5},
        },
        ("POST", "/api/channels/assign-numbers", {"channel_ids": [11], "starting_number": 500}),
    ),
    "createChannel": (
        {"type": "createChannel", "tempId": -1, "name": "New Channel"},
        ("POST", "/api/channels", {"name": "New Channel"}),
    ),
    "deleteChannel": (
        {"type": "deleteChannel", "channelId": 11},
        ("DELETE", "/api/channels/11", None),
    ),
    "createGroup": (
        {"type": "createGroup", "name": "New Group"},
        ("POST", "/api/channel-groups", {"name": "New Group"}),
    ),
    "deleteChannelGroup": (
        {"type": "deleteChannelGroup", "groupId": 31},
        ("DELETE", "/api/channel-groups/31", None),
    ),
    "renameChannelGroup": (
        {"type": "renameChannelGroup", "groupId": 31, "newName": "Renamed Group"},
        ("PATCH", "/api/channel-groups/31", {"name": "Renamed Group"}),
    ),
    "setProfileMembership": (
        {"type": "setProfileMembership", "profileId": 41, "channelId": 11, "enabled": False},
        ("PATCH", "/api/channel-profiles/41/channels/11", {"enabled": False}),
    ),
    "restoreChannelGroup": (
        {"type": "restoreChannelGroup", "groupId": 31},
        ("POST", "/api/channel-groups/31/restore", None),
    ),
    "clearStreamStats": (
        {"type": "clearStreamStats", "streamIds": [21, 22]},
        ("POST", "/api/stream-stats/clear", {"stream_ids": [21, 22]}),
    ),
}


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


def _posture(require_auth: bool):
    return SimpleNamespace(require_auth=require_auth, setup_complete=True)


@pytest.fixture
def auth_enabled():
    settings = _posture(True)
    with (
        patch("main.get_auth_settings", return_value=settings),
        patch("auth.dependencies.get_auth_settings", return_value=settings),
    ):
        yield


@pytest.fixture
def executor():
    """Record every call into the bulk-commit work function."""
    recorder = AsyncMock(return_value={"success": True, "operationsApplied": 0, "operationsFailed": 0})
    with patch.object(channels_router, "_run_bulk_commit", recorder):
        yield recorder


def _token_for(test_session, *, is_admin: bool) -> str:
    user = User(
        username=f"{'admin' if is_admin else 'viewer'}-{uuid.uuid4().hex[:8]}",
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_every_bulk_operation_type_is_covered_here():
    """A new operation type has to be added to OPERATIONS with its direct route."""
    assert _bulk_operation_types() == set(OPERATIONS)


@pytest.mark.parametrize("op_type", sorted(OPERATIONS))
@pytest.mark.parametrize("validate_only", [False, True], ids=["apply", "validate-only"])
@pytest.mark.asyncio
async def test_non_admin_bulk_commit_is_refused_for_every_operation_type(
    async_client, test_session, auth_enabled, executor, op_type, validate_only
):
    operation, _direct = OPERATIONS[op_type]
    response = await async_client.post(
        BULK_COMMIT,
        json={"operations": [operation], "validateOnly": validate_only},
        headers=_bearer(_token_for(test_session, is_admin=False)),
    )
    assert response.status_code == 403, response.text
    assert "job_id" not in response.json()
    executor.assert_not_called()


@pytest.mark.parametrize("op_type", sorted(OPERATIONS))
@pytest.mark.asyncio
async def test_admin_bulk_commit_reaches_the_executor_for_every_operation_type(
    async_client, test_session, auth_enabled, executor, op_type
):
    """The control: each payload above is a valid request, so the refusal is the gate."""
    operation, _direct = OPERATIONS[op_type]
    response = await async_client.post(
        BULK_COMMIT,
        json={"operations": [operation], "validateOnly": True},
        headers=_bearer(_token_for(test_session, is_admin=True)),
    )
    assert response.status_code == 200, response.text
    executor.assert_awaited_once()
    submitted = executor.await_args.args[0]
    assert [op.type for op in submitted.operations] == [op_type]


@pytest.mark.parametrize("op_type", sorted(OPERATIONS))
@pytest.mark.asyncio
async def test_the_mirrored_direct_route_is_admin_only(
    async_client, test_session, auth_enabled, executor, op_type
):
    """Each operation type mirrors a direct route that also refuses a non-admin."""
    _operation, (method, path, body) = OPERATIONS[op_type]
    kwargs = {"headers": _bearer(_token_for(test_session, is_admin=False))}
    if body is not None:
        kwargs["json"] = body
    response = await async_client.request(method, path, **kwargs)
    assert response.status_code == 403, (method, path, response.text)


@pytest.mark.asyncio
async def test_non_admin_staged_probe_status_reset_leaves_probe_stats_in_place(
    async_client, test_session, auth_enabled
):
    """The bead's own case, unpatched: Edit Mode's staged "Reset probe status"
    from a non-admin deletes no probe stats."""
    test_session.add_all([
        StreamStats(stream_id=21, stream_name="Stream A"),
        StreamStats(stream_id=22, stream_name="Stream B"),
    ])
    test_session.commit()

    response = await async_client.post(
        BULK_COMMIT,
        json={"operations": [{"type": "clearStreamStats", "streamIds": [21, 22]}]},
        headers=_bearer(_token_for(test_session, is_admin=False)),
    )
    assert response.status_code == 403, response.text

    test_session.expire_all()
    remaining = sorted(
        row.stream_id
        for row in test_session.query(StreamStats).filter(StreamStats.stream_id.in_([21, 22]))
    )
    assert remaining == [21, 22]
