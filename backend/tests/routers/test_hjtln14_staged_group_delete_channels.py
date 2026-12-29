"""Edit Mode "Also delete the N channels" must not delete channels for a group
that ends up only hidden (bead ``enhancedchannelmanager-hjtln.14``).

Edit Mode stages the channel deletes as ordinary ``deleteChannel`` operations
ahead of the ``deleteChannelGroup``. Each carries ``withGroupId``: the group
whose deletion is the only reason to delete it. The bulk commit checks that
group's M3U association with the same guard the group delete uses, and refuses
the request before writing anything when the group would only be hidden.

Same recorded-producer arrangement as ``test_jtrlf_group_delete_policy``: only
Dispatcharr HTTP is substituted. Group 207 is associated with an M3U account in
the recorded rows; group 700 is a manual group with no association.
"""

import pytest

from models import HiddenChannelGroup
from tests.routers.test_jtrlf_group_delete_policy import (  # noqa: F401 - fixture
    _commit,
    provider,
)


def _writes(state):
    return [c for c in state["calls"] if c[0] in ("PATCH", "DELETE", "POST")]


def _staged_group_delete(channel_ids, group_id):
    """The operations Edit Mode sends for "Also delete the N channels"."""
    return [
        {"type": "deleteChannel", "channelId": cid, "withGroupId": group_id}
        for cid in channel_ids
    ] + [{"type": "deleteChannelGroup", "groupId": group_id}]


@pytest.mark.asyncio
@pytest.mark.parametrize("continue_on_error", [True, False])
async def test_associated_group_refuses_the_request_before_any_write(
    async_client, test_session, provider, continue_on_error,
):
    provider["channels"][12] = {"id": 12, "name": "Manual member", "channel_group_id": 700}
    result = await _commit(
        async_client,
        # An unrelated edit rides in the same request, as it does in Edit Mode.
        [{"type": "updateChannel", "channelId": 12, "data": {"name": "Renamed"}}]
        + _staged_group_delete([11], 207),
        continueOnError=continue_on_error,
        consolidate=True,
    )
    assert result["success"] is False
    assert result["operationsApplied"] == 0
    assert result["validationPassed"] is False
    issues = [i for i in result["validationIssues"] if i["type"] == "group_delete_would_hide"]
    assert len(issues) == 1
    message = issues[0]["message"]
    assert "USA | MLB Teams" in message
    assert "Recorded provider" in message
    assert "not deleted" in message
    # Names, never the group's ID number (enhancedchannelmanager-dlcay).
    assert "207" not in message
    # Nothing was written: not the channel delete, not the unrelated rename,
    # not the hide.
    assert _writes(provider) == []
    assert provider["channels"][11]["channel_group_id"] == 207
    assert provider["channels"][12]["name"] == "Manual member"
    assert test_session.query(HiddenChannelGroup).count() == 0


@pytest.mark.asyncio
async def test_validate_only_reports_the_association(async_client, provider):
    response = await async_client.post(
        "/api/channels/bulk-commit",
        json={"operations": _staged_group_delete([11], 207), "validateOnly": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["validationPassed"] is False
    assert [i["type"] for i in body["validationIssues"]] == ["group_delete_would_hide"]
    assert "USA | MLB Teams" in body["validationIssues"][0]["message"]
    assert _writes(provider) == []


@pytest.mark.asyncio
async def test_unassociated_group_deletes_its_channels_and_the_group(
    async_client, provider,
):
    provider["channels"][12] = {"id": 12, "name": "Manual member", "channel_group_id": 700}
    provider["channels"][13] = {"id": 13, "name": "Manual two", "channel_group_id": 700}
    result = await _commit(
        async_client, _staged_group_delete([12, 13], 700),
        continueOnError=True, consolidate=True,
    )
    assert result["success"] is True, result
    assert result["operationsApplied"] == 3
    assert set(provider["channels"]) == {11}
    assert 700 not in {g["id"] for g in provider["groups"]}


@pytest.mark.asyncio
async def test_association_that_appears_after_validation_still_spares_the_channels(
    async_client, test_session, provider,
):
    """The check is repeated right before the first tagged delete is written.

    An M3U refresh can associate the group between this request's validation
    and its execution. The association is added here as a side effect of the
    unrelated rename that runs first.
    """
    provider["channels"][12] = {"id": 12, "name": "Manual member", "channel_group_id": 700}
    provider["channels"][13] = {"id": 13, "name": "Other", "channel_group_id": 42}
    original_patch_target = 13

    accounts = provider["accounts"]

    def associate_700():
        accounts[0]["channel_groups"].append({
            "channel_group": 700, "enabled": True, "auto_channel_sync": False,
        })

    # Wrap the transport's call log: renaming channel 13 associates 700.
    calls = provider["calls"]

    class _Hook(list):
        def append(self, item):
            super().append(item)
            if item == ("PATCH", f"/api/channels/channels/{original_patch_target}/"):
                associate_700()

    hooked = _Hook(calls)
    provider["calls"] = hooked

    result = await _commit(
        async_client,
        [{"type": "updateChannel", "channelId": 13, "data": {"name": "Renamed"}}]
        + _staged_group_delete([12], 700),
        # Unconsolidated so the rename runs first: consolidation moves merged
        # updates after the deletes, and the rename is what associates 700.
        continueOnError=True,
    )
    assert provider["channels"][13]["name"] == "Renamed"
    assert 12 in provider["channels"], "channel deleted for a group that was only hidden"
    assert ("DELETE", "/api/channels/channels/12/") not in hooked
    failures = [e for e in result["errors"] if e.get("channelId") == 12]
    assert len(failures) == 1
    assert "Manual" in failures[0]["error"]
    assert "This channel was not deleted" in failures[0]["error"]
    # The group op itself then follows the ordinary association policy.
    assert test_session.query(HiddenChannelGroup).filter_by(group_id=700).count() == 1


@pytest.mark.asyncio
async def test_failed_association_reread_at_execution_spares_the_channels(
    async_client, provider,
):
    """The read succeeds at validation and fails at the execution re-check.

    A failed re-read must refuse the tagged delete, exactly like an
    association: it cannot establish that the group is going to be deleted.
    The accounts read starts failing as a side effect of the unrelated rename
    that runs first (unconsolidated, so the order is kept).
    """
    provider["channels"][12] = {"id": 12, "name": "Manual member", "channel_group_id": 700}
    provider["channels"][13] = {"id": 13, "name": "Other", "channel_group_id": 42}

    class _Hook(list):
        def append(self, item):
            super().append(item)
            if item == ("PATCH", "/api/channels/channels/13/"):
                provider["accounts_status"] = 503

    hooked = _Hook(provider["calls"])
    provider["calls"] = hooked

    result = await _commit(
        async_client,
        [{"type": "updateChannel", "channelId": 13, "data": {"name": "Renamed"}}]
        + _staged_group_delete([12], 700),
        continueOnError=True,
    )
    assert result["validationPassed"] is True, "validation must have read successfully"
    assert provider["channels"][13]["name"] == "Renamed"
    assert 12 in provider["channels"], "tagged channel deleted after a failed re-read"
    assert ("DELETE", "/api/channels/channels/12/") not in hooked
    failures = [e for e in result["errors"] if e.get("channelId") == 12]
    assert len(failures) == 1
    assert "could not check" in failures[0]["error"]
    assert "This channel was not deleted" in failures[0]["error"]
    # The group is named, never by its ID number (enhancedchannelmanager-dlcay).
    assert "channel group 'Manual'" in failures[0]["error"]
    assert "700" not in failures[0]["error"]


@pytest.mark.asyncio
async def test_failed_association_read_refuses_rather_than_deleting(
    async_client, provider,
):
    provider["channels"][12] = {"id": 12, "name": "Manual member", "channel_group_id": 700}
    provider["accounts_status"] = 503
    result = await _commit(
        async_client, _staged_group_delete([12], 700),
        continueOnError=True, consolidate=True,
    )
    assert result["success"] is False
    assert result["operationsApplied"] == 0
    assert [i["type"] for i in result["validationIssues"]] == ["group_delete_would_hide"]
    assert "could not" in result["validationIssues"][0]["message"].lower()
    # The groups read still works while the accounts read fails, so the group
    # is named; never its ID number (enhancedchannelmanager-dlcay).
    assert "channel group 'Manual'" in result["validationIssues"][0]["message"]
    assert "700" not in result["validationIssues"][0]["message"]
    assert _writes(provider) == []
    assert 12 in provider["channels"]


@pytest.mark.asyncio
async def test_untagged_channel_delete_is_unaffected(async_client, provider):
    """A channel the operator deleted on its own is not tied to the group."""
    result = await _commit(
        async_client,
        [
            {"type": "deleteChannel", "channelId": 11},
            {"type": "deleteChannelGroup", "groupId": 207},
        ],
        continueOnError=True, consolidate=True,
    )
    assert (result["operationsApplied"], result["operationsFailed"]) == (2, 0)
    assert 11 not in provider["channels"]


def test_would_hide_message_describes_groups_without_a_name_in_words():
    """No group ID number, whatever ECM knows of the name (dlcay)."""
    from channel_group_delete import GroupAssociation
    from operator_names import UNNAMED_GROUP
    from routers.channels import group_delete_would_hide_message

    unread = group_delete_would_hide_message(None, None)
    assert unread.startswith(
        "ECM could not check whether an M3U account is associated with "
        "channel group whose name ECM could not read.")
    nameless = group_delete_would_hide_message(
        None, GroupAssociation(name=UNNAMED_GROUP, m3u_account_name="P"),
        one_channel=True)
    assert nameless.startswith(
        "A group with no name is now associated with M3U account 'P'")
    assert "This channel was not deleted" in nameless
    named = group_delete_would_hide_message(
        None, GroupAssociation(name="Sports", m3u_account_name="P"))
    assert named.startswith("Channel group 'Sports' is now associated with")
