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

    def __init__(self, channels, groups=None, fail_ids=(), groups_error=None):
        self.channels = [dict(c) for c in channels]
        self.clear_bodies: list[dict] = []
        # ``GET /api/channel-groups`` returns a bare list of group objects
        # (backend/routers/channel_groups.py get_channel_groups), hidden groups
        # excluded. ``None`` means the fake serves the default name table.
        self.groups = _GROUPS if groups is None else groups
        self.groups_error = groups_error
        self.group_list_calls = 0
        # Channels whose per-channel update fails inside the route.
        self.fail_ids = set(fail_ids)

    async def call_endpoint(self, endpoint, **kwargs):
        if endpoint is ENDPOINTS["channels_list"]:
            return {"results": [dict(c) for c in self.channels], "next": None}
        if endpoint is ENDPOINTS["groups_list"]:
            self.group_list_calls += 1
            if self.groups_error is not None:
                raise self.groups_error
            return [dict(g) for g in self.groups]
        if endpoint is ENDPOINTS["channels_clear_auto_created"]:
            body = kwargs.get("body")
            self.clear_bodies.append(body)
            if not isinstance(body, dict) or "group_ids" not in body:
                raise _BackendRejected("POST /api/channels/clear-auto-created failed: HTTP 422")
            groups = set(body["group_ids"])
            if not groups:
                raise _BackendRejected("POST /api/channels/clear-auto-created failed: HTTP 400")
            # Mirrors the route's response shape (backend/routers/channels.py
            # clear_auto_created_flag): failed_channels carries the channel
            # summary plus a sanitized ``error`` string per failure.
            updated, failed = [], []
            for ch in self.channels:
                if ch.get("auto_created") and ch.get("channel_group_id") in groups:
                    summary = {
                        "id": ch["id"],
                        "name": ch.get("name"),
                        "channel_number": ch.get("channel_number"),
                        "channel_group_id": ch.get("channel_group_id"),
                    }
                    if ch["id"] in self.fail_ids:
                        failed.append({**summary, "error": "Failed to clear auto_created flag: upstream 500"})
                        continue
                    ch["auto_created"] = False
                    ch["auto_created_by"] = None
                    updated.append(summary)
            return {
                "status": "ok",
                "message": f"Cleared auto_created flag from {len(updated)} channel(s)",
                "updated_count": len(updated),
                "updated_channels": updated[:20],
                "failed_channels": failed,
                "journalRowsUnwritten": 0,
            }
        raise AssertionError(f"unexpected endpoint {endpoint.name}")


def _client(backend):
    client = AsyncMock()
    client.call_endpoint.side_effect = backend.call_endpoint
    return client


_GROUPS = [
    {"id": 3, "name": "Sports", "channel_count": 1},
    {"id": 7, "name": "News", "channel_count": 2},
    {"id": 9, "name": "Manual Only", "channel_count": 1},
]

_CHANNELS = [
    {"id": 11, "name": "CNN", "channel_number": 201, "auto_created": True,
     "auto_created_by": 4, "channel_group_id": 7},
    {"id": 12, "name": "ESPN", "channel_number": 101.0, "auto_created": True,
     "auto_created_by": 4, "channel_group_id": 3},
    {"id": 13, "name": "BBC News", "channel_number": 202, "auto_created": True,
     "auto_created_by": 4, "channel_group_id": 7},
    {"id": 14, "name": "Manual", "channel_number": 300, "auto_created": False,
     "auto_created_by": None, "channel_group_id": 9},
]


def _assert_no_ids(text, *ids):
    """Operator-facing text names things; it never prints id numbers."""
    for needle in ("group_ids", "channel ids", "(id ", "id="):
        assert needle not in text, (needle, text)
    # Counts ("3 channel(s)", "2 groups") and the token are numbers, not ids.
    bare = re.sub(r"confirm_token='[^']*'", "", text)
    bare = re.sub(r"\b\d+ (?:channel|group|auto-created)\w*(?:\(s\))?", "", bare)
    for i in ids:
        assert not re.search(rf"(?<![\w.#]){i}(?![\w.])", bare), (i, text)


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
    assert "(Sports, News)" in text
    assert "Channels: #101 ESPN, #201 CNN, #202 BBC News." in text
    _assert_no_ids(text, 3, 7, 11, 12, 13)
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
    assert "Channels: A." in _text(preview)
    assert "1 auto-created channel(s) with no group (Loose)" in _text(preview)
    _assert_no_ids(_text(preview), 7, 11, 15)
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
    assert "1 auto-created channel(s) with no group (Loose)" in text
    _assert_no_ids(text, 15)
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
    assert "(Sports, News, 1 group whose name couldn't be looked up)" in _text(stale)
    _assert_no_ids(_text(stale), 3, 7, 8, 16)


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


# ---------------------------------------------------------------------------
# Group names in the preview, and per-channel failures in the result
# (0m06f.8.4 follow-ups a and b).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_groups_preview_names_each_resolved_group_without_ids():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    text = _text(preview)
    assert "(Sports, News)" in text
    _assert_no_ids(text, 3, 7)
    # The manual-only group is not a target, so it is not named.
    assert "Manual Only" not in text
    # One list call resolves every name: no per-group lookups.
    assert backend.group_list_calls == 1
    assert backend.clear_bodies == []


@pytest.mark.asyncio
async def test_group_scoped_preview_names_each_requested_group_without_ids():
    backend = _FakeBackend(_CHANNELS)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"group_ids": [7, 3]})

    text = _text(preview)
    assert "across 2 group(s) (Sports, News)" in text
    assert "Channels: #101 ESPN, #201 CNN, #202 BBC News." in text
    _assert_no_ids(text, 3, 7, 11, 12, 13)
    assert backend.group_list_calls == 1
    assert backend.clear_bodies == []


@pytest.mark.asyncio
async def test_preview_counts_a_group_the_list_does_not_name_without_printing_its_id():
    """A hidden group is absent from GET /api/channel-groups; the preview
    still renders and says one group's name could not be looked up."""
    backend = _FakeBackend(_CHANNELS, groups=[{"id": 3, "name": "Sports"}])
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        result = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    text = _text(preview)
    assert "(Sports, 1 group whose name couldn't be looked up)" in text
    _assert_no_ids(text, 3, 7)
    # The fallback does not weaken the gate: the preview's token still confirms.
    assert backend.clear_bodies == [{"group_ids": [3, 7]}]
    assert "Cleared auto-created flags from 3 channel(s)" in _text(result)


@pytest.mark.asyncio
async def test_preview_survives_a_failed_group_name_lookup():
    backend = _FakeBackend(
        _CHANNELS, groups_error=_BackendRejected("GET /api/channel-groups failed: HTTP 500")
    )
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        scoped = await mcp.call_tool("clear_auto_created", {"group_ids": [3]})

    for text in (_text(preview), _text(scoped)):
        assert text.startswith("Preview:"), text
        assert "confirm_token='v3-" in text
        assert "couldn't be looked up" in text
    assert "(2 groups whose names couldn't be looked up)" in _text(preview)
    assert "(1 group whose name couldn't be looked up)" in _text(scoped)
    _assert_no_ids(_text(preview), 3, 7)
    _assert_no_ids(_text(scoped), 3)
    assert backend.clear_bodies == []


@pytest.mark.asyncio
async def test_preview_ignores_a_malformed_group_list():
    backend = _FakeBackend(_CHANNELS, groups=[{"id": 3}, "junk", {"id": "7", "name": "X"}])
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    assert "(2 groups whose names couldn't be looked up)" in _text(preview)
    _assert_no_ids(_text(preview), 3, 7)


@pytest.mark.asyncio
async def test_preview_bounds_the_named_group_list_at_fifty():
    channels = [
        {"id": 1000 + g, "name": f"C{g}", "auto_created": True, "channel_group_id": g}
        for g in range(1, 56)
    ]
    groups = [{"id": g, "name": f"G{g}"} for g in range(1, 56)]
    backend = _FakeBackend(channels, groups=groups)
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})

    text = _text(preview)
    assert "G50 (+5 more)" in text
    assert "G51" not in text
    _assert_no_ids(text, 50)


@pytest.mark.asyncio
async def test_all_groups_result_reports_failed_channels_and_does_not_claim_full_success():
    backend = _FakeBackend(_CHANNELS, fail_ids={13})
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        result = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    text = _text(result)
    assert text.startswith("Partially cleared"), text
    assert "Cleared auto-created flags from 2 channel(s)" in text
    assert "1 channel(s) failed and still carry auto-created flags: #202 BBC News." in text
    _assert_no_ids(text, 13)
    assert "First error: Failed to clear auto_created flag: upstream 500" in text
    assert "No channels were deleted." in text
    assert backend.group_list_calls == 1  # preview only; confirm does no name lookup


@pytest.mark.asyncio
async def test_group_scoped_result_reports_failed_channels_and_does_not_claim_full_success():
    backend = _FakeBackend(_CHANNELS, fail_ids={11, 13})
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"group_ids": [7]})
        result = await mcp.call_tool(
            "clear_auto_created", {"group_ids": [7], "confirm_token": _token(preview)}
        )

    text = _text(result)
    assert text.startswith("Partially cleared"), text
    assert "Cleared auto-created flags from 0 channel(s) in 1 group" in text
    assert (
        "2 channel(s) failed and still carry auto-created flags: #201 CNN, #202 BBC News."
    ) in text
    _assert_no_ids(text, 11, 13)


@pytest.mark.asyncio
async def test_result_bounds_the_failed_channel_list():
    channels = [
        {"id": 1000 + i, "name": f"C{i:02d}", "auto_created": True, "channel_group_id": 7}
        for i in range(1, 26)
    ]
    backend = _FakeBackend(channels, fail_ids=set(range(1001, 1026)))
    with patch("tools.channels.get_ecm_client", return_value=_client(backend)):
        preview = await mcp.call_tool("clear_auto_created", {"all_groups": True})
        result = await mcp.call_tool(
            "clear_auto_created", {"all_groups": True, "confirm_token": _token(preview)}
        )

    text = _text(result)
    assert "25 channel(s) failed" in text
    assert "C20 (+5 more)" in text
    assert "C21" not in text
    _assert_no_ids(text, 1001, 1020)


@pytest.mark.asyncio
async def test_result_names_a_failed_channel_whose_summary_lacks_a_name():
    backend = _FakeBackend(_CHANNELS)
    real = backend.call_endpoint

    async def _nameless(endpoint, **kwargs):
        if endpoint is ENDPOINTS["channels_clear_auto_created"]:
            return {"updated_count": 0, "failed_channels": [
                {"id": 99, "name": None, "channel_number": None, "error": "boom"},
                {"id": 98, "name": "Named", "channel_number": 7.5, "error": "boom"},
            ]}
        return await real(endpoint, **kwargs)

    client = AsyncMock()
    client.call_endpoint.side_effect = _nameless
    with patch("tools.channels.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("clear_auto_created", {"group_ids": [3]})
        result = await mcp.call_tool(
            "clear_auto_created", {"group_ids": [3], "confirm_token": _token(preview)}
        )

    text = _text(result)
    assert "#7.5 Named, 1 channel whose name couldn't be looked up" in text
    _assert_no_ids(text, 98, 99)


@pytest.mark.asyncio
async def test_unrecognized_clear_response_is_not_reported_as_success():
    backend = _FakeBackend(_CHANNELS)
    real = backend.call_endpoint

    async def _list_response(endpoint, **kwargs):
        if endpoint is ENDPOINTS["channels_clear_auto_created"]:
            return ["unexpected"]
        return await real(endpoint, **kwargs)

    client = AsyncMock()
    client.call_endpoint.side_effect = _list_response
    with patch("tools.channels.get_ecm_client", return_value=client):
        preview = await mcp.call_tool("clear_auto_created", {"group_ids": [3]})
        result = await mcp.call_tool(
            "clear_auto_created", {"group_ids": [3], "confirm_token": _token(preview)}
        )

    text = _text(result)
    assert "outcome is unknown" in text
    assert not text.startswith("Cleared")
