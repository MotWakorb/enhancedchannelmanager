"""A group's channels are deleted only when the group itself will be deleted.

Bead ``enhancedchannelmanager-hjtln.11``. The MCP ``delete_channel_group`` tool
with ``delete_channels=True`` used to delete the group's channels FIRST, one
``DELETE /api/channels/{id}`` at a time, and only then call
``DELETE /api/channel-groups/{id}``. For a group with an M3U account association
that call does not delete anything: ECM hides the group, because Dispatcharr
refuses to delete an associated group. The operator lost every channel and kept
the group.

The fix moves the whole operation into the route, behind the guard:
``DELETE /api/channel-groups/{id}?delete_channels=true`` runs the association
check FIRST and deletes channels only on the path that goes on to delete the
group. These tests pin that ordering on both sides of the guard, the journal
trail for the deletions, and the admin gate the per-channel delete route
already had.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from models import HiddenChannelGroup

GROUP_ID = 42


def _client(members=((10, "Ten", 110), (11, "Eleven", 111)), settings=None):
    """Group 42 holds ``members``; 'Default Group' (id 1) is the move target."""
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = settings or {}
    client.get_channel_groups.return_value = [
        {"id": 1, "name": "Default Group"},
        {"id": GROUP_ID, "name": "Sports"},
    ]
    live_group = {cid: GROUP_ID for cid, _name, _number in members}

    async def _get_channels(page=1, page_size=500):
        # Live, like Dispatcharr: a deleted channel is no longer listed.
        rows = [
            {"id": cid, "name": name, "channel_number": number,
             "channel_group_id": live_group[cid]}
            for cid, name, number in members
            if cid in live_group
        ]
        return {"results": rows, "count": len(rows), "next": None}

    client.get_channels.side_effect = _get_channels

    async def _get_channel(channel_id):
        if channel_id not in live_group:
            raise httpx.HTTPStatusError(
                "404",
                request=httpx.Request("GET", "http://dispatcharr/x"),
                response=httpx.Response(404, request=httpx.Request("GET", "http://dispatcharr/x")),
            )
        return {"id": channel_id, "channel_group_id": live_group[channel_id]}

    async def _delete_channel(channel_id):
        live_group.pop(channel_id, None)

    client.get_channel.side_effect = _get_channel
    client.delete_channel.side_effect = _delete_channel
    client.update_channel.return_value = None
    client.delete_channel_group.return_value = None
    client.live_group = live_group
    return client


def _association():
    return {
        GROUP_ID: {
            "channel_group": GROUP_ID,
            "enabled": True,
            "auto_channel_sync": False,
            "m3u_account_id": 11,
            "m3u_account_name": "HD Homerun",
        }
    }


def _journal_double():
    double = MagicMock()
    double.log_entries.return_value = True
    double.log_entry.return_value = MagicMock()
    return double


def _rows(journal_double):
    rows = []
    for call in journal_double.log_entries.call_args_list:
        rows.extend(call.args[0])
    for call in journal_double.log_entry.call_args_list:
        rows.append(call.kwargs)
    return rows


class TestAnAssociatedGroupKeepsItsChannels:
    """The bead's data-loss shape: association present, delete_channels=True."""

    @pytest.mark.asyncio
    async def test_no_channel_is_deleted_and_the_answer_says_why(self, async_client, test_session):
        client = _client(settings=_association())

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "hidden"
        assert body["channels_deleted"] == 0
        client.delete_channel.assert_not_awaited()
        client.update_channel.assert_not_awaited()
        client.delete_channel_group.assert_not_awaited()
        # The reason names the association AND says the channels were kept.
        assert "HD Homerun" in body["message"]
        assert "channels were not deleted" in body["message"]
        # The group is hidden, as a delete without channels would hide it.
        assert test_session.query(HiddenChannelGroup).filter_by(group_id=GROUP_ID).count() == 1

    @pytest.mark.asyncio
    async def test_without_delete_channels_the_hidden_answer_is_unchanged(self, async_client):
        client = _client(settings=_association())

        with patch("routers.channel_groups.get_client", return_value=client):
            body = (await async_client.delete(f"/api/channel-groups/{GROUP_ID}")).json()

        assert body["status"] == "hidden"
        assert "channels were not deleted" not in body["message"]
        client.delete_channel.assert_not_awaited()


class TestADeletableGroupDeletesBoth:

    @pytest.mark.asyncio
    async def test_channels_are_deleted_then_the_group(self, async_client):
        client = _client()
        order = []
        client.delete_channel.side_effect = None

        async def _delete_channel(channel_id):
            order.append(("channel", channel_id))
            client.live_group.pop(channel_id, None)

        async def _delete_group(group_id):
            order.append(("group", group_id))

        client.delete_channel.side_effect = _delete_channel
        client.delete_channel_group.side_effect = _delete_group

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "deleted"
        assert body["channels_deleted"] == 2
        assert body["channels_moved"] == 0
        assert order == [("channel", 10), ("channel", 11), ("group", GROUP_ID)]
        # Deleted, not moved: no channel was reparented to the Default Group.
        client.update_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_every_deleted_channel_is_journalled_under_the_groups_batch(self, async_client):
        client = _client()
        journal_double = _journal_double()

        with patch("routers.channel_groups.get_client", return_value=client), \
             patch("routers.channels.journal", journal_double):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        rows = _rows(journal_double)
        deletes = [r for r in rows if r["action_type"] == "delete"]
        assert sorted(r["entity_id"] for r in deletes) == [10, 11]
        ten = next(r for r in deletes if r["entity_id"] == 10)
        assert ten["entity_name"] == "Ten"
        assert ten["before_value"]["channel_number"] == 110
        assert ten["before_value"]["channel_group_id"] == GROUP_ID
        assert [r["action_type"] for r in rows].count("group_delete") == 1
        assert len({r.get("batch_id") for r in rows}) == 1

    @pytest.mark.asyncio
    async def test_a_channel_that_left_the_group_is_not_deleted(self, async_client):
        """Delete only on positive evidence the channel is still a member."""
        client = _client()
        scan_view = client.get_channel.side_effect

        async def _reread(channel_id):
            # Listed in the group by the scan, elsewhere by the re-read.
            if channel_id == 11:
                return {"id": 11, "channel_group_id": 99}
            return await scan_view(channel_id)

        client.get_channel.side_effect = _reread

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        assert response.json()["channels_deleted"] == 1
        deleted = [c.args[0] for c in client.delete_channel.await_args_list]
        assert deleted == [10]

    @pytest.mark.asyncio
    async def test_an_unreadable_channel_is_not_deleted_on_no_evidence(self, async_client):
        """A failed re-read is not evidence of membership for a DELETE."""
        client = _client(members=((10, "Ten", 110),))
        client.get_channel.side_effect = RuntimeError("upstream timeout")

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        client.delete_channel.assert_not_awaited()
        # Not lost either: the reparent that follows moves it, as it would
        # move any member, and the answer reports a move, not a deletion.
        assert response.json()["channels_deleted"] == 0
        assert response.json()["channels_moved"] == 1

    @pytest.mark.asyncio
    async def test_a_channel_delete_failure_stops_before_the_group_delete(self, async_client):
        client = _client()
        journal_double = _journal_double()

        async def _delete_channel(channel_id):
            if channel_id == 11:
                request = httpx.Request("DELETE", "http://dispatcharr/api/channels/channels/11/")
                raise httpx.HTTPStatusError(
                    "400", request=request,
                    response=httpx.Response(400, json={"detail": "nope"}, request=request),
                )
            client.live_group.pop(channel_id, None)

        client.delete_channel.side_effect = _delete_channel

        with patch("routers.channel_groups.get_client", return_value=client), \
             patch("routers.channels.journal", journal_double):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 400, response.text
        client.delete_channel_group.assert_not_awaited()
        client.update_channel.assert_not_awaited()
        detail = response.json()["detail"]
        assert "1 of its channel(s) had already been deleted" in detail
        # The landed delete has its row even though the request failed.
        deletes = [r for r in _rows(journal_double) if r["action_type"] == "delete"]
        assert [r["entity_id"] for r in deletes] == [10]


class TestAChannelSomeoneElseDeletedIsGone:
    """A 404 on a member's DELETE means another client deleted it between the
    re-read and the DELETE. The channel is gone, which is what was asked for,
    so the operation carries on rather than aborting with the group intact."""

    @pytest.mark.asyncio
    async def test_a_404_on_a_member_delete_does_not_abort(self, async_client):
        client = _client()
        journal_double = _journal_double()

        async def _delete_channel(channel_id):
            client.live_group.pop(channel_id, None)
            if channel_id == 10:
                request = httpx.Request("DELETE", "http://dispatcharr/api/channels/channels/10/")
                raise httpx.HTTPStatusError(
                    "404", request=request,
                    response=httpx.Response(404, json={"detail": "Not found."}, request=request),
                )

        client.delete_channel.side_effect = _delete_channel

        with patch("routers.channel_groups.get_client", return_value=client), \
             patch("routers.channels.journal", journal_double):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "deleted"
        # Only the deletion THIS request made is counted and journalled.
        assert body["channels_deleted"] == 1
        client.delete_channel_group.assert_awaited_once_with(GROUP_ID)
        deletes = [r for r in _rows(journal_double) if r["action_type"] == "delete"]
        assert [r["entity_id"] for r in deletes] == [11]

    @pytest.mark.asyncio
    async def test_every_member_already_gone_is_logged_as_a_warning(self, async_client, caplog):
        """All-404 is unusual enough (another client emptied the group under
        this request) to be worth a WARNING rather than per-channel INFO."""
        import logging

        client = _client()

        async def _delete_channel(channel_id):
            client.live_group.pop(channel_id, None)
            request = httpx.Request("DELETE", f"http://dispatcharr/api/channels/channels/{channel_id}/")
            raise httpx.HTTPStatusError(
                "404", request=request, response=httpx.Response(404, request=request),
            )

        client.delete_channel.side_effect = _delete_channel

        with caplog.at_level(logging.WARNING, logger="channel_group_reparent"), \
             patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 200, response.text
        assert response.json()["channels_deleted"] == 0
        warnings = [r for r in caplog.records
                    if r.name == "channel_group_reparent" and r.levelno == logging.WARNING]
        assert any("already deleted" in r.getMessage() for r in warnings), caplog.text

    @pytest.mark.asyncio
    async def test_any_other_member_delete_failure_still_aborts(self, async_client):
        client = _client()

        async def _delete_channel(channel_id):
            request = httpx.Request("DELETE", "http://dispatcharr/api/channels/channels/10/")
            raise httpx.HTTPStatusError(
                "500", request=request, response=httpx.Response(500, request=request),
            )

        client.delete_channel.side_effect = _delete_channel

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code >= 400
        client.delete_channel_group.assert_not_awaited()


class TestDeletingChannelsNeedsAdmin:
    """The per-channel delete route is admin-only; the group route must not be
    a way around it."""

    def test_the_conditional_gate_is_the_plain_admin_gate_on_the_route(self):
        """Pin the gate itself, so swapping or dropping it fails here and not
        only in a behavioural test that a changed mock could satisfy."""
        from fastapi.routing import APIRoute

        from main import app
        from routers.channel_groups import _admin_when_deleting_channels
        from tests.test_admin_gate_inventory import _gate_kind

        route = next(
            r for r in app.routes
            if isinstance(r, APIRoute) and r.path == "/api/channel-groups/{group_id}"
            and "DELETE" in r.methods
        )
        calls = {dep.call for dep in route.dependant.dependencies}
        assert _admin_when_deleting_channels in calls
        # The plain tier: admin required, MCP principal admitted (the
        # delete_channel_group tool sends delete_channels=true).
        assert _gate_kind(_admin_when_deleting_channels.conditional_admin_gate) == "admitted"

    @pytest.mark.asyncio
    async def test_non_admin_cannot_delete_channels_through_the_group_route(self, async_client):
        client = _client()
        auth_settings = SimpleNamespace(require_auth=True, setup_complete=True)
        non_admin = SimpleNamespace(is_admin=False)

        with patch("routers.channel_groups.get_client", return_value=client), \
             patch("auth.dependencies.get_auth_settings", return_value=auth_settings), \
             patch("auth.dependencies.get_current_user", AsyncMock(return_value=non_admin)):
            response = await async_client.delete(
                f"/api/channel-groups/{GROUP_ID}", params={"delete_channels": "true"}
            )

        assert response.status_code == 403, response.text
        client.delete_channel.assert_not_awaited()
        client.delete_channel_group.assert_not_awaited()
