"""delete_channel_group(delete_channels=True) never deletes channels of a group
that survives (bead enhancedchannelmanager-hjtln.11).

The tool used to list the group's channels and DELETE each one, and only then
call the group delete. For a group with an M3U account association the backend
only HIDES the group, so the operator lost the channels and kept the group.

The backend route now owns the whole operation behind its association guard
(``DELETE /api/channel-groups/{id}?delete_channels=true``). These tests pin that
the tool hands the operation to that route instead of deleting channels itself,
and that it reports what the route says happened.
"""
import pytest
from unittest.mock import AsyncMock, patch


def _make_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_groups import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(delete_body, group_list=(), **args):
    mcp = _make_mcp()
    calls = []

    async def call_endpoint(endpoint, **kwargs):
        calls.append((endpoint.name, kwargs))
        if endpoint.name == "groups_delete":
            return delete_body
        if endpoint.name == "groups_list":
            return list(group_list)
        raise AssertionError(f"unexpected endpoint {endpoint.name}")

    client = AsyncMock()
    client.call_endpoint.side_effect = call_endpoint
    with patch("tools.channel_groups.get_ecm_client", return_value=client):
        result = await mcp.call_tool("delete_channel_group", {"group_id": 42, **args})
    return result[0][0].text, calls


class TestTheRouteOwnsTheChannelDeletes:

    @pytest.mark.asyncio
    async def test_the_tool_deletes_no_channel_itself(self):
        _text, calls = await _call(
            {"status": "deleted", "channels_moved": 0, "channels_deleted": 3},
            delete_channels=True,
        )

        names = [name for name, _ in calls]
        assert "channels_delete" not in names
        assert "channels_list" not in names
        delete_call = next(kw for name, kw in calls if name == "groups_delete")
        assert delete_call["query"] == {"delete_channels": True}

    @pytest.mark.asyncio
    async def test_without_delete_channels_no_query_is_sent(self):
        _text, calls = await _call({"status": "deleted", "channels_moved": 2})

        delete_call = next(kw for name, kw in calls if name == "groups_delete")
        assert not delete_call.get("query")

    @pytest.mark.asyncio
    async def test_an_associated_group_reports_that_its_channels_were_kept(self):
        text, _calls = await _call(
            {
                "status": "hidden",
                "message": (
                    "Group hidden, not deleted: it is associated with M3U account "
                    "'HD Homerun'. Dispatcharr does not delete a group that an M3U "
                    "account is associated with. It can be deleted once no M3U "
                    "account is associated with it. Its channels were not deleted: "
                    "ECM deletes a group's channels only when it deletes the group itself."
                ),
                "channels_deleted": 0,
            },
            delete_channels=True,
        )

        assert "HD Homerun" in text
        assert "channels were not deleted" in text.lower()

    @pytest.mark.asyncio
    async def test_hidden_answer_from_an_older_backend_still_says_channels_kept(self):
        """An older route has no message about the channels; the tool adds it."""
        text, _calls = await _call({"status": "hidden"}, delete_channels=True)

        assert "channels were not deleted" in text.lower()

    @pytest.mark.asyncio
    async def test_a_deleted_group_reports_the_routes_count(self):
        text, _calls = await _call(
            {"status": "deleted", "channels_moved": 0, "channels_deleted": 3},
            delete_channels=True,
        )

        assert "deleted with 3 channels" in text

    @pytest.mark.asyncio
    async def test_the_group_delete_gets_the_long_timeout(self):
        """Deleting or moving a large group's channels is one request per
        channel; the 30s default ran out while the backend kept going."""
        from ecm_client import LONG_TIMEOUT

        for args in ({"delete_channels": True}, {}):
            _text, calls = await _call({"status": "deleted", "channels_moved": 0}, **args)
            delete_call = next(kw for name, kw in calls if name == "groups_delete")
            assert delete_call["timeout"] == LONG_TIMEOUT

    @pytest.mark.asyncio
    async def test_moved_channels_are_reported_alongside_the_deleted_count(self):
        """A member that could not be re-read is moved, not deleted; say so."""
        text, _calls = await _call(
            {"status": "deleted", "channels_moved": 1, "channels_deleted": 3},
            delete_channels=True,
        )

        assert "deleted with 3 channels" in text
        assert "1" in text and "moved" in text.lower()

    @pytest.mark.asyncio
    async def test_a_plain_delete_reports_the_moved_count(self):
        text, _calls = await _call({"status": "deleted", "channels_moved": 4})

        assert "moved 4" in text.lower()

    @pytest.mark.asyncio
    async def test_no_moves_no_moved_clause(self):
        text, _calls = await _call(
            {"status": "deleted", "channels_moved": 0, "channels_deleted": 3},
            delete_channels=True,
        )

        assert "moved" not in text.lower()

    @pytest.mark.asyncio
    async def test_an_older_backend_that_moved_the_channels_says_moved(self):
        """A backend without the parameter reparents instead; say so, truthfully."""
        text, _calls = await _call(
            {"status": "deleted", "channels_moved": 3}, delete_channels=True,
        )

        assert "moved" in text.lower()
        assert "deleted with 3 channels" not in text
