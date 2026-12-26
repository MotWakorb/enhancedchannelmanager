"""bead enhancedchannelmanager-suwcv: PUT /api/event-sync/team-aliases is admin-only.

The team-alias dictionary is one install-wide setting (``event_sync_team_aliases``
in settings.json) that the Event Sync matcher consults for every user's rules.
Bead 69z37 made every install-wide setting admin-only for writes, but this
route writes the setting outside ``POST /api/settings``, so the new rule did not
cover it: any signed-in non-admin could rewrite the dictionary.

The route now takes the plain admin tier with a named refusal. The MCP service
principal stays admitted (the shipped ``update_event_sync_team_aliases`` tool
calls this route), and the GET stays open to every signed-in user.
"""
from unittest.mock import MagicMock, patch

import pytest

from auth.mcp_capabilities import is_mcp_route_allowed
from config import DispatcharrSettings
from tests._admin_gate_harness import Posture, bearer, seed_user, sidecar_headers

PATH = "/api/event-sync/team-aliases"
BODY = {"groups": [{"terms": ["Spurs", "Tottenham Hotspur"]}]}
REFUSAL = (
    "Only an administrator can change the Event Sync team aliases. "
    "Nothing was changed. Ask an ECM administrator to do it."
)


class _Store:
    """Stands in for the settings store; ``saved`` is the witness."""

    def __init__(self):
        self.saved = MagicMock()

    def patches(self):
        return (
            patch("routers.event_sync_aliases.get_settings",
                  return_value=DispatcharrSettings(event_sync_team_aliases=[])),
            patch("routers.event_sync_aliases.save_settings", new=self.saved),
            patch("routers.event_sync_aliases.journal.log_entry"),
        )


@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client):
    store = _Store()
    with Posture(extra=store.patches()):
        response = await async_client.put(PATH, json=BODY)
    assert response.status_code == 401, response.text
    store.saved.assert_not_called()


@pytest.mark.asyncio
async def test_non_admin_is_refused_with_the_setting_named(async_client, test_session):
    user = seed_user(test_session, "suwcv-regular", is_admin=False)
    store = _Store()
    with Posture(extra=store.patches()):
        response = await async_client.put(PATH, json=BODY, headers=bearer(user))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == REFUSAL
    store.saved.assert_not_called()


@pytest.mark.asyncio
async def test_admin_saves(async_client, test_session):
    user = seed_user(test_session, "suwcv-admin", is_admin=True)
    store = _Store()
    with Posture(extra=store.patches()):
        response = await async_client.put(PATH, json=BODY, headers=bearer(user))
    assert response.status_code == 200, response.text
    store.saved.assert_called_once()


@pytest.mark.asyncio
async def test_auth_disabled_is_unchanged(async_client):
    store = _Store()
    with Posture(require_auth=False, extra=store.patches()):
        response = await async_client.put(PATH, json=BODY)
    assert response.status_code == 200, response.text
    store.saved.assert_called_once()


@pytest.mark.asyncio
async def test_the_mcp_principal_is_still_admitted(async_client):
    """The shipped update_event_sync_team_aliases tool calls this route."""
    allowed = is_mcp_route_allowed("PUT", PATH)
    assert allowed
    store = _Store()
    with Posture(sidecar=True, extra=store.patches()):
        response = await async_client.put(
            PATH, json=BODY, headers=sidecar_headers("PUT", PATH, BODY)
        )
    assert response.status_code == 200, response.text
    store.saved.assert_called_once()


@pytest.mark.asyncio
async def test_a_non_admin_can_still_read_the_aliases(async_client, test_session):
    user = seed_user(test_session, "suwcv-reader", is_admin=False)
    with Posture(extra=_Store().patches()):
        response = await async_client.get(PATH, headers=bearer(user))
    assert response.status_code == 200, response.text
    assert response.json() == {"groups": []}
