"""ECM accounts saved with the legacy Dispatcharr id ``dispatcharr:<username>``
move to the real Dispatcharr user id (bead enhancedchannelmanager-c6e0u).

Until v0.16.0-0037 every Dispatcharr login stored ``external_id =
"dispatcharr:<typed username>"`` on the user and its identity row: the user
lookup pointed at a route Dispatcharr does not serve, and the fallback used
the typed name (bead mzsi9). Logins now return the numeric Dispatcharr id, so
a legacy account no longer matched. Its owner's next login either failed with
a 500 (the new identity row collided with the legacy row's identifier) or,
for a legacy account with no identity row, created a new non-admin duplicate.

The real id is only known when its owner signs in, so the move happens at
login: Dispatcharr has just accepted the password and named the user, and
no ECM account holds that id yet. Exactly one ECM account must hold the
legacy id; anything ambiguous is logged by account name and left alone. A
startup audit logs every legacy account still waiting, and every pair that
is already a duplicate, which needs an admin.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.providers.dispatcharr import DispatcharrAuthResult
from tests.integration.test_api_auth_dispatcharr import mock_dispatcharr_enabled_settings

_PASSWORD = "typed-" + "login-" + "value"
LOG = "auth.routes"


async def _login(async_client, user_id="7", username="viewer"):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.authenticate = AsyncMock(return_value=DispatcharrAuthResult(
        user_id=user_id, username=username,
    ))
    with patch("auth.routes.get_auth_settings", return_value=mock_dispatcharr_enabled_settings()), \
         patch("auth.providers.dispatcharr.DispatcharrClient", return_value=client):
        return await async_client.post(
            "/api/auth/dispatcharr/login",
            json={"username": username, "password": _PASSWORD},
        )


def _user(test_session, username, external_id, *, is_admin=False, provider="dispatcharr",
          identity_id="same", identifier=None):
    """A user and, unless ``identity_id`` is None, its Dispatcharr identity row
    (whose ``identifier`` defaults to the username)."""
    from models import User, UserIdentity

    user = User(
        username=username, auth_provider=provider,
        external_id=external_id if provider == "dispatcharr" else None,
        is_admin=is_admin, is_active=True,
    )
    test_session.add(user)
    test_session.flush()
    if identity_id is not None:
        test_session.add(UserIdentity(
            user_id=user.id, provider="dispatcharr",
            external_id=external_id if identity_id == "same" else identity_id,
            identifier=identifier or username,
        ))
    test_session.commit()
    return user.id


def _ids(test_session, user_id):
    """(user.external_id, [identity external_ids]) for one ECM user."""
    from models import User, UserIdentity

    test_session.expire_all()
    user = test_session.get(User, user_id)
    identities = sorted(
        row.external_id for row in test_session.query(UserIdentity).filter(
            UserIdentity.user_id == user_id, UserIdentity.provider == "dispatcharr",
        )
    )
    return user.external_id, identities


def _user_count(test_session):
    from models import User

    test_session.expire_all()
    return test_session.query(User).count()


class TestLegacyAccountMovesAtLogin:
    @pytest.mark.asyncio
    async def test_a_legacy_identity_no_longer_fails_the_login(self, async_client, test_session):
        """Before this fix the login tried to create a second account whose
        identity reused the legacy row's identifier, hit
        uq_identity_provider_identifier and answered 500: a legacy account
        with an identity row could not sign in through Dispatcharr at all."""
        _user(test_session, "viewer", "dispatcharr:viewer")

        response = await _login(async_client)

        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    async def test_a_legacy_admin_signs_in_to_the_same_account_with_the_real_id(
        self, async_client, test_session,
    ):
        admin_id = _user(test_session, "viewer", "dispatcharr:viewer", is_admin=True)

        response = await _login(async_client)

        assert response.status_code == 200, response.text
        body = response.json()["user"]
        assert body["id"] == admin_id
        assert body["is_admin"] is True
        assert _ids(test_session, admin_id) == ("7", ["7"])
        assert _user_count(test_session) == 1

    @pytest.mark.asyncio
    async def test_a_legacy_user_without_an_identity_row_moves(self, async_client, test_session):
        user_id = _user(test_session, "viewer", "dispatcharr:viewer", identity_id=None)

        response = await _login(async_client)

        assert response.json()["user"]["id"] == user_id
        assert _ids(test_session, user_id) == ("7", [])

    @pytest.mark.asyncio
    async def test_a_local_account_with_a_legacy_linked_identity_moves(
        self, async_client, test_session,
    ):
        local_id = _user(test_session, "owner", "dispatcharr:viewer", provider="local",
                         identity_id="dispatcharr:viewer", identifier="viewer")

        response = await _login(async_client)

        assert response.json()["user"]["id"] == local_id
        assert _ids(test_session, local_id) == (None, ["7"])

    @pytest.mark.asyncio
    async def test_the_move_is_logged_by_account_name(self, async_client, test_session, caplog):
        _user(test_session, "viewer", "dispatcharr:viewer")
        caplog.set_level(logging.INFO, logger=LOG)

        await _login(async_client)

        assert "moved ECM account 'viewer' from the legacy Dispatcharr id" in caplog.text

    @pytest.mark.asyncio
    async def test_a_second_login_is_a_no_op(self, async_client, test_session, caplog):
        user_id = _user(test_session, "viewer", "dispatcharr:viewer", is_admin=True)
        await _login(async_client)
        caplog.set_level(logging.INFO, logger=LOG)
        caplog.clear()

        response = await _login(async_client)

        assert response.json()["user"]["id"] == user_id
        assert _ids(test_session, user_id) == ("7", ["7"])
        assert _user_count(test_session) == 1
        assert "Dispatcharr user found via identity: viewer" in caplog.text
        assert "legacy Dispatcharr id" not in caplog.text

    @pytest.mark.asyncio
    async def test_another_users_legacy_row_is_not_matched(self, async_client, test_session):
        other_id = _user(test_session, "someone", "dispatcharr:someone", is_admin=True)

        response = await _login(async_client)

        assert response.json()["user"]["id"] != other_id
        assert response.json()["user"]["is_admin"] is False
        assert _ids(test_session, other_id) == ("dispatcharr:someone", ["dispatcharr:someone"])

    @pytest.mark.asyncio
    async def test_the_username_must_match_exactly(self, async_client, test_session):
        legacy_id = _user(test_session, "Viewer", "dispatcharr:Viewer", is_admin=True)

        response = await _login(async_client, username="viewer")

        assert response.json()["user"]["id"] != legacy_id
        assert _ids(test_session, legacy_id) == ("dispatcharr:Viewer", ["dispatcharr:Viewer"])


class TestCurrentAccountsAreUntouched:
    @pytest.mark.asyncio
    async def test_a_current_account_signs_in_unchanged(self, async_client, test_session):
        user_id = _user(test_session, "viewer", "7")

        response = await _login(async_client)

        assert response.json()["user"]["id"] == user_id
        assert _ids(test_session, user_id) == ("7", ["7"])

    @pytest.mark.asyncio
    async def test_a_duplicate_pair_is_left_alone_and_logged(
        self, async_client, test_session, caplog,
    ):
        """The legacy admin and the duplicate a post-0037 login created: which
        one should survive, and with which roles, is for an admin. (A legacy
        account with an identity row could not get a duplicate: the new
        identity's identifier collided with it and the login failed.)"""
        legacy_id = _user(test_session, "viewer", "dispatcharr:viewer", is_admin=True,
                          identity_id=None)
        current_id = _user(test_session, "disp_viewer", "7", identifier="viewer")
        caplog.set_level(logging.WARNING, logger=LOG)

        response = await _login(async_client)

        assert response.json()["user"]["id"] == current_id
        assert _ids(test_session, legacy_id) == ("dispatcharr:viewer", [])
        assert _ids(test_session, current_id) == ("7", ["7"])
        assert "'viewer'" in caplog.text and "'disp_viewer'" in caplog.text


class TestAmbiguousLegacyRows:
    @pytest.mark.asyncio
    async def test_a_legacy_id_on_two_accounts_moves_neither(
        self, async_client, test_session, caplog,
    ):
        first = _user(test_session, "viewer", "dispatcharr:viewer", identity_id=None)
        second = _user(test_session, "owner", "dispatcharr:viewer", provider="local",
                       identity_id="dispatcharr:viewer", identifier="viewer")
        caplog.set_level(logging.WARNING, logger=LOG)

        response = await _login(async_client)

        # Neither account is signed in to, and none is created: the identity a
        # new account would get collides with the second account's identifier,
        # which used to escape as a 500.
        assert response.status_code == 409, response.text
        assert "access_token" not in response.json()
        assert "refresh_token" not in response.cookies
        assert _user_count(test_session) == 2
        assert _ids(test_session, first) == ("dispatcharr:viewer", [])
        assert _ids(test_session, second) == (None, ["dispatcharr:viewer"])
        assert "'viewer'" in caplog.text and "'owner'" in caplog.text


class TestStartupAudit:
    def test_reports_waiting_and_duplicate_accounts_by_name(self, test_session, caplog):
        from auth.routes import audit_legacy_dispatcharr_accounts

        _user(test_session, "waiting", "dispatcharr:waiting")
        _user(test_session, "viewer", "dispatcharr:viewer", is_admin=True, identity_id=None)
        _user(test_session, "disp_viewer", "7", identifier="viewer")
        _user(test_session, "current", "8")
        caplog.set_level(logging.INFO, logger=LOG)
        caplog.clear()

        result = audit_legacy_dispatcharr_accounts(test_session)

        assert result == {"waiting": ["waiting"], "duplicates": [("viewer", "disp_viewer")]}
        assert "'waiting'" in caplog.text
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("'viewer'" in m and "'disp_viewer'" in m for m in warnings)
        assert "current" not in caplog.text

    def test_changes_nothing_and_a_rerun_reports_the_same(self, test_session):
        from auth.routes import audit_legacy_dispatcharr_accounts

        legacy_id = _user(test_session, "viewer", "dispatcharr:viewer", is_admin=True)

        first = audit_legacy_dispatcharr_accounts(test_session)
        second = audit_legacy_dispatcharr_accounts(test_session)

        assert first == second == {"waiting": ["viewer"], "duplicates": []}
        assert _ids(test_session, legacy_id) == ("dispatcharr:viewer", ["dispatcharr:viewer"])

    def test_nothing_legacy_logs_nothing(self, test_session, caplog):
        from auth.routes import audit_legacy_dispatcharr_accounts

        _user(test_session, "current", "8")
        caplog.set_level(logging.DEBUG, logger=LOG)
        caplog.clear()

        assert audit_legacy_dispatcharr_accounts(test_session) == {"waiting": [], "duplicates": []}
        assert [r for r in caplog.records if r.name == LOG] == []
