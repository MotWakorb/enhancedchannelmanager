"""A sync target moved to another base URL waits for a confirmed Apply (bead lpx5d).

Every apply sends this instance's harvested provider credentials to the
target. Creating a target pushes nothing until an admin confirms an Apply; a
move now leaves the target in the same state: ``destination_unconfirmed`` is
set, and the sync task refuses every apply until a manual Apply confirms the
new destination (``tests/tasks/test_lpx5d_moved_target_confirmation.py``).

Pinned here: the router sets the flag on a move and only on a move (the
comparison is ev1y8's ``destination_changed``), the read shape carries it,
and a later edit that does not move the target leaves it as it was.
"""
from __future__ import annotations

import pytest

from export_models import SyncTarget

STORED_URL = "https://b.example.com"
CREDS = {"username": "admin", "password": "stored-password-1"}
NEW_CREDS = {"username": "admin", "password": "new-password-2"}


async def _create(async_client, *, name="replica", base_url=STORED_URL):
    resp = await async_client.post(
        "/api/sync-targets",
        json={"name": name, "base_url": base_url, "credentials": CREDS},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _row(test_session, target_id) -> SyncTarget:
    test_session.expire_all()
    return test_session.query(SyncTarget).filter_by(id=target_id).first()


@pytest.mark.asyncio
async def test_a_new_target_is_not_flagged(async_client, test_session):
    created = await _create(async_client)

    assert created["destination_unconfirmed"] is False
    assert _row(test_session, created["id"]).destination_unconfirmed is False


@pytest.mark.asyncio
async def test_a_move_flags_the_target_and_the_read_shape_says_so(async_client, test_session):
    target_id = (await _create(async_client))["id"]

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}",
        json={"base_url": "https://c.example.net", "credentials": NEW_CREDS},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["destination_unconfirmed"] is True
    assert _row(test_session, target_id).destination_unconfirmed is True
    listed = (await async_client.get("/api/sync-targets")).json()
    assert [t["destination_unconfirmed"] for t in listed] == [True]
    single = (await async_client.get(f"/api/sync-targets/{target_id}")).json()
    assert single["destination_unconfirmed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"name": "renamed"},
        {"insecure": True, "sync_logos": False},
        {"credentials": NEW_CREDS},
        # Not a move: trailing slash and case are the same destination (ev1y8).
        {"base_url": "HTTPS://B.example.com/"},
    ],
)
async def test_an_edit_that_does_not_move_the_target_leaves_it_unflagged(
    async_client, test_session, body,
):
    target_id = (await _create(async_client))["id"]

    resp = await async_client.put(f"/api/sync-targets/{target_id}", json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json()["destination_unconfirmed"] is False
    assert _row(test_session, target_id).destination_unconfirmed is False


@pytest.mark.asyncio
async def test_a_later_edit_that_does_not_move_it_keeps_the_flag(async_client, test_session):
    """Renaming a moved target must not count as confirming its destination."""
    target_id = (await _create(async_client))["id"]
    await async_client.put(
        f"/api/sync-targets/{target_id}",
        json={"base_url": "https://c.example.net", "credentials": NEW_CREDS},
    )

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"name": "renamed", "enabled": False},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["destination_unconfirmed"] is True
    assert _row(test_session, target_id).destination_unconfirmed is True


@pytest.mark.asyncio
async def test_a_refused_move_does_not_flag_the_target(async_client, test_session):
    """ev1y8 refuses a move without the secrets; nothing is written, flag included."""
    target_id = (await _create(async_client))["id"]

    resp = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"base_url": "https://c.example.net"},
    )

    assert resp.status_code == 400
    assert _row(test_session, target_id).destination_unconfirmed is False
