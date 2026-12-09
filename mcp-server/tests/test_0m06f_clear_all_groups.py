"""clear_auto_created(all_groups=True) resolves and sends explicit group ids.

enhancedchannelmanager-0m06f.8.4. The backend route
``POST /api/channels/clear-auto-created`` requires a non-empty ``group_ids``
list: an omitted field is a 422 and an empty list is a 400 (pinned against the
real route in backend/tests/routers/test_hbjuu_clear_flags_contract.py). The
all-groups path used to send ``body={}`` and so always failed.

The fake backend below enforces that same request contract, so a tool that
sends an omitted or empty ``group_ids`` fails here the way it fails live.
Upstream data is synthetic.
"""

import re
from unittest.mock import AsyncMock, patch

import pytest

from _endpoint_contracts import ENDPOINTS
from server import mcp
from tools import _guardrails


class _BackendRejected(RuntimeError):
    """Stands in for the ecm_client HTTP error on a 4xx from the route."""


def _text(result):
    return result[0][0].text


def _token(result):
    match = re.search(r"confirm_token='([^']+)'", _text(result))
    assert match, _text(result)
    return match.group(1)


class _FakeBackend:
    """Enumerates channels and applies the real route's group_ids contract."""

    def __init__(self, channels):
        self.channels = [dict(c) for c in channels]
        self.clear_bodies: list[dict] = []

    async def call_endpoint(self, endpoint, **kwargs):
        if endpoint is ENDPOINTS["channels_list"]:
            return {"results": [dict(c) for c in self.channels], "next": None}
        if endpoint is ENDPOINTS["channels_clear_auto_created"]:
            body = kwargs.get("body")
            self.clear_bodies.append(body)
            if not isinstance(body, dict) or "group_ids" not in body:
                raise _BackendRejected("POST /api/channels/clear-auto-created failed: HTTP 422")
            groups = set(body["group_ids"])
            if not groups:
                raise _BackendRejected("POST /api/channels/clear-auto-created failed: HTTP 400")
            updated = 0
            for ch in self.channels:
                if ch.get("auto_created") and ch.get("channel_group_id") in groups:
                    ch["auto_created"] = False
                    ch["auto_created_by"] = None
                    updated += 1
            return {"status": "ok", "updated_count": updated, "failed_channels": []}
        raise AssertionError(f"unexpected endpoint {endpoint.name}")


def _client(backend):
    client = AsyncMock()
    client.call_endpoint.side_effect = backend.call_endpoint
    return client


_CHANNELS = [
    {"id": 11, "name": "A", "auto_created": True, "auto_created_by": 4, "channel_group_id": 7},
    {"id": 12, "name": "B", "auto_created": True, "auto_created_by": 4, "channel_group_id": 3},
    {"id": 13, "name": "C", "auto_created": True, "auto_created_by": 4, "channel_group_id": 7},
    {"id": 14, "name": "Manual", "auto_created": False, "auto_created_by": None, "channel_group_id": 9},
]


@pytest.mark.asyncio
async def test_all_groups_confirm_sends_resolved_group_ids_and_clears_flags():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        result = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    # Only the groups holding auto-created channels; never the manual-only group 9.
    assert backend.clear_bodies == [{"group_ids": [3, 7]}]
    assert _text(result) == (
        "Cleared auto-created flags from 3 channel(s) across all groups (2 groups). "
        "No channels were deleted."
    )
    # Flags cleared, every channel still present.
    assert [c["id"] for c in backend.channels] == [11, 12, 13, 14]
    assert all(c["auto_created"] is False for c in backend.channels)


@pytest.mark.asyncio
async def test_all_groups_preview_shows_resolved_groups_and_channels_without_mutating():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    text = _text(preview)
    assert backend.clear_bodies == []
    assert "3 channel(s)" in text
    assert "2 group(s)" in text
    assert "group_ids [3, 7]" in text
    assert "channel ids [11, 12, 13]" in text
    assert "No channels will be deleted" in text
    assert "all_groups=True" in text and "confirm_token='v3-" in text
    # The old dead-end advice must be gone: all_groups now applies.
    assert "requires explicit group_ids" not in text


@pytest.mark.asyncio
async def test_all_groups_with_no_auto_created_channels_returns_message_without_token_or_call():
    backend = _FakeBackend([
        {"id": 14, "name": "Manual", "auto_created": False, "channel_group_id": 9},
    ])
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        result = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    text = _text(result)
    assert "No auto-created channels" in text
    assert "confirm_token" not in text
    assert backend.clear_bodies == []


@pytest.mark.asyncio
async def test_all_groups_ungrouped_auto_created_channels_are_reported_not_targeted():
    """The route can only address channels by group. An auto-created channel
    with no group cannot be cleared through it, so the preview must not count
    it as a target, and must say it is left alone."""
    backend = _FakeBackend([
        {"id": 11, "name": "A", "auto_created": True, "channel_group_id": 7},
        {"id": 15, "name": "Loose", "auto_created": True, "channel_group_id": None},
    ])
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        result = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    assert "1 channel(s)" in _text(preview)
    assert "channel ids [11]" in _text(preview)
    assert "1 auto-created channel(s) with no group" in _text(preview)
    assert backend.clear_bodies == [{"group_ids": [7]}]
    assert "Cleared auto-created flags from 1 channel(s)" in _text(result)


@pytest.mark.asyncio
async def test_all_groups_only_ungrouped_channels_returns_message_without_call():
    backend = _FakeBackend([
        {"id": 15, "name": "Loose", "auto_created": True, "channel_group_id": None},
    ])
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        result = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    text = _text(result)
    assert "No auto-created channels" in text
    assert "1 auto-created channel(s) with no group" in text
    assert "confirm_token" not in text
    assert backend.clear_bodies == []


@pytest.mark.asyncio
async def test_all_groups_drift_since_preview_refuses_without_mutation():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        backend.channels.append(
            {"id": 16, "name": "New", "auto_created": True, "channel_group_id": 8}
        )
        stale = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    assert backend.clear_bodies == []
    assert "did not match" in _text(stale)
    # The fresh preview shows the newly resolved group set.
    assert "group_ids [3, 7, 8]" in _text(stale)


@pytest.mark.asyncio
async def test_all_groups_token_is_single_use():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        args = {"all_groups": True, "confirm_token": _token(preview)}
        await mcp.call_tool("clear_auto_created", args)
        # Restore flags so the replay resolves the same target set: only the
        # ledger's single-use rule can refuse it.
        for ch in backend.channels:
            if ch["id"] != 14:
                ch["auto_created"] = True
        replay = await mcp.call_tool("clear_auto_created", args)

    assert len(backend.clear_bodies) == 1
    assert "already used" in _text(replay)


@pytest.mark.asyncio
async def test_all_groups_expired_token_does_not_mutate():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        with patch.object(_guardrails.time, "time", return_value=1_800_000_000):
            preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        with patch.object(_guardrails.time, "time", return_value=1_800_000_301):
            result = await mcp.call_tool(
                "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
            )

    assert backend.clear_bodies == []
    assert "expired" in _text(result)


@pytest.mark.asyncio
async def test_all_groups_token_cannot_confirm_a_group_scoped_call_and_vice_versa():
    """A token minted for one resolved channel set only confirms that set.
    Here the scopes resolve differently, so cross-use is refused."""
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        all_preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        crossed = await mcp.call_tool(
            "clear_auto_created", {"group_ids": [3], "confirm_token": _token(all_preview)}
        )

    assert backend.clear_bodies == []
    assert "did not match" in _text(crossed)


@pytest.mark.asyncio
async def test_discovery_describes_working_all_groups_apply():
    tool = next(t for t in await mcp.list_tools() if t.name == "clear_auto_created")
    description = " ".join(tool.description.split())
    assert "requires explicit group_ids" not in description
    assert "all_groups=True" in description
    assert "does not delete channels" in description
    assert tool.annotations.destructiveHint is True
