"""A Dispatcharr login whose plain and ``disp_`` names are both taken gets a
free ECM account name (bead enhancedchannelmanager-umbcx).

A first Dispatcharr login creates an ECM account named after the Dispatcharr
user, or ``disp_<name>`` when another account already has that name. When
both were taken, the insert broke the ``users.username`` unique constraint
and the login answered an unhandled 500. The login now takes the first free
name of ``disp_<name>_2``, ``disp_<name>_3`` and so on, up to a bound, and
answers 409 naming the conflict when every one is taken.

The account name is only a label: the Dispatcharr user id on the identity row
is what a later login matches, so a numbered name cannot capture another
Dispatcharr user's login. A later Dispatcharr user who really is called
``<name>_2`` walks the same chain from its own name and lands on a free one.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.providers.dispatcharr import DispatcharrAuthResult
from tests.integration.test_api_auth_dispatcharr import mock_dispatcharr_enabled_settings

_PASSWORD = "typed-" + "login-" + "value"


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


def _local_users(test_session, *names):
    from models import User

    for name in names:
        test_session.add(User(username=name, auth_provider="local", is_active=True))
    test_session.commit()


def _usernames(test_session):
    from models import User

    test_session.expire_all()
    return sorted(name for (name,) in test_session.query(User.username))


class TestBothNamesTaken:
    @pytest.mark.asyncio
    async def test_the_login_gets_the_first_numbered_name(self, async_client, test_session):
        _local_users(test_session, "viewer", "disp_viewer")

        response = await _login(async_client)

        assert response.status_code == 200, response.text
        assert response.json()["user"]["username"] == "disp_viewer_2"

    @pytest.mark.asyncio
    async def test_the_next_login_signs_in_to_the_same_account(self, async_client, test_session):
        _local_users(test_session, "viewer", "disp_viewer")
        first = await _login(async_client)

        second = await _login(async_client)

        assert second.status_code == 200, second.text
        assert second.json()["user"]["id"] == first.json()["user"]["id"]
        assert _usernames(test_session) == ["disp_viewer", "disp_viewer_2", "viewer"]

    @pytest.mark.asyncio
    async def test_a_taken_numbered_name_is_skipped(self, async_client, test_session):
        _local_users(test_session, "viewer", "disp_viewer", "disp_viewer_2")

        response = await _login(async_client)

        assert response.json()["user"]["username"] == "disp_viewer_3"

    @pytest.mark.asyncio
    async def test_a_real_user_named_like_a_numbered_name_still_signs_in(
        self, async_client, test_session,
    ):
        """Dispatcharr user ``viewer_2`` logs in after ``viewer`` took
        ``disp_viewer_2``. Its own names are tried first and it gets a free
        one, not a 500 and not the other user's account."""
        _local_users(test_session, "viewer", "disp_viewer")
        first = await _login(async_client)
        _local_users(test_session, "viewer_2")

        response = await _login(async_client, user_id="8", username="viewer_2")

        assert response.status_code == 200, response.text
        body = response.json()["user"]
        assert body["username"] == "disp_viewer_2_2"
        assert body["id"] != first.json()["user"]["id"]

    @pytest.mark.asyncio
    async def test_every_name_taken_answers_409_naming_the_conflict(
        self, async_client, test_session,
    ):
        _local_users(test_session, "viewer", "disp_viewer", "disp_viewer_2", "disp_viewer_3")
        before = _usernames(test_session)

        with patch("auth.routes._DISPATCHARR_ACCOUNT_NAME_LIMIT", 3):
            response = await _login(async_client)

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "viewer" in detail
        assert "admin" in detail
        assert _usernames(test_session) == before


class TestCollisionAtInsert:
    @pytest.mark.asyncio
    async def test_an_email_held_by_another_account_answers_409(self, async_client, test_session):
        """``users.email`` is unique too. A free name does not help when the
        Dispatcharr user's email already belongs to another ECM account."""
        from models import User

        test_session.add(User(
            username="owner", email="viewer@example.test", auth_provider="local", is_active=True,
        ))
        test_session.commit()
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.authenticate = AsyncMock(return_value=DispatcharrAuthResult(
            user_id="7", username="viewer", email="viewer@example.test",
        ))
        with patch("auth.routes.get_auth_settings", return_value=mock_dispatcharr_enabled_settings()), \
             patch("auth.providers.dispatcharr.DispatcharrClient", return_value=client):
            response = await async_client.post(
                "/api/auth/dispatcharr/login",
                json={"username": "viewer", "password": _PASSWORD},
            )

        assert response.status_code == 409, response.text
        assert "admin" in response.json()["detail"]
        assert _usernames(test_session) == ["owner"]


class TestPlainNameFlowUnchanged:
    @pytest.mark.asyncio
    async def test_a_free_plain_name_is_used(self, async_client, test_session):
        response = await _login(async_client)

        assert response.json()["user"]["username"] == "viewer"

    @pytest.mark.asyncio
    async def test_a_taken_plain_name_still_gives_disp_name(self, async_client, test_session):
        _local_users(test_session, "viewer")

        response = await _login(async_client)

        assert response.json()["user"]["username"] == "disp_viewer"
