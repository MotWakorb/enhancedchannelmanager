"""bead enhancedchannelmanager-04c0u.12.1 — typed confirmations enforced by the server.

THE GAP
-------

The Settings UI makes the operator type ``DISABLE AUTHENTICATION`` before it
turns Require Authentication off, and ``REVOKE MCP KEY`` before it revokes the
MCP API key. Both dialogs were UI-only: ``PUT /api/auth/admin/settings`` with
``{"require_auth": false}`` and ``DELETE /api/settings/mcp-api-key`` were
accepted from any admin caller (a script, a stale tab, a replayed request)
with no confirmation at all. Policy: the server refuses both
operations unless the request carries a ``confirm`` field equal to the exact
phrase the UI asks for.

Contract pinned here:

* the confirmation is required only for the dangerous transition, so every
  other auth-settings save (and a save while auth is already off) is
  unaffected;
* a missing or wrong phrase is a 400 with ``code: confirmation_required``,
  and nothing is persisted or revoked;
* the supplied value never reaches the log.
"""
from unittest.mock import patch

import pytest

from auth.routes import require_admin
from auth.settings import AuthSettings
from models import User

AUTH_SETTINGS_PATH = "/api/auth/admin/settings"
MCP_API_KEY_PATH = "/api/settings/mcp-api-key"

DISABLE_PHRASE = "DISABLE AUTHENTICATION"
REVOKE_PHRASE = "REVOKE MCP KEY"

# A distinctive wrong value, so the log assertion below can prove the body
# was not echoed.
WRONG_VALUE = "<wrong-confirmation-04c0u121>"


def _admin_user():
    return User(
        id=41211,
        username="admin-04c0u121",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )


@pytest.fixture
def admin_auth_client(async_client):
    """The auth-settings routes depend on ``auth.routes.require_admin``."""
    from main import app

    app.dependency_overrides[require_admin] = _admin_user
    yield async_client
    app.dependency_overrides.pop(require_admin, None)


def _auth_settings(require_auth: bool) -> AuthSettings:
    return AuthSettings(setup_complete=True, require_auth=require_auth)


# ---------------------------------------------------------------------------
# PUT /api/auth/admin/settings — disabling authentication
# ---------------------------------------------------------------------------
class TestDisableAuthRequiresConfirmation:

    @pytest.mark.asyncio
    async def test_unconfirmed_disable_is_refused(self, admin_auth_client):
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings") as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH, json={"require_auth": False},
            )

        assert response.status_code == 400, response.json()
        detail = response.json()["detail"]
        assert detail["code"] == "confirmation_required"
        assert detail["required_confirmation"] == DISABLE_PHRASE
        assert DISABLE_PHRASE in detail["message"]
        save_mock.assert_not_called()
        assert stored.require_auth is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "supplied",
        [WRONG_VALUE, "", "disable authentication", " DISABLE AUTHENTICATION", "REVOKE MCP KEY"],
    )
    async def test_wrong_phrase_is_refused(self, admin_auth_client, caplog, supplied):
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings") as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH,
                json={"require_auth": False, "confirm": supplied},
            )

        assert response.status_code == 400, response.json()
        assert response.json()["detail"]["code"] == "confirmation_required"
        save_mock.assert_not_called()
        assert stored.require_auth is True
        assert WRONG_VALUE not in caplog.text

    @pytest.mark.asyncio
    async def test_refused_disable_does_not_apply_other_fields(self, admin_auth_client):
        """A refused request is refused whole: no partial write of siblings."""
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings") as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH,
                json={"require_auth": False, "local_min_password_length": 20},
            )

        assert response.status_code == 400
        save_mock.assert_not_called()
        assert stored.local.min_password_length == 8

    @pytest.mark.asyncio
    async def test_confirmed_disable_succeeds(self, admin_auth_client):
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings", return_value=True) as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH,
                json={"require_auth": False, "confirm": DISABLE_PHRASE},
            )

        assert response.status_code == 200, response.json()
        save_mock.assert_called_once()
        assert save_mock.call_args.args[0].require_auth is False

    @pytest.mark.asyncio
    async def test_other_updates_need_no_confirmation(self, admin_auth_client):
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings", return_value=True) as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH,
                json={"require_auth": True, "local_min_password_length": 12},
            )

        assert response.status_code == 200, response.json()
        save_mock.assert_called_once()
        saved = save_mock.call_args.args[0]
        assert saved.require_auth is True
        assert saved.local.min_password_length == 12

    @pytest.mark.asyncio
    async def test_update_omitting_require_auth_needs_no_confirmation(self, admin_auth_client):
        stored = _auth_settings(require_auth=True)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings", return_value=True) as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH, json={"dispatcharr_enabled": True},
            )

        assert response.status_code == 200, response.json()
        save_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_while_auth_already_off_needs_no_confirmation(self, admin_auth_client):
        """Mirrors the UI: the transition is confirmed, not the state."""
        stored = _auth_settings(require_auth=False)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings", return_value=True) as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH,
                json={"require_auth": False, "local_min_password_length": 12},
            )

        assert response.status_code == 200, response.json()
        save_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_reenabling_auth_needs_no_confirmation(self, admin_auth_client):
        stored = _auth_settings(require_auth=False)
        with patch("auth.routes.get_auth_settings", return_value=stored), \
             patch("auth.routes.save_auth_settings", return_value=True) as save_mock:
            response = await admin_auth_client.put(
                AUTH_SETTINGS_PATH, json={"require_auth": True},
            )

        assert response.status_code == 200, response.json()
        assert save_mock.call_args.args[0].require_auth is True


# ---------------------------------------------------------------------------
# DELETE /api/settings/mcp-api-key — revoking the MCP key
# ---------------------------------------------------------------------------
class TestRevokeMcpKeyRequiresConfirmation:

    @pytest.mark.asyncio
    async def test_unconfirmed_revoke_is_refused(self, async_client):
        with patch("routers.settings._rotate_private_projection_or_503") as projection_mock, \
             patch("routers.settings.revoke_public_mcp_api_key") as revoke_mock:
            response = await async_client.delete(MCP_API_KEY_PATH)

        assert response.status_code == 400, response.json()
        detail = response.json()["detail"]
        assert detail["code"] == "confirmation_required"
        assert detail["required_confirmation"] == REVOKE_PHRASE
        assert REVOKE_PHRASE in detail["message"]
        revoke_mock.assert_not_called()
        projection_mock.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "supplied",
        [WRONG_VALUE, "", "revoke mcp key", "REVOKE MCP KEY ", "DISABLE AUTHENTICATION"],
    )
    async def test_wrong_phrase_is_refused(self, async_client, caplog, supplied):
        with patch("routers.settings._rotate_private_projection_or_503") as projection_mock, \
             patch("routers.settings.revoke_public_mcp_api_key") as revoke_mock:
            response = await async_client.request(
                "DELETE", MCP_API_KEY_PATH, json={"confirm": supplied},
            )

        assert response.status_code == 400, response.json()
        assert response.json()["detail"]["code"] == "confirmation_required"
        revoke_mock.assert_not_called()
        projection_mock.assert_not_called()
        assert WRONG_VALUE not in caplog.text

    @pytest.mark.asyncio
    async def test_confirmed_revoke_succeeds(self, async_client):
        with patch("routers.settings._rotate_private_projection_or_503"), \
             patch("routers.settings.revoke_public_mcp_api_key") as revoke_mock:
            response = await async_client.request(
                "DELETE", MCP_API_KEY_PATH, json={"confirm": REVOKE_PHRASE},
            )

        assert response.status_code == 200, response.json()
        assert response.json()["status"] == "revoked"
        revoke_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_rotation_stays_unconfirmed(self, async_client):
        """Rotation is not gated: POST needs no body."""
        with patch("routers.settings._rotate_private_projection_or_503"), \
             patch(
                 "routers.settings.rotate_public_mcp_api_key",
                 return_value="<rotated-mcp-key-04c0u121>",
             ):
            response = await async_client.post(MCP_API_KEY_PATH)

        assert response.status_code == 200, response.json()
