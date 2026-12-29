"""A group delete that only hides says WHY, truthfully (bead enhancedchannelmanager-3ot61).

The incident: an empty, hidden "Default Group" (id 1304) could not be deleted,
and ECM said it "has M3U sync settings". The group did have an M3U account
association (HD Homerun account 11, ``enabled=true``,
``auto_channel_sync=false``, 52 streams), so the protection was right:
Dispatcharr itself refuses to delete a group with M3U account associations.
What was wrong is the reason given. The guard checks for an ASSOCIATION, any
association, and the answer called it "sync settings" and told the operator
to remove settings that did not exist.

These tests pin both halves: an associated group is still hidden whatever its
sync flag (the protection is not weakened), and the answer names the account
and only mentions auto-sync when it is actually on. A group with no
association still deletes.
"""
import pytest
from unittest.mock import AsyncMock, patch

from models import HiddenChannelGroup

_DEFAULT_GROUP = {"id": 42, "name": "Default Group"}


def _association(account_id, account_name, *, auto_channel_sync):
    """One collapsed row as ``get_all_m3u_group_settings`` returns it."""
    return {
        "channel_group": 1304,
        "enabled": True,
        "auto_channel_sync": auto_channel_sync,
        "m3u_account_id": account_id,
        "m3u_account_name": account_name,
    }


def _client(settings, groups):
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = settings
    client.get_channel_groups.return_value = groups
    client.get_channels.return_value = {"results": [], "count": 0, "next": None}
    client.delete_channel_group.return_value = None
    return client


class TestHiddenGroupNamesTheAssociation:
    @pytest.mark.asyncio
    async def test_empty_group_with_non_sync_association_is_still_hidden(self, async_client, test_session):
        """The incident shape: empty group, association with auto-sync OFF."""
        client = _client(
            {1304: _association(11, "HD Homerun", auto_channel_sync=False)},
            [{"id": 1304, "name": "Stray Group"}, _DEFAULT_GROUP],
        )

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete("/api/channel-groups/1304")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "hidden"
        client.delete_channel_group.assert_not_awaited()
        client.get_channels.assert_not_awaited()
        assert test_session.query(HiddenChannelGroup).filter_by(group_id=1304).one().group_name == "Stray Group"

    @pytest.mark.asyncio
    async def test_non_sync_association_is_reported_as_an_association_not_sync(self, async_client, test_session):
        client = _client(
            {1304: _association(11, "HD Homerun", auto_channel_sync=False)},
            [{"id": 1304, "name": "Stray Group"}, _DEFAULT_GROUP],
        )

        with patch("routers.channel_groups.get_client", return_value=client):
            body = (await async_client.delete("/api/channel-groups/1304")).json()

        assert body["m3u_account_id"] == 11
        assert body["m3u_account_name"] == "HD Homerun"
        assert body["auto_channel_sync"] is False
        assert "HD Homerun" in body["message"]
        assert "sync" not in body["message"].lower()

    @pytest.mark.asyncio
    async def test_auto_sync_association_says_auto_sync_is_on(self, async_client, test_session):
        client = _client(
            {1304: _association(3, "Provider A", auto_channel_sync=True)},
            [{"id": 1304, "name": "Sports"}, _DEFAULT_GROUP],
        )

        with patch("routers.channel_groups.get_client", return_value=client):
            body = (await async_client.delete("/api/channel-groups/1304")).json()

        assert body["status"] == "hidden"
        assert body["auto_channel_sync"] is True
        assert "Provider A" in body["message"]
        assert "auto-sync" in body["message"].lower()
        client.delete_channel_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_repeat_delete_of_already_hidden_group_still_names_the_account(self, async_client, test_session):
        """The incident retried the delete; the second answer must be as informative."""
        test_session.add(HiddenChannelGroup(group_id=1304, group_name="Stray Group"))
        test_session.commit()
        client = _client(
            {1304: _association(11, "HD Homerun", auto_channel_sync=False)},
            [_DEFAULT_GROUP],
        )

        with patch("routers.channel_groups.get_client", return_value=client):
            body = (await async_client.delete("/api/channel-groups/1304")).json()

        assert body["status"] == "hidden"
        assert body["m3u_account_name"] == "HD Homerun"
        assert "HD Homerun" in body["message"]

    @pytest.mark.asyncio
    async def test_empty_group_without_association_is_deleted(self, async_client, test_session):
        client = _client({}, [{"id": 1304, "name": "Stray Group"}, _DEFAULT_GROUP])

        with patch("routers.channel_groups.get_client", return_value=client):
            response = await async_client.delete("/api/channel-groups/1304")

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"
        client.delete_channel_group.assert_awaited_once_with(1304)
        assert test_session.query(HiddenChannelGroup).filter_by(group_id=1304).first() is None
