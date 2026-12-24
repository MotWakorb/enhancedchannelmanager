"""A sync target's new base URL needs its secrets again (bead ev1y8).

``PUT /api/sync-targets/{id}`` keeps the stored credentials and the stored
Schedules Direct password when the body leaves them out, so the edit form can
save without ever holding them. Before this bead that also held when the body
changed ``base_url``: the next sync then sent the replica credentials and the
Schedules Direct password to the new host.

The rule is the one bead ivxuv set for the Settings page, compared by the same
function (``routers.settings.destination_changed``):

* a changed base URL with a stored secret left out is a 400 that names each
  missing secret, and nothing is written;
* a changed base URL with the secrets is saved (an explicit empty Schedules
  Direct password removes it, so it goes nowhere, which also satisfies it);
* a sync target sends every request to ``base_url + path``, so behind a
  path-routed proxy the path selects the instance: a path change is a move,
  like another host, port or userinfo;
* a base URL that only differs by trailing slashes or the case of the scheme
  or host needs no secret, and neither does a target with none stored;
* an edit that leaves the base URL alone still saves.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cloud_storage.crypto import decrypt_credentials
from export_models import SyncTarget

STORED_URL = "https://b.example.com"
SD_SECRET = "sd-stored-secret"


async def _create(async_client, *, credentials, sd_password=SD_SECRET, base_url=STORED_URL, name="replica"):
    body = {"name": name, "base_url": base_url, "credentials": credentials}
    if sd_password is not None:
        body["schedules_direct_password"] = sd_password
    resp = await async_client.post("/api/sync-targets", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _row(test_session, target_id) -> SyncTarget:
    test_session.expire_all()
    return test_session.query(SyncTarget).filter_by(id=target_id).first()


def _snapshot(row: SyncTarget) -> dict:
    return {
        "name": row.name,
        "base_url": row.base_url,
        "insecure": row.insecure,
        "credential_version": row.credential_version,
        "credentials": decrypt_credentials(row.credentials),
        "schedules_direct_password": (
            decrypt_credentials(row.schedules_direct_password)
            if row.schedules_direct_password else None
        ),
    }


PASSWORD_CREDS = {"username": "admin", "password": "stored-password-1"}


class TestRefusedWithoutTheSecrets:
    @pytest.mark.asyncio
    async def test_names_each_missing_secret_and_writes_nothing(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"name": "renamed", "base_url": "https://evil.example.net", "insecure": True},
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "username and password" in detail
        assert "Schedules Direct password" in detail
        assert "send credentials with the new base_url" in detail
        assert "send schedules_direct_password with the new base_url" in detail
        # Names only, never values.
        assert "stored-password-1" not in detail
        assert SD_SECRET not in detail
        # Nothing written: not the URL, and not the other fields in the body.
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_names_only_the_secret_still_missing(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://evil.example.net",
                "credentials": {"username": "admin", "password": "new-password-2"},
            },
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "Schedules Direct password" in detail
        assert "username and password" not in detail
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_an_api_key_target_names_the_api_key(self, async_client, test_session):
        target_id = await _create(
            async_client, credentials={"api_key": "stored-api-key-1234"}, sd_password=None,
        )
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://evil.example.net"},
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "API key" in detail
        assert "Schedules Direct" not in detail
        assert "stored-api-key-1234" not in detail
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "new_url",
        [
            # Userinfo in front of the stored host is another destination.
            "https://admin@b.example.com",
            "https://b.example.com@evil.example.net",
            # So is another port.
            "https://b.example.com:8443",
            "http://b.example.com:9191",
            # And another path: behind a path-routed proxy it is another instance.
            "https://b.example.com/dispatcharr",
            "https://b.example.com/dispatcharr/",
        ],
    )
    async def test_userinfo_port_or_path_is_a_move(self, async_client, test_session, new_url):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS, sd_password=None)
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"base_url": new_url})

        assert resp.status_code == 400
        assert "username and password" in resp.json()["detail"]
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_credentials_that_cannot_be_read_still_count_as_stored(
        self, async_client, test_session,
    ):
        """Fail closed: ciphertext this key cannot open is still a secret."""
        target_id = await _create(async_client, credentials=PASSWORD_CREDS, sd_password=None)
        row = _row(test_session, target_id)
        row.credentials = "not-a-fernet-token"
        test_session.commit()
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://evil.example.net"},
        )

        assert resp.status_code == 400
        assert "replica credentials are required" in resp.json()["detail"]
        assert _snapshot(_row(test_session, target_id)) == before
        assert _row(test_session, target_id).credentials == "not-a-fernet-token"

    @pytest.mark.asyncio
    async def test_other_credential_shapes_get_a_neutral_name(self, async_client, test_session):
        target_id = await _create(
            async_client, credentials={"token": "stored-token-12345"}, sd_password=None,
        )

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://evil.example.net"},
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "The sync target's replica credentials are required" in detail
        assert "stored-token-12345" not in detail

    @pytest.mark.asyncio
    async def test_a_scheme_change_is_a_move(self, async_client, test_session):
        target_id = await _create(
            async_client, credentials=PASSWORD_CREDS, sd_password=None,
            base_url="http://b.example.com",
        )
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://b.example.com"},
        )

        assert resp.status_code == 400
        assert _snapshot(_row(test_session, target_id)) == before


class TestSavedWithTheSecrets:
    @pytest.mark.asyncio
    async def test_the_move_saves_when_both_secrets_are_sent(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://c.example.com",
                "credentials": {"username": "admin", "password": "new-password-2"},
                "schedules_direct_password": "sd-new-secret",
            },
        )

        assert resp.status_code == 200, resp.text
        row = _row(test_session, target_id)
        assert row.base_url == "https://c.example.com"
        assert decrypt_credentials(row.credentials) == {
            "username": "admin", "password": "new-password-2",
        }
        assert decrypt_credentials(row.schedules_direct_password) == {
            "password": "sd-new-secret",
        }

    @pytest.mark.asyncio
    async def test_removing_the_schedules_direct_password_satisfies_it(
        self, async_client, test_session,
    ):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://c.example.com",
                "credentials": {"username": "admin", "password": "new-password-2"},
                "schedules_direct_password": "",
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["has_schedules_direct_password"] is False
        row = _row(test_session, target_id)
        assert row.base_url == "https://c.example.com"
        assert row.schedules_direct_password is None

    @pytest.mark.asyncio
    async def test_empty_credentials_satisfy_it(self, async_client, test_session):
        """``{}`` replaces the stored set with none, so nothing stored is sent.

        The target then has no credentials and its next sync fails to sign in,
        which the operator sees; no secret reaches the new host. Create also
        accepts ``{}``, so the update does not refuse what create allows.
        """
        target_id = await _create(async_client, credentials=PASSWORD_CREDS, sd_password=None)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"base_url": "https://c.example.com", "credentials": {}},
        )

        assert resp.status_code == 200, resp.text
        row = _row(test_session, target_id)
        assert row.base_url == "https://c.example.com"
        assert decrypt_credentials(row.credentials) == {}

    @pytest.mark.asyncio
    async def test_a_target_with_no_stored_secret_moves_freely(self, async_client, test_session):
        target_id = await _create(async_client, credentials={}, sd_password=None)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://c.example.com"},
        )

        assert resp.status_code == 200, resp.text
        assert _row(test_session, target_id).base_url == "https://c.example.com"


class TestNotAMove:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stored_url,new_url",
        [
            (STORED_URL, STORED_URL),
            (STORED_URL, "https://b.example.com/"),
            (STORED_URL, "https://b.example.com///"),
            (STORED_URL, "HTTPS://b.example.com"),
            (STORED_URL, "https://B.Example.COM/"),
            # The stored URL keeps its path (sync targets store it as typed).
            ("https://b.example.com/dispatcharr", "https://b.example.com/dispatcharr/"),
            ("https://b.example.com/dispatcharr/", "HTTPS://B.example.com/dispatcharr"),
        ],
    )
    async def test_needs_no_secret(self, async_client, test_session, stored_url, new_url):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS, base_url=stored_url)

        resp = await async_client.put(f"/api/sync-targets/{target_id}", json={"base_url": new_url})

        assert resp.status_code == 200, resp.text
        row = _row(test_session, target_id)
        assert row.base_url == new_url
        assert decrypt_credentials(row.credentials) == PASSWORD_CREDS
        assert decrypt_credentials(row.schedules_direct_password) == {
            "password": SD_SECRET,
        }

    @pytest.mark.asyncio
    async def test_other_edits_with_the_url_left_alone_still_save(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"name": "renamed", "insecure": True, "sync_logos": False},
        )

        assert resp.status_code == 200, resp.text
        row = _row(test_session, target_id)
        assert row.name == "renamed"
        assert row.insecure is True
        assert row.sync_logos is False
        assert row.base_url == STORED_URL
        assert decrypt_credentials(row.credentials) == PASSWORD_CREDS


@pytest.mark.parametrize(
    "new,stored,expected",
    [
        ("https://b.example.com", "https://b.example.com", False),
        ("https://b.example.com/", "https://b.example.com", False),
        ("HTTPS://B.example.com/x/", "https://b.example.com/x", False),
        ("https://b.example.com/x", "https://b.example.com", True),
        ("https://b.example.com", "https://b.example.com/x", True),
        ("https://b.example.com/y", "https://b.example.com/x", True),
        # The path keeps its case: a server may route on it.
        ("https://b.example.com/X", "https://b.example.com/x", True),
        ("https://b.example.com:8443/x", "https://b.example.com/x", True),
        ("https://u@b.example.com/x", "https://b.example.com/x", True),
        ("https://U@b.example.com/x", "https://u@b.example.com/x", True),
        ("https://c.example.com/x", "https://b.example.com/x", True),
        ("not a url", "https://b.example.com", True),
        ("https://b.example.com", "not a url", True),
        ("https://b.example.com", "http://b.example.com", True),
        ("http://b.example.com/x", "https://b.example.com/x", True),
        ("", "https://b.example.com", False),
    ],
)
def test_the_comparison_is_the_settings_one(new, stored, expected):
    from routers.settings import SYNC_TARGET_BASE_URL, destination_changed

    assert destination_changed(SYNC_TARGET_BASE_URL, new, stored) is expected


_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "frontend" / "src" / "utils" / "syncTargetBaseUrlVectors.json"
    ).read_text()
)["vectors"]


def test_there_are_vectors_to_check():
    assert len(_VECTORS) > 20


@pytest.mark.parametrize("vector", _VECTORS, ids=lambda v: repr(v["input"]))
def test_the_key_matches_the_shared_vector(vector):
    """The edit form (``syncTargetBaseUrlKey``) asks exactly when this would refuse."""
    from routers.settings import sync_target_base_url_key

    assert sync_target_base_url_key(vector["input"]) == vector["key"]


# --------------------------------------------------------------------------
# S1: a read's masked credentials written back are refused
# --------------------------------------------------------------------------


class TestMaskedCredentialsRefused:
    """The rule: a credential value that is exactly "***" followed by at most
    four characters (the read shape's mask) is refused, on create and update,
    whether or not the base URL moves. "***" with five or more characters
    after it is a real value and is accepted."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url", [STORED_URL, "https://evil.example.net"])
    async def test_a_read_echoed_back_is_refused_and_nothing_written(
        self, async_client, test_session, base_url,
    ):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)
        before = _snapshot(_row(test_session, target_id))
        read = (await async_client.get(f"/api/sync-targets/{target_id}")).json()
        assert read["credentials"] == {"username": "***", "password": "***rd-1"}

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"base_url": base_url, "credentials": read["credentials"], "name": "x"},
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "credentials.username, credentials.password hold the masked value" in detail
        assert "Enter the real value" in detail
        assert "***rd-1" not in detail
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_a_nested_masked_value_is_refused(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"credentials": {"username": "admin", "extra": {"token": "***1234"}}},
        )

        assert resp.status_code == 400
        assert "credentials.extra.token holds the masked value" in resp.json()["detail"]
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_create_refuses_a_masked_value(self, async_client, test_session):
        resp = await async_client.post(
            "/api/sync-targets",
            json={"name": "masked", "base_url": STORED_URL, "credentials": {"api_key": "***key1"}},
        )

        assert resp.status_code == 400
        assert "credentials.api_key holds the masked value" in resp.json()["detail"]
        assert test_session.query(SyncTarget).filter_by(name="masked").first() is None

    @pytest.mark.asyncio
    async def test_a_real_value_starting_with_stars_is_accepted(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"credentials": {"username": "admin", "password": "***12345"}},
        )

        assert resp.status_code == 200, resp.text
        assert decrypt_credentials(_row(test_session, target_id).credentials) == {
            "username": "admin", "password": "***12345",
        }


# --------------------------------------------------------------------------
# S2: the check and the write are one decision
# --------------------------------------------------------------------------


class TestConcurrentSecretChange:
    @pytest.mark.asyncio
    async def test_a_secret_stored_between_the_check_and_the_write_is_a_409(
        self, async_client, test_session, monkeypatch,
    ):
        """Force the interleave: another writer stores a Schedules Direct
        password for the OLD address right after this update's check passed.
        The update must not then commit the new address beside it."""
        from routers import sync_targets
        from routers.sync_targets import _encrypt_sd_password

        target_id = await _create(async_client, credentials=PASSWORD_CREDS, sd_password=None)
        check = sync_targets._require_secrets_for_new_base_url

        def check_then_concurrent_write(target, req):
            check(target, req)
            row = test_session.query(SyncTarget).filter_by(id=target_id).first()
            row.schedules_direct_password = _encrypt_sd_password("sd-for-the-old-host")
            test_session.commit()

        monkeypatch.setattr(
            sync_targets, "_require_secrets_for_new_base_url", check_then_concurrent_write,
        )

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://c.example.com",
                "credentials": {"username": "admin", "password": "new-password-2"},
            },
        )

        assert resp.status_code == 409
        assert "changed while this update" in resp.json()["detail"]
        row = _row(test_session, target_id)
        assert row.base_url == STORED_URL
        assert decrypt_credentials(row.credentials) == PASSWORD_CREDS
        assert decrypt_credentials(row.schedules_direct_password) == {
            "password": "sd-for-the-old-host",
        }

    @pytest.mark.asyncio
    async def test_no_concurrent_change_saves(self, async_client, test_session):
        target_id = await _create(async_client, credentials=PASSWORD_CREDS, sd_password=None)

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={
                "base_url": "https://c.example.com",
                "credentials": {"username": "admin", "password": "new-password-2"},
            },
        )

        assert resp.status_code == 200, resp.text
        assert _row(test_session, target_id).base_url == "https://c.example.com"


# --------------------------------------------------------------------------
# N4: no query or fragment in a newly saved base URL
# --------------------------------------------------------------------------


class TestQueryOrFragmentRefused:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "base_url",
        ["https://b.example.com/x?y=1", "https://b.example.com?", "https://b.example.com#",
         "https://b.example.com/x#top"],
    )
    async def test_create_refuses_it(self, async_client, test_session, base_url):
        resp = await async_client.post(
            "/api/sync-targets",
            json={"name": "q", "base_url": base_url, "credentials": {}},
        )

        assert resp.status_code == 400
        assert "query (?) or fragment (#)" in resp.json()["detail"]
        assert test_session.query(SyncTarget).filter_by(name="q").first() is None

    @pytest.mark.asyncio
    async def test_update_refuses_a_new_one(self, async_client, test_session):
        target_id = await _create(async_client, credentials={}, sd_password=None)
        before = _snapshot(_row(test_session, target_id))

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}", json={"base_url": "https://b.example.com/?x"},
        )

        assert resp.status_code == 400
        assert "query (?) or fragment (#)" in resp.json()["detail"]
        assert _snapshot(_row(test_session, target_id)) == before

    @pytest.mark.asyncio
    async def test_a_stored_one_is_left_alone(self, async_client, test_session):
        """Existing rows are untouched: resending the stored value still saves."""
        target_id = await _create(async_client, credentials={}, sd_password=None)
        row = _row(test_session, target_id)
        row.base_url = "https://b.example.com/x?legacy=1"
        test_session.commit()

        resp = await async_client.put(
            f"/api/sync-targets/{target_id}",
            json={"base_url": "https://b.example.com/x?legacy=1", "name": "renamed"},
        )

        assert resp.status_code == 200, resp.text
        assert _row(test_session, target_id).name == "renamed"
