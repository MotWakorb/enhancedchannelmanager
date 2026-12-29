"""A sync target's base URL never shows its userinfo (bead g1aw4).

``base_url`` is stored as typed (bead ev1y8), so a URL typed as
``https://user:pass@host`` kept the user name and password in it, and every
read returned it verbatim: ``GET /api/sync-targets``, ``GET /{id}``, the
create and update responses, and through them the MCP ``list_sync_targets``
and ``delete_sync_target`` preview, which printed it into the agent
transcript. Credentials have their own masked ``credentials`` field; a
secret in the URL bypassed that mask.

The rule pinned here:

* every read shape replaces the userinfo with ``***REDACTED***`` and keeps
  the scheme, host, port and path, so the row still says where it points;
* a new ``base_url`` with userinfo is refused at save (400, nothing written),
  on create and on an update that changes it;
* an existing row that already carries userinfo is not broken: the edit
  form sends back the redacted URL it was shown, and that is read as the
  stored URL (unchanged, no secrets asked for, the stored URL kept).
"""
from __future__ import annotations

import pytest

from cloud_storage.crypto import encrypt_credentials
from export_models import SyncTarget

# Test-only values, built so no scanner reads them as a credential.
_USER = "replica-" + "user"
_PASS = "replica-" + "pass-" + "value"
_STORED_URL = f"https://{_USER}:{_PASS}@b.example.com:8443/dispatcharr"
_REDACTED_URL = "https://***REDACTED***@b.example.com:8443/dispatcharr"


def _legacy_row(test_session, *, base_url: str = _STORED_URL, name: str = "legacy") -> int:
    """A row saved before this bead, with userinfo in its base URL."""
    row = SyncTarget(
        name=name,
        base_url=base_url,
        credentials=encrypt_credentials({"username": "admin", "password": "stored-password-1"}),
    )
    test_session.add(row)
    test_session.commit()
    return row.id


def _stored_url(test_session, target_id: int) -> str:
    test_session.expire_all()
    return test_session.query(SyncTarget).filter_by(id=target_id).first().base_url


def _assert_no_userinfo(text: str) -> None:
    assert _PASS not in text
    assert _USER not in text


class TestReadShapes:
    @pytest.mark.asyncio
    async def test_list_redacts_userinfo_and_keeps_the_address(self, async_client, test_session):
        _legacy_row(test_session)

        resp = await async_client.get("/api/sync-targets")

        assert resp.status_code == 200
        _assert_no_userinfo(resp.text)
        (target,) = resp.json()
        assert target["base_url"] == _REDACTED_URL

    @pytest.mark.asyncio
    async def test_get_one_redacts_userinfo(self, async_client, test_session):
        target_id = _legacy_row(test_session)

        resp = await async_client.get(f"/api/sync-targets/{target_id}")

        assert resp.status_code == 200
        _assert_no_userinfo(resp.text)
        assert resp.json()["base_url"] == _REDACTED_URL

    @pytest.mark.asyncio
    async def test_update_response_redacts_userinfo(self, async_client, test_session):
        target_id = _legacy_row(test_session)

        resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"enabled": False})

        assert resp.status_code == 200, resp.text
        _assert_no_userinfo(resp.text)
        assert resp.json()["base_url"] == _REDACTED_URL

    @pytest.mark.asyncio
    async def test_a_url_without_userinfo_is_returned_as_typed(self, async_client):
        resp = await async_client.post(
            "/api/sync-targets",
            json={"name": "plain", "base_url": "https://B.example.com/x/", "credentials": {}},
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["base_url"] == "https://B.example.com/x/"


class TestSaveRefusesUserinfo:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", [
        f"https://{_USER}:{_PASS}@b.example.com",
        f"https://{_USER}@b.example.com",
        "https://b.example.com@evil.example.net",
        "https://:" + _PASS + "@b.example.com",
    ], ids=["user-pass", "user-only", "lookalike", "pass-only"])
    async def test_create_with_userinfo_is_refused(self, async_client, test_session, url):
        resp = await async_client.post(
            "/api/sync-targets", json={"name": "new", "base_url": url, "credentials": {}},
        )

        assert resp.status_code == 400, resp.text
        assert "user name or password" in resp.json()["detail"]
        _assert_no_userinfo(resp.text)
        assert test_session.query(SyncTarget).filter_by(name="new").count() == 0

    @pytest.mark.asyncio
    async def test_update_to_a_url_with_userinfo_is_refused_even_with_credentials(
        self, async_client, test_session,
    ):
        resp = await async_client.post(
            "/api/sync-targets",
            json={"name": "plain", "base_url": "https://b.example.com", "credentials": {"api_key": "k" * 12}},
        )
        target_id = resp.json()["id"]

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"base_url": f"https://{_USER}:{_PASS}@c.example.com", "credentials": {"api_key": "n" * 12}},
        )

        assert resp.status_code == 400, resp.text
        assert "user name or password" in resp.json()["detail"]
        assert _stored_url(test_session, target_id) == "https://b.example.com"


class TestExistingRowsKeepWorking:
    @pytest.mark.asyncio
    async def test_the_edit_form_sending_back_the_redacted_url_keeps_the_stored_one(
        self, async_client, test_session,
    ):
        """The edit form shows the read shape and sends ``base_url`` back on
        Save. That is the same destination, so no secrets are asked for and
        the stored URL, userinfo included, is kept."""
        target_id = _legacy_row(test_session)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"name": "renamed", "base_url": _REDACTED_URL},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "renamed"
        assert resp.json()["base_url"] == _REDACTED_URL
        assert _stored_url(test_session, target_id) == _STORED_URL

    @pytest.mark.asyncio
    async def test_resending_the_stored_url_verbatim_is_unchanged(self, async_client, test_session):
        target_id = _legacy_row(test_session)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": _STORED_URL},
        )

        assert resp.status_code == 200, resp.text
        assert _stored_url(test_session, target_id) == _STORED_URL

    @pytest.mark.asyncio
    async def test_moving_a_legacy_row_still_needs_its_secrets(self, async_client, test_session):
        target_id = _legacy_row(test_session)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://c.example.com"},
        )

        assert resp.status_code == 400, resp.text
        assert "send credentials with the new base_url" in resp.json()["detail"]
        assert _stored_url(test_session, target_id) == _STORED_URL

    @pytest.mark.asyncio
    async def test_a_legacy_row_can_drop_its_userinfo(self, async_client, test_session):
        target_id = _legacy_row(test_session)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://b.example.com:8443/dispatcharr",
                "credentials": {"username": "admin", "password": "new-password-2"},
            },
        )

        assert resp.status_code == 200, resp.text
        assert _stored_url(test_session, target_id) == "https://b.example.com:8443/dispatcharr"


def test_redaction_helper_vectors():
    from routers.sync_targets import redacted_base_url

    assert redacted_base_url(_STORED_URL) == _REDACTED_URL
    assert redacted_base_url("https://b.example.com/x") == "https://b.example.com/x"
    assert redacted_base_url("https://u@[::1]:9191") == "https://***REDACTED***@[::1]:9191"
    assert _PASS not in redacted_base_url("https://u:" + _PASS + "%40x@b.example.com")
