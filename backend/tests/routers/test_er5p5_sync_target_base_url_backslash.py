"""A newly saved sync target base URL cannot contain a backslash (bead er5p5).

``https://evil.example\\@b.example.com`` is read as host ``b.example.com`` by
Python's ``urlsplit`` and by httpx, which is what ECM checks and connects to,
while a browser (WHATWG URL) reads ``\\`` as ``/`` and shows host
``evil.example``. The operator sees one address and sync uses another, so a
new ``base_url`` with a backslash anywhere is refused on create and update,
the same way and in the same place as a query, fragment or userinfo
(``routers.sync_targets._refuse_new_base_url_shape``). A stored row that
already has one is left alone, and still reads and syncs as before, until a
save changes its base URL.
"""
from __future__ import annotations

import pytest

from export_models import SyncTarget

BACKSLASH_URLS = [
    "https://evil.example\\@b.example.com",
    "https://b.example.com\\path",
    "https://b.example.com/a\\b",
    "https://b\\.example.com",
]


async def _create(async_client, base_url="https://b.example.com", name="replica"):
    resp = await async_client.post(
        "/api/sync-targets", json={"name": name, "base_url": base_url, "credentials": {}},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _row(test_session, target_id) -> SyncTarget:
    test_session.expire_all()
    return test_session.query(SyncTarget).filter_by(id=target_id).first()


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", BACKSLASH_URLS)
async def test_create_refuses_a_backslash(async_client, test_session, base_url):
    resp = await async_client.post(
        "/api/sync-targets", json={"name": "bs", "base_url": base_url, "credentials": {}},
    )

    assert resp.status_code == 400
    assert "backslash" in resp.json()["detail"]
    assert test_session.query(SyncTarget).filter_by(name="bs").first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", BACKSLASH_URLS)
async def test_update_refuses_a_new_backslash(async_client, test_session, base_url):
    target_id = await _create(async_client)

    resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"base_url": base_url})

    assert resp.status_code == 400
    assert "backslash" in resp.json()["detail"]
    assert _row(test_session, target_id).base_url == "https://b.example.com"


@pytest.mark.asyncio
async def test_a_stored_backslash_is_left_alone_until_the_url_changes(async_client, test_session):
    target_id = await _create(async_client)
    row = _row(test_session, target_id)
    row.base_url = BACKSLASH_URLS[0]
    test_session.commit()

    listed = await async_client.get("/api/sync-targets")
    assert listed.status_code == 200
    renamed = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"base_url": BACKSLASH_URLS[0], "name": "renamed"},
    )
    assert renamed.status_code == 200, renamed.text
    assert _row(test_session, target_id).name == "renamed"

    moved = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"base_url": BACKSLASH_URLS[1]},
    )
    assert moved.status_code == 400
    fixed = await async_client.put(
        f"/api/sync-targets/{target_id}", json={"base_url": "https://b.example.com"},
    )
    assert fixed.status_code == 200, fixed.text


@pytest.mark.asyncio
async def test_a_url_without_a_backslash_still_saves(async_client, test_session):
    target_id = await _create(async_client, base_url="https://b.example.com/ecm/")
    assert _row(test_session, target_id).base_url == "https://b.example.com/ecm/"


def test_userinfo_query_fragment_and_backslash_share_one_check():
    """One shape check for a new base URL, not one per character class."""
    from fastapi import HTTPException

    from routers import sync_targets

    for url, word in [
        ("https://b.example.com/?x", "query"),
        ("https://b.example.com#x", "fragment"),
        ("https://u:p@b.example.com", "user name or password"),
        ("https://evil.example\\@b.example.com", "backslash"),
    ]:
        with pytest.raises(HTTPException) as excinfo:
            sync_targets._refuse_new_base_url_shape(url)
        assert excinfo.value.status_code == 400
        assert word in excinfo.value.detail
    assert sync_targets._refuse_new_base_url_shape("https://b.example.com/ecm") is None
