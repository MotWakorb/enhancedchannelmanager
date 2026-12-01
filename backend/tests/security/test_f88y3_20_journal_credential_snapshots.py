"""bead enhancedchannelmanager-f88y3.20: the journal never stores or serves a
credential in ``before_value`` / ``after_value``.

WHAT WAS WRONG
--------------

``POST /api/m3u/accounts`` journaled ``after_value={"server_url": ...}``, and a
standard M3U URL carries ``username=`` / ``password=``. ``PATCH
/api/m3u/accounts/{id}`` journaled the whole request body (``after_value=
data``), so a PATCH that renamed an account and changed its password journaled
the password. The EPG source PATCH and the M3U server-group PATCH had the same
whole-body pattern, and the EPG source create journaled its URL (an Xtream
Codes ``xmltv.php`` URL carries the pair in its query). ``JournalEntry.to_dict``
scrubbed only the ``error`` / ``errors`` keys, and ``GET /api/journal`` serves
the snapshots to any signed-in user and to the MCP principal.

WHAT THIS PINS
--------------

* The source: each credential-bearing writer journals an allowlist of keys,
  and URLs with their credentials removed. Exercised through the real routers
  and the real journal database (only the Dispatcharr client is a double).
* The write: ``journal._build_journal_entry`` masks credential-named keys and
  scrubs every string of both snapshots, so a future ``after_value=data``
  cannot store a secret either.
* The read: ``JournalEntry.to_dict`` applies the same scrub to legacy rows, as
  served to a non-admin user and to the MCP sidecar principal.
* The rewrite: a NEW one-shot step scrubs the rows already stored, batched,
  idempotent, under its own marker (the f88y3.17 marker may already be set).
* The unregistered shapes from the SEC-9 notes: URL fragments, long opaque
  path tokens, and credential words in prose, with false-positive tests on
  ordinary journal text.

No credential in this file is registered with the sensitive-value registry:
the structural rules must catch them on their own, as they must for an account
ECM has not fetched yet.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import database
from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import JournalEntry, User

M3U_USER = "U20m3uUserName"
M3U_PW = "P20m3uSecretPw"
PATCH_PW = "P20patchNewPw"
PATCH_USER = "U20patchUser"
SD_USER = "E20sdUserName"
SD_KEY = "E20sdApiKeyValue"
XC_EPG_PW = "X20epgPassword"
GROUP_PW = "G20groupSecret"
# 24 characters, mixed case and digits: the shape of an opaque URL token.
PATH_TOKEN = "a8F3kQ9zR2mX7vB1nL5pT0wY"
FRAGMENT = "frag20SecretValue"
PROSE_PW = "Prose20Secret"
LOGO_TOKEN = "L20logoTokenQuery"
# A 40-character hex token (an API key or a signed path).
HEX_TOKEN = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"

M3U_URL = (
    f"http://prov-f88y320.invalid:8080/get.php?username={M3U_USER}"
    f"&password={M3U_PW}&type=m3u_plus"
)
EPG_URL = (
    f"http://epg-f88y320.invalid/xmltv.php?username={M3U_USER}&password={XC_EPG_PW}"
)

SECRETS = (
    M3U_USER, M3U_PW, PATCH_PW, PATCH_USER, SD_USER, SD_KEY, XC_EPG_PW,
    GROUP_PW, PATH_TOKEN, FRAGMENT, PROSE_PW, LOGO_TOKEN, HEX_TOKEN,
)


def _assert_clean(payload) -> None:
    serialized = payload if isinstance(payload, str) else json.dumps(payload)
    leaked = [secret for secret in SECRETS if secret in serialized]
    assert leaked == [], f"leaked {leaked} in {serialized[:800]}"


def _stored_rows(session) -> list[JournalEntry]:
    session.expire_all()
    return session.query(JournalEntry).order_by(JournalEntry.id).all()


def _stored_text(rows) -> str:
    return "\n".join(
        "|".join(str(value) for value in (
            row.entity_name, row.description, row.before_value, row.after_value,
        ))
        for row in rows
    )


# ---------------------------------------------------------------------------
# The source: credential-bearing writers, through the real routers and DB
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m3u_account_create_never_stores_or_serves_credentials(
    async_client, test_session,
):
    client = AsyncMock()
    client.create_m3u_account.return_value = {"id": 5, "name": "Prov 20"}
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Prov 20", "server_url": M3U_URL,
            "username": M3U_USER, "password": M3U_PW, "account_type": "STD",
        })
    assert response.status_code == 200, response.text

    rows = _stored_rows(test_session)
    assert len(rows) == 1
    _assert_clean(_stored_text(rows))
    after = json.loads(rows[0].after_value)
    assert after["name"] == "Prov 20"
    # Where the account points survives; only the credentials are gone.
    assert after["server_url"].startswith("http://prov-f88y320.invalid:8080/get.php?")
    assert "type=m3u_plus" in after["server_url"]

    served = await async_client.get("/api/journal")
    assert served.status_code == 200, served.text
    _assert_clean(served.text)


@pytest.mark.asyncio
async def test_m3u_account_create_masks_an_opaque_path_token(async_client, test_session):
    client = AsyncMock()
    client.create_m3u_account.return_value = {"id": 6, "name": "Tokened"}
    url = f"https://cdn-f88y320.invalid/playlist/{PATH_TOKEN}/tv.m3u#{FRAGMENT}"
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.post(
            "/api/m3u/accounts", json={"name": "Tokened", "server_url": url},
        )
    assert response.status_code == 200, response.text

    rows = _stored_rows(test_session)
    _assert_clean(_stored_text(rows))
    after = json.loads(rows[0].after_value)
    assert after["server_url"].startswith("https://cdn-f88y320.invalid/playlist/")
    assert after["server_url"].endswith("/tv.m3u#***REDACTED***")


@pytest.mark.asyncio
async def test_m3u_account_patch_journals_no_credential_field(async_client, test_session):
    client = AsyncMock()
    client.get_m3u_account.return_value = {
        "id": 5, "name": "Prov 20", "is_active": True,
        "username": M3U_USER, "password": M3U_PW, "server_url": M3U_URL,
    }
    client.patch_m3u_account.return_value = {"id": 5, "name": "Prov 20b"}
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.patch("/api/m3u/accounts/5", json={
            "name": "Prov 20b", "is_active": False,
            "username": PATCH_USER, "password": PATCH_PW,
            "server_url": f"http://{PATCH_USER}:{PATCH_PW}@prov-f88y320.invalid/x.m3u",
        })
    assert response.status_code == 200, response.text

    rows = _stored_rows(test_session)
    assert len(rows) == 1
    _assert_clean(_stored_text(rows))
    assert json.loads(rows[0].after_value) == {"name": "Prov 20b", "is_active": False}
    assert json.loads(rows[0].before_value) == {"is_active": True}

    served = await async_client.get("/api/journal")
    _assert_clean(served.text)
    assert served.json()["results"][0]["after_value"] == {
        "name": "Prov 20b", "is_active": False,
    }


@pytest.mark.asyncio
async def test_m3u_account_put_journals_no_credential_field(async_client, test_session):
    client = AsyncMock()
    client.get_m3u_account.return_value = {"id": 5, "name": "Prov 20"}
    client.update_m3u_account.return_value = {"id": 5, "name": "Prov 20c"}
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.put("/api/m3u/accounts/5", json={
            "name": "Prov 20c", "server_url": M3U_URL,
            "username": PATCH_USER, "password": PATCH_PW,
        })
    assert response.status_code == 200, response.text
    rows = _stored_rows(test_session)
    _assert_clean(_stored_text(rows))
    assert json.loads(rows[0].after_value) == {"name": "Prov 20c"}


@pytest.mark.asyncio
async def test_m3u_server_group_patch_journals_only_its_own_fields(
    async_client, test_session,
):
    client = AsyncMock()
    client.get_server_groups.return_value = [
        {"id": 3, "name": "Group 20", "account_ids": [1]},
    ]
    client.update_server_group.return_value = {"id": 3, "name": "Group 20b"}
    with patch("routers.m3u.get_client", return_value=client):
        response = await async_client.patch("/api/m3u/server-groups/3", json={
            "name": "Group 20b", "account_ids": [1, 2], "password": GROUP_PW,
        })
    assert response.status_code == 200, response.text
    rows = _stored_rows(test_session)
    assert len(rows) == 1
    _assert_clean(_stored_text(rows))
    assert json.loads(rows[0].after_value) == {"name": "Group 20b", "account_ids": [1, 2]}


@pytest.mark.asyncio
async def test_epg_source_create_never_stores_the_url_credentials(
    async_client, test_session,
):
    client = AsyncMock()
    client.create_epg_source.return_value = {"id": 9, "name": "XC Guide"}
    with patch("routers.epg.get_client", return_value=client):
        response = await async_client.post("/api/epg/sources", json={
            "name": "XC Guide", "source_type": "xmltv", "url": EPG_URL,
        })
    assert response.status_code == 200, response.text
    rows = _stored_rows(test_session)
    assert len(rows) == 1
    _assert_clean(_stored_text(rows))
    after = json.loads(rows[0].after_value)
    assert after["name"] == "XC Guide"
    assert after["url"].startswith("http://epg-f88y320.invalid/xmltv.php?")


@pytest.mark.asyncio
async def test_epg_source_patch_journals_no_credential_field(async_client, test_session):
    client = AsyncMock()
    client.get_epg_source.return_value = {"id": 9, "name": "SD", "enabled": True}
    client.update_epg_source.return_value = {"id": 9, "name": "SD"}
    with patch("routers.epg.get_client", return_value=client), \
         patch("routers.epg.get_cache"):
        response = await async_client.patch("/api/epg/sources/9", json={
            "name": "SD", "is_active": True, "refresh_interval": 12,
            "username": SD_USER, "api_key": SD_KEY, "password": SD_KEY,
            "url": EPG_URL,
        })
    assert response.status_code == 200, response.text
    rows = _stored_rows(test_session)
    assert len(rows) == 1
    _assert_clean(_stored_text(rows))
    after = json.loads(rows[0].after_value)
    assert set(after) == {"name", "is_active", "refresh_interval", "url"}
    assert after["refresh_interval"] == 12
    assert after["url"].startswith("http://epg-f88y320.invalid/xmltv.php?")


@pytest.mark.asyncio
async def test_bulk_commit_logo_row_never_stores_a_logo_url_token(
    async_client, test_session,
):
    import asyncio

    from routers import channels as router_module

    logo_url = f"https://logos-f88y320.invalid/l/{PATH_TOKEN}/espn.png?token={LOGO_TOKEN}"
    client = AsyncMock()
    client.get_channels.return_value = {"results": [], "count": 0, "next": None}
    client.get_streams_by_ids.return_value = []
    client.get_channel_profiles.return_value = []
    client.get_channel_groups.return_value = [{"id": 1, "name": "Default Group"}]
    client.get_logos.return_value = {"results": [], "next": None}
    client.create_logo.return_value = {"id": 55, "name": "ESPN", "url": logo_url}
    client.create_channel.return_value = {"id": 77, "name": "ESPN", "channel_number": 1}

    router_module._BULK_COMMIT_JOBS.clear()
    try:
        with patch("routers.channels.get_client", return_value=client):
            response = await async_client.post("/api/channels/bulk-commit", json={
                "operations": [{
                    "type": "createChannel", "tempId": -1, "name": "ESPN",
                    "logoUrl": logo_url,
                }],
                "continueOnError": True,
            })
            assert response.status_code == 202, response.text
            job_id = response.json()["job_id"]
            for _ in range(200):
                await asyncio.sleep(0)
                poll = (await async_client.get(f"/api/channels/bulk-commit/{job_id}")).json()
                if poll["status"] in ("completed", "failed"):
                    break
            assert poll["status"] == "completed", poll
    finally:
        router_module._BULK_COMMIT_JOBS.clear()

    rows = _stored_rows(test_session)
    logo_rows = [row for row in rows if row.action_type == "logo_create"]
    assert len(logo_rows) == 1, [(r.action_type, r.description) for r in rows]
    _assert_clean(_stored_text(rows))
    after = json.loads(logo_rows[0].after_value)
    assert after["name"] == "ESPN"
    assert after["url"].startswith("https://logos-f88y320.invalid/l/")
    assert "/espn.png?token=" in after["url"]


# ---------------------------------------------------------------------------
# The write: defence in depth at journal._build_journal_entry
# ---------------------------------------------------------------------------


def test_log_entry_masks_credential_keys_and_scrubs_every_string(test_session):
    import journal

    with patch("journal.get_session", return_value=test_session), \
         patch.object(test_session, "close"):
        entry = journal.log_entry(
            category="settings", action_type="update", entity_name="Anything",
            description=f"Account updated; password changed to {PROSE_PW}",
            before_value={"password": M3U_PW, "nested": [{"api_key": SD_KEY}]},
            after_value={
                "name": "Kept Name",
                "username": PATCH_USER,
                "token": LOGO_TOKEN,
                "webhook_url": f"https://hooks.invalid/{PATH_TOKEN}",
                "url": M3U_URL,
                "notes": [f"see https://h.invalid/x#{FRAGMENT}"],
                "count": 3,
                "enabled": True,
                "empty_password": None,
            },
        )
    assert entry is not None
    rows = _stored_rows(test_session)
    _assert_clean(_stored_text(rows))
    before = json.loads(rows[0].before_value)
    after = json.loads(rows[0].after_value)
    assert before == {"password": "***REDACTED***", "nested": [{"api_key": "***REDACTED***"}]}
    assert after["name"] == "Kept Name"
    assert after["username"] == "***REDACTED***"
    assert after["token"] == "***REDACTED***"
    assert after["webhook_url"] == "***REDACTED***"
    assert after["count"] == 3 and after["enabled"] is True
    assert after["empty_password"] is None
    assert rows[0].description.startswith("Account updated; password changed to ")


def test_log_entry_stores_ordinary_snapshots_byte_identical(test_session):
    """The write scrub is a no-op on snapshots that carry nothing sensitive."""
    import journal

    before = {"channel_number": 7, "name": "ESPN 2 HD", "streams": [11, 22]}
    after = {
        "name": "ESPN 2", "logo_url": "https://logos.example.com/channels/espn-2-hd.png",
        "tvg_id": "ESPN2.us", "uuid": "550e8400-e29b-41d4-a716-446655440000",
        "stream_ids": [123456789, 987654321],
    }
    with patch("journal.get_session", return_value=test_session), \
         patch.object(test_session, "close"):
        journal.log_entry(
            category="channel", action_type="update", entity_name="ESPN 2",
            description="Updated channel: name", before_value=before, after_value=after,
        )
    rows = _stored_rows(test_session)
    assert rows[0].before_value == json.dumps(before)
    assert rows[0].after_value == json.dumps(after)


# ---------------------------------------------------------------------------
# The read: legacy rows, served to a non-admin user and to the MCP principal
# ---------------------------------------------------------------------------

SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-f88y3-20>", "<synthetic-confirmation-key-f88y3-20>"
)


class _Posture:
    def __init__(self, *, sidecar=False):
        self.sidecar = sidecar
        self._stack = ExitStack()

    def __enter__(self):
        posture = SimpleNamespace(require_auth=True, setup_complete=True)
        enter = self._stack.enter_context
        enter(patch("main.get_auth_settings", return_value=posture))
        enter(patch("auth.dependencies.get_auth_settings", return_value=posture))
        if self.sidecar:
            for target in ("main", "auth.dependencies"):
                enter(patch(f"{target}.load_mcp_service_credentials",
                            return_value=SIDECAR_CREDENTIALS))
                enter(patch(f"{target}.get_settings",
                            return_value=SimpleNamespace(mcp_api_key="")))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


def _legacy_rows() -> list[dict]:
    return [
        {
            "category": "m3u", "action_type": "create", "entity_name": "Prov 20",
            "description": "Created M3U account 'Prov 20'",
            "after_value": json.dumps({"name": "Prov 20", "server_url": M3U_URL}),
        },
        {
            "category": "m3u", "action_type": "update", "entity_name": "Prov 20",
            "description": "M3U account renamed to 'Prov 20b'",
            "before_value": json.dumps({"is_active": True}),
            "after_value": json.dumps({
                "name": "Prov 20b", "password": PATCH_PW, "username": PATCH_USER,
            }),
        },
        {
            "category": "epg", "action_type": "update", "entity_name": "SD",
            "description": f"Updated EPG source 'SD' from https://h.invalid/g#{FRAGMENT}",
            "after_value": json.dumps({"api_key": SD_KEY, "url": EPG_URL}),
        },
        {
            "category": "channel", "action_type": "update", "entity_name": "ESPN",
            "description": "Renamed channel 'ESPN HD' to 'ESPN'",
            "before_value": json.dumps({"name": "ESPN HD"}),
            "after_value": json.dumps({"name": "ESPN"}),
        },
    ]


def _seed_legacy(session) -> None:
    for row in _legacy_rows():
        session.add(JournalEntry(timestamp=datetime(2026, 10, 1), user_initiated=True, **row))
    session.commit()


def _assert_served(results) -> None:
    by_name = {}
    for row in results:
        by_name.setdefault(row["entity_name"], []).append(row)
    renamed = [r for r in by_name["Prov 20"] if r["action_type"] == "update"][0]
    assert renamed["after_value"] == {
        "name": "Prov 20b", "password": "***REDACTED***", "username": "***REDACTED***",
    }
    assert by_name["ESPN"][0]["after_value"] == {"name": "ESPN"}
    assert by_name["ESPN"][0]["description"] == "Renamed channel 'ESPN HD' to 'ESPN'"


@pytest.mark.asyncio
async def test_journal_api_serves_no_credentials_to_a_non_admin(async_client, test_session):
    _seed_legacy(test_session)
    user = User(
        username="f88y3-20-regular", email="r@example.com", is_admin=False,
        is_active=True, auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    test_session.refresh(user)
    headers = {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}
    with _Posture():
        response = await async_client.get("/api/journal", headers=headers)
    assert response.status_code == 200, response.text
    _assert_clean(response.text)
    _assert_served(response.json()["results"])


@pytest.mark.asyncio
async def test_journal_api_serves_no_credentials_to_the_mcp_principal(
    async_client, test_session,
):
    _seed_legacy(test_session)
    headers = {
        "Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(SIDECAR_CREDENTIALS, "GET", "/api/journal", None),
    }
    with _Posture(sidecar=True):
        response = await async_client.get("/api/journal", headers=headers)
    assert response.status_code == 200, response.text
    _assert_clean(response.text)
    _assert_served(response.json()["results"])


# ---------------------------------------------------------------------------
# The rewrite: a new one-shot step for the rows already stored
# ---------------------------------------------------------------------------


def _file_engine(db_file: Path):
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _seed_journal_file_db(db_file: Path, rows: list[dict]):
    from sqlalchemy.orm import sessionmaker

    engine = _file_engine(db_file)
    JournalEntry.__table__.create(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        for row in rows:
            session.add(JournalEntry(timestamp=datetime(2026, 10, 1), user_initiated=False, **row))
        session.commit()
    finally:
        session.close()
    return engine


def _read_all(db_file: Path):
    with sqlite3.connect(db_file) as raw:
        return raw.execute(
            "SELECT description, before_value, after_value FROM journal_entries ORDER BY id"
        ).fetchall()


class _CountingConn:
    def __init__(self, conn):
        self._conn = conn
        self.commits = 0
        self.updates = 0

    def execute(self, statement, *args, **kwargs):
        if str(statement).startswith("UPDATE journal_entries"):
            self.updates += 1
        return self._conn.execute(statement, *args, **kwargs)

    def commit(self):
        self.commits += 1
        return self._conn.commit()


def test_credential_rewrite_scrubs_stored_snapshots_batched_and_idempotent(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _seed_journal_file_db(db_file, _legacy_rows())
    try:
        # The f88y3.17 rewrite already ran on this install: its marker must
        # not stop this one.
        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(conn)
        assert database._SCRUB_JOURNAL_CREDENTIALS_MARKER != (
            database._SCRUB_LEGACY_JOURNAL_MARKER
        )

        with engine.connect() as conn:
            counted = _CountingConn(conn)
            database._migrate_scrub_journal_credential_values(counted, batch_size=2)
        # Four rows in batches of two (two commits) plus the marker's.
        assert counted.commits == 3
        # Only the three rows that carried a credential were written.
        assert counted.updates == 3

        first = _read_all(db_file)
        _assert_clean(json.dumps(first))
        assert json.loads(first[1][2]) == {
            "name": "Prov 20b", "password": "***REDACTED***", "username": "***REDACTED***",
        }
        assert first[3] == (
            "Renamed channel 'ESPN HD' to 'ESPN'",
            json.dumps({"name": "ESPN HD"}), json.dumps({"name": "ESPN"}),
        )

        # Rerun past the marker: nothing changes, one marker row.
        with engine.connect() as conn:
            again_conn = _CountingConn(conn)
            database._migrate_scrub_journal_credential_values(again_conn, batch_size=2)
        assert again_conn.updates == 0
        assert _read_all(db_file) == first
        with sqlite3.connect(db_file) as raw:
            markers = raw.execute(
                "SELECT COUNT(*) FROM ecm_oneshot_migrations WHERE name=?",
                (database._SCRUB_JOURNAL_CREDENTIALS_MARKER,),
            ).fetchone()[0]
        assert markers == 1

        # A concurrent startup that also passed the marker check re-scrubs
        # already-clean rows: no writes, and its marker insert is ignored.
        with engine.connect() as conn:
            conn.execute(text("DELETE FROM ecm_oneshot_migrations WHERE name=:n"),
                         {"n": database._SCRUB_JOURNAL_CREDENTIALS_MARKER})
            conn.commit()
            third = _CountingConn(conn)
            database._migrate_scrub_journal_credential_values(third, batch_size=2)
        assert third.updates == 0
        assert _read_all(db_file) == first
    finally:
        engine.dispose()


def test_run_migrations_wires_the_credential_rewrite(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _file_engine(db_file)
    database.Base.metadata.create_all(bind=engine)
    from sqlalchemy.orm import sessionmaker

    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        _seed_legacy(session)
    finally:
        session.close()
    try:
        database._run_migrations(engine)
    finally:
        engine.dispose()
    _assert_clean(json.dumps(_read_all(db_file)))


# ---------------------------------------------------------------------------
# Unregistered secret shapes (SEC-9 notes) and their false-positive bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text_in", [
    f"from http://h.invalid/x.m3u#{FRAGMENT}",
    f"from https://h.invalid/cb#access_token={PATH_TOKEN}&x=1",
    f"from https://cdn.h.invalid/t/{PATH_TOKEN}/logo.png",
    f"from https://cdn.h.invalid/{PATH_TOKEN}",
    f"from https://cdn.h.invalid/k/{HEX_TOKEN}/x.png",
    f"password changed to {PROSE_PW}",
    f"Password was reset to {PROSE_PW}.",
    f"token set to {PROSE_PW}",
    f"api key updated to {PROSE_PW}",
    f"password={PROSE_PW}",
    f"password: {PROSE_PW}",
    f"token={PROSE_PW}",
])
def test_unregistered_shapes_are_masked(text_in):
    from log_utils import redact_stored_credentials

    out = redact_stored_credentials(text_in)
    _assert_clean(out)
    assert redact_stored_credentials(out) == out


@pytest.mark.parametrize("text_in", [
    "Created logo 'ESPN' from https://logos.example.com/channels/espn-hd.png",
    "Created logo 'Fox' from https://i.imgur.com/AbC123x.png",
    "from https://cdn.example.com/images/fox-sports-1-hd-logo-2024-transparent.png",
    "from https://cdn.example.com/images/fox_sports_1_hd_logo_2024_transparent.png",
    "from https://logos.example.com/550e8400-e29b-41d4-a716-446655440000.png",
    "from https://cdn.example.com/media/2024/11/30/channel-logo.png",
    "from https://docs.example.com/guide#top",
    "from https://docs.example.com/guide#L10",
    "from http://10.0.0.5:9191/api/channels/1234567890/",
    "Renamed channel 'ESPN HD' to 'ESPN'",
    "Renamed channel 'The Password Show' to 'Password Game HD'",
    "Merged stream 123456789 into channel 'Fox Sports 1'",
    "Channel uuid 550e8400-e29b-41d4-a716-446655440000 updated",
    "M3U account renamed to 'Password Provider'",
    "Updated M3U account 'Prov': password changed",
    "Assigned EPG 'ESPN2.us' (tvg_id ESPNHD.us) to channel 42",
    "Created EPG source 'Schedules Direct' (token refresh every 24h)",
])
def test_ordinary_journal_text_is_unchanged(text_in):
    from log_utils import redact_stored_credentials

    assert redact_stored_credentials(text_in) == text_in


def test_sec9_probe_cases_no_longer_leak():
    """The SEC-9 probe (sec9-probes/probe_credonly.py), with its path token
    at the length the opaque-segment rule covers (see the CHANGELOG entry:
    an 11-character segment is below the threshold on purpose)."""
    from log_utils import redact_stored_credentials

    secret = "Q9secretVAL"
    long_token = "Q9secretVALq7Lm2Xa4Tz8R"  # 23 characters
    cases = {
        "fragment": f"from http://h/x.m3u#{secret}",
        "path_token": f"from https://cdn.h/t/{long_token}/logo.png",
        "bare_password_text": f"password changed to {secret}",
        "bare_kv_password": f"password={secret}",
        "bare_kv_colon": f"password: {secret}",
        "bearer": f"Authorization: Bearer {secret}",
        "query_token": f"from http://h/x.png?token={secret}",
    }
    for name, value in cases.items():
        out = redact_stored_credentials(value)
        assert secret not in out, (name, out)
