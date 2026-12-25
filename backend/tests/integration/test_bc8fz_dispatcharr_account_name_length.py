"""A Dispatcharr login's ECM account name fits ``users.username`` (bead bc8fz).

A first Dispatcharr login names the new ECM account after the Dispatcharr
user, then ``disp_<name>``, then ``disp_<name>_2`` .. ``disp_<name>_50``
(bead umbcx). ``users.username`` is ``String(100)`` and Dispatcharr allows
longer user names (Django's default is 150), so ``disp_`` plus a 100-character
name was 105 characters. SQLite does not enforce the length, so nothing failed
here, but a backend that does would refuse the insert.

Now the Dispatcharr name is cut, always the same way, to leave room for the
``disp_`` prefix and the ``_<n>`` suffix: every candidate fits the column, the
chain is the same length (still bounded) and the same on every login. The
identity row keeps the full Dispatcharr name, and later logins match the
Dispatcharr user id, so the cut name is only a label.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from auth import routes
from models import User
from tests.integration.test_umbcx_dispatcharr_login_free_account_name import (
    _local_users,
    _login,
    _usernames,
)

USERNAME_MAX = User.__table__.c.username.type.length
LONG = "v" * 100          # exactly the column's length
LONGER = "w" * 150        # Django's default user name limit


def test_the_column_is_the_length_the_names_are_cut_to():
    assert USERNAME_MAX == 100


@pytest.mark.parametrize("length", [1, 5, 90, 94, 95, 96, 99, 100, 101, 150, 300])
def test_every_candidate_fits_the_column_and_the_chain_stays_bounded(length):
    name = "n" * length

    candidates = routes._dispatcharr_account_names(name)

    assert all(len(c) <= USERNAME_MAX for c in candidates)
    assert len(candidates) == len(set(candidates)) == routes._DISPATCHARR_ACCOUNT_NAME_LIMIT + 1
    # The same on every login.
    assert routes._dispatcharr_account_names(name) == candidates


def test_short_names_are_not_cut():
    assert routes._dispatcharr_account_names("viewer")[:4] == [
        "viewer", "disp_viewer", "disp_viewer_2", "disp_viewer_3",
    ]


def test_a_100_character_name_is_cut_before_the_suffix():
    candidates = routes._dispatcharr_account_names(LONG)

    assert candidates[0] == LONG
    assert candidates[1] == "disp_" + "v" * 95
    assert candidates[2] == "disp_" + "v" * 93 + "_2"
    assert candidates[9] == "disp_" + "v" * 93 + "_9"
    assert candidates[10] == "disp_" + "v" * 92 + "_10"
    assert candidates[-1] == "disp_" + "v" * 92 + "_50"


class TestLogin:
    @pytest.mark.asyncio
    async def test_a_100_character_name_that_is_free_is_used_as_is(self, async_client, test_session):
        response = await _login(async_client, username=LONG)

        assert response.status_code == 200, response.text
        assert response.json()["user"]["username"] == LONG

    @pytest.mark.asyncio
    async def test_a_taken_100_character_name_gets_a_cut_disp_name(self, async_client, test_session):
        _local_users(test_session, LONG)

        response = await _login(async_client, username=LONG)

        assert response.status_code == 200, response.text
        name = response.json()["user"]["username"]
        assert name == "disp_" + "v" * 95
        assert len(name) == USERNAME_MAX

    @pytest.mark.asyncio
    async def test_both_names_taken_gets_a_cut_numbered_name(self, async_client, test_session):
        _local_users(test_session, LONG, "disp_" + "v" * 95)

        response = await _login(async_client, username=LONG)

        assert response.status_code == 200, response.text
        assert response.json()["user"]["username"] == "disp_" + "v" * 93 + "_2"

    @pytest.mark.asyncio
    async def test_a_name_longer_than_the_column_is_cut_and_the_next_login_finds_it(
        self, async_client, test_session,
    ):
        from models import UserIdentity

        first = await _login(async_client, username=LONGER)
        second = await _login(async_client, username=LONGER)

        assert first.status_code == 200, first.text
        assert first.json()["user"]["username"] == "w" * USERNAME_MAX
        assert second.json()["user"]["id"] == first.json()["user"]["id"]
        test_session.expire_all()
        identity = test_session.query(UserIdentity).filter_by(provider="dispatcharr").one()
        assert identity.identifier == LONGER
        assert all(len(n) <= USERNAME_MAX for n in _usernames(test_session))

    @pytest.mark.asyncio
    async def test_every_cut_name_taken_answers_409_naming_the_names_tried(
        self, async_client, test_session,
    ):
        taken = routes._dispatcharr_account_names(LONG)[:4]
        _local_users(test_session, *taken)
        before = _usernames(test_session)

        with patch("auth.routes._DISPATCHARR_ACCOUNT_NAME_LIMIT", 3):
            response = await _login(async_client, username=LONG)

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "'disp_%s'" % ("v" * 95) in detail
        assert "admin" in detail
        assert _usernames(test_session) == before
