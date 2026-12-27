"""Cloud-target credentials against every sink that could carry them
(enhancedchannelmanager-f88y3.22).

``credential_sentinel.CREDENTIAL_SECRET_KEYS`` does not name the cloud
adapters' credential keys: S3 ``access_key_id`` / ``secret_access_key``, Google
Drive ``service_account_json``, Dropbox ``app_key`` / ``app_secret`` and
OneDrive ``client_id`` / ``tenant_id``. That list drives backup redaction, the
debug bundle's value harvest and journal key masking, so the question is
whether any of those sinks ever holds the decrypted values. Each test below
creates real targets through the API with real Fernet encryption under a
temporary key, then reads the sink itself:

(a) the backup artifacts: the legacy ZIP, the standard DBAS artifact and the
    passphrase-encrypted credential-carrying DBAS artifact;
(b) the debug bundle, fed the log lines the cloud-target requests emitted;
(c) the journal rows those requests wrote;
(d) the cloud-target API responses;
(e) the log records those requests emitted.

None of them carries a plaintext value. The standard artifacts drop the
``cloud_storage_targets`` table; the credential-carrying artifact keeps its
Fernet ciphertext but never the ``.export_key`` that would decrypt it. These
tests pin that, so the canonical key list stays unwidened (``client_id`` and
``tenant_id`` are identifiers, and ``client_id`` names Dispatcharr connection
ids elsewhere).
"""
from __future__ import annotations

import json
import logging
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
import export_models  # noqa: F401 - registers cloud_storage_targets on Base
from cloud_storage import crypto
from dbas import artifact_crypto
from export_models import CloudStorageTarget
from models import JournalEntry
from routers import backup as backup_mod

S3_ACCESS_KEY_ID = "F22S3ACCESSKEYIDPLAIN01"
S3_SECRET_ACCESS_KEY = "f22-s3-secret-access-key-PLAIN-02"
GDRIVE_PRIVATE_KEY_BODY = "F22GDRIVEPRIVATEKEYBODYPLAIN03"
GDRIVE_PRIVATE_KEY_ID = "f22privatekeyidPLAIN04"
GDRIVE_SERVICE_ACCOUNT_JSON = json.dumps({
    "type": "service_account",
    "project_id": "f22-project",
    "private_key_id": GDRIVE_PRIVATE_KEY_ID,
    "private_key": (
        "-----BEGIN PRIVATE KEY-----\n" + GDRIVE_PRIVATE_KEY_BODY
        + "\n-----END PRIVATE KEY-----\n"
    ),
    "client_email": "f22-sa@f22-project.iam.gserviceaccount.com",
})
DROPBOX_APP_KEY = "f22dropboxappkeyPLAIN05"
DROPBOX_APP_SECRET = "f22dropboxappsecretPLAIN06"
DROPBOX_ACCESS_TOKEN = "f22dropboxaccesstokenPLAIN07"
ONEDRIVE_CLIENT_ID = "f22c11e7-0000-4000-8000-00000000cafe"
ONEDRIVE_CLIENT_SECRET = "f22onedriveclientsecretPLAIN08"
ONEDRIVE_TENANT_ID = "f22a7e2a-0000-4000-8000-00000000beef"

TARGETS = {
    "s3": {
        "bucket_name": "f22-bucket",
        "region": "us-east-1",
        "access_key_id": S3_ACCESS_KEY_ID,
        "secret_access_key": S3_SECRET_ACCESS_KEY,
    },
    "gdrive": {
        "folder_id": "f22-folder",
        "service_account_json": GDRIVE_SERVICE_ACCOUNT_JSON,
    },
    "dropbox": {
        "access_token": DROPBOX_ACCESS_TOKEN,
        "app_key": DROPBOX_APP_KEY,
        "app_secret": DROPBOX_APP_SECRET,
    },
    "onedrive": {
        "client_id": ONEDRIVE_CLIENT_ID,
        "client_secret": ONEDRIVE_CLIENT_SECRET,
        "tenant_id": ONEDRIVE_TENANT_ID,
        "drive_id": "b!f88y3-22-drive",  # required since bead hqn9c; not a secret
    },
}

# Every plaintext value under the bead's key names, plus the private key inside
# the service-account blob (a sink could carry the blob's parts, not the blob).
PLAINTEXT = {
    "s3.access_key_id": S3_ACCESS_KEY_ID,
    "s3.secret_access_key": S3_SECRET_ACCESS_KEY,
    "gdrive.service_account_json": GDRIVE_SERVICE_ACCOUNT_JSON,
    "gdrive.private_key": GDRIVE_PRIVATE_KEY_BODY,
    "gdrive.private_key_id": GDRIVE_PRIVATE_KEY_ID,
    "dropbox.app_key": DROPBOX_APP_KEY,
    "dropbox.app_secret": DROPBOX_APP_SECRET,
    "dropbox.access_token": DROPBOX_ACCESS_TOKEN,
    "onedrive.client_id": ONEDRIVE_CLIENT_ID,
    "onedrive.client_secret": ONEDRIVE_CLIENT_SECRET,
    "onedrive.tenant_id": ONEDRIVE_TENANT_ID,
}

PASSPHRASE = "f22-migration-passphrase"


def _found(blob, needles: dict) -> list[str]:
    """Names of the needles whose value occurs in ``blob`` (str or bytes).

    A JSON-escaped spelling counts too: the service-account blob contains
    quotes and newlines, so a JSON sink would hold it escaped.
    """
    raw = blob if isinstance(blob, bytes) else blob.encode("utf-8")
    hits = []
    for name, value in needles.items():
        spellings = {value, json.dumps(value)[1:-1]}
        if any(s.encode("utf-8") in raw for s in spellings):
            hits.append(name)
    return hits


@pytest.fixture
def fernet_key(tmp_path):
    """A real Fernet key under ``tmp_path``; returns the key file's path."""
    key_dir = tmp_path / "keydir"
    key_dir.mkdir()
    key_file = key_dir / ".export_key"
    crypto.reset_key_cache()
    with patch.object(crypto, "KEY_FILE", key_file), patch.object(crypto, "CONFIG_DIR", key_dir):
        crypto._get_fernet()
        assert key_file.exists()
        yield key_file
    crypto.reset_key_cache()


async def _create_targets(async_client) -> dict:
    """Create, update and list one target per provider. Returns the responses."""
    responses = {"create": [], "update": [], "list": None}
    for provider, creds in TARGETS.items():
        resp = await async_client.post("/api/cloud-targets", json={
            "name": "f22 %s" % provider,
            "provider_type": provider,
            "credentials": creds,
            "upload_path": "/f22",
        })
        assert resp.status_code == 201, resp.text
        responses["create"].append(resp.text)
        target_id = resp.json()["id"]
        resp = await async_client.patch("/api/cloud-targets/%s" % target_id, json={
            "name": "f22 %s renamed" % provider,
            "credentials": creds,
        })
        assert resp.status_code == 200, resp.text
        responses["update"].append(resp.text)
    resp = await async_client.get("/api/cloud-targets")
    assert resp.status_code == 200
    responses["list"] = resp.text
    return responses


def _stored_ciphertexts(session) -> dict:
    rows = session.query(CloudStorageTarget).all()
    assert len(rows) == len(TARGETS)
    return {"ciphertext[%s]" % row.provider_type: row.credentials for row in rows}


class TestTheScannerCanFail:
    """The scanner every assertion rests on finds a planted value."""

    def test_finds_raw_and_json_escaped_values(self):
        assert _found("x " + S3_SECRET_ACCESS_KEY + " y", PLAINTEXT) == ["s3.secret_access_key"]
        escaped = json.dumps({"blob": GDRIVE_SERVICE_ACCOUNT_JSON})
        assert "gdrive.service_account_json" in _found(escaped, PLAINTEXT)
        assert _found(b"nothing here", PLAINTEXT) == []


class TestApiJournalAndLogs:
    """Sinks (c), (d) and (e) through the real router, crypto and journal."""

    async def test_stored_row_is_ciphertext(self, async_client, test_session, fernet_key):
        await _create_targets(async_client)
        stored = _stored_ciphertexts(test_session)
        assert _found("\n".join(stored.values()), PLAINTEXT) == []
        decrypted = [crypto.decrypt_credentials(c) for c in stored.values()]
        assert sorted(json.dumps(d, sort_keys=True) for d in decrypted) == sorted(
            json.dumps(c, sort_keys=True) for c in TARGETS.values()
        )

    async def test_api_responses_never_carry_plaintext(self, async_client, fernet_key):
        responses = await _create_targets(async_client)
        bodies = responses["create"] + responses["update"] + [responses["list"]]
        assert len(json.loads(responses["list"])) == len(TARGETS)
        leaked = {body[:60]: _found(body, PLAINTEXT) for body in bodies if _found(body, PLAINTEXT)}
        assert leaked == {}

    async def test_journal_rows_never_carry_plaintext_or_ciphertext(
        self, async_client, test_session, fernet_key,
    ):
        await _create_targets(async_client)
        stored = _stored_ciphertexts(test_session)
        resp = await async_client.delete(
            "/api/cloud-targets/%s" % test_session.query(CloudStorageTarget).first().id
        )
        assert resp.status_code == 200
        entries = test_session.query(JournalEntry).all()
        # Instrument check: the requests did journal (4 creates, 4 updates, 1 delete).
        assert len(entries) >= 2 * len(TARGETS) + 1
        dump = "\n".join(
            json.dumps({col.name: str(getattr(e, col.name)) for col in JournalEntry.__table__.columns})
            for e in entries
        )
        assert _found(dump, PLAINTEXT) == []
        assert _found(dump, stored) == []

    async def test_log_records_never_carry_plaintext(self, async_client, caplog, fernet_key):
        caplog.set_level(logging.DEBUG)
        await _create_targets(async_client)
        # Instrument check: the router's own lines were captured.
        assert "[CLOUD-TARGETS] Created cloud target" in caplog.text
        assert _found(caplog.text, PLAINTEXT) == []
        messages = "\n".join(r.getMessage() for r in caplog.records)
        assert _found(messages, PLAINTEXT) == []


class TestJournalMasksServiceAccountJson:
    """``service_account_json`` is a journal credential key, masked whole.

    No cloud-target journal row stores a snapshot today; this closes the gap
    the audit's journal mutant showed, where the blob (private key included)
    passed the journal's key masking under any parent but ``credentials``.
    """

    async def test_snapshot_value_is_neither_stored_nor_served(self, async_client, test_session):
        import journal

        dict_form = json.loads(GDRIVE_SERVICE_ACCOUNT_JSON)
        with patch("journal.get_session", return_value=test_session), \
             patch.object(test_session, "close"):
            entry = journal.log_entry(
                category="backup", action_type="update", entity_name="f22 gdrive",
                description="Updated cloud target 'f22 gdrive'",
                before_value={"service_account_json": GDRIVE_SERVICE_ACCOUNT_JSON},
                after_value={"config": {"serviceAccountJson": dict_form, "folder_id": "f22-folder"}},
            )
        assert entry is not None
        row = test_session.query(JournalEntry).one()
        stored = (row.before_value or "") + "\n" + (row.after_value or "")
        assert _found(stored, PLAINTEXT) == []
        assert json.loads(row.before_value) == {"service_account_json": "***REDACTED***"}
        assert json.loads(row.after_value) == {
            "config": {"serviceAccountJson": "***REDACTED***", "folder_id": "f22-folder"},
        }

        resp = await async_client.get("/api/journal")
        assert resp.status_code == 200, resp.text
        assert "f22 gdrive" in resp.text  # the row is in the response scanned
        assert _found(resp.text, PLAINTEXT) == []


class TestDebugBundle:
    """Sink (b): the real bundle builder over a database holding the targets,
    with the log lines the cloud-target requests emitted in its log section."""

    async def test_bundle_never_carries_plaintext_ciphertext_or_key(
        self, async_client, test_engine, test_session, caplog, fernet_key,
    ):
        from tests.routers.test_d0hoc_debug_bundle_credential_leak import (
            build_bundle,
            extract_members,
        )

        caplog.set_level(logging.DEBUG)
        await _create_targets(async_client)
        stored = _stored_ciphertexts(test_session)
        emitted = [r.getMessage() for r in caplog.records]
        assert any("[CLOUD-TARGETS]" in line for line in emitted)
        # Plant one line that DOES quote a secret, so the bundle's log section
        # is shown to carry what it is fed (the scan below is not vacuous).
        canary = "f22-bundle-log-canary-line"
        payload = await build_bundle(test_engine, extra_log_lines=[*emitted, canary])
        members = extract_members(payload)
        everything = b"\n".join(members.values())
        assert canary.encode() in everything
        assert _found(everything, PLAINTEXT) == []
        assert _found(everything, stored) == []
        assert _found(everything, {"export_key": fernet_key.read_text().strip()}) == []


# ---------------------------------------------------------------------------
# Sink (a): backup artifacts.
# ---------------------------------------------------------------------------


def _seed_config_dir(config_dir: Path) -> tuple[Path, dict]:
    """A CONFIG dir whose journal.db holds the four targets, encrypted with the
    current key, and whose root holds a ``.export_key`` file the way the live
    container's does. Returns the journal path and the stored ciphertexts."""
    journal = config_dir / "journal.db"
    engine = create_engine(
        "sqlite:///%s" % journal,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    database.Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        for provider, creds in TARGETS.items():
            session.add(CloudStorageTarget(
                name="f22 %s" % provider,
                provider_type=provider,
                credentials=crypto.encrypt_credentials(creds),
                upload_path="/f22",
            ))
        session.commit()
        stored = _stored_ciphertexts(session)
    finally:
        session.close()
        engine.dispose()
    conn = sqlite3.connect(str(journal))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    assert all(c.encode() in journal.read_bytes() for c in stored.values())
    (config_dir / "settings.json").write_text("{}")
    (config_dir / ".export_key").write_bytes(crypto.KEY_FILE.read_bytes())
    return journal, stored


def _mock_engine():
    eng = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = (0, 0, 0)
    eng.connect.return_value.__enter__ = MagicMock(return_value=conn)
    eng.connect.return_value.__exit__ = MagicMock(return_value=False)
    return eng


def _backup_patches(config_dir: Path, journal: Path):
    client = MagicMock()
    for name in ("get_m3u_accounts", "get_epg_sources", "get_channel_groups",
                 "get_channel_profiles", "get_stream_profiles"):
        setattr(client, name, AsyncMock(return_value=[]))
    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    settings = MagicMock()
    settings.model_dump.return_value = {"url": "http://dispatcharr:9191"}
    return (
        patch.object(backup_mod, "CONFIG_DIR", config_dir),
        patch.object(backup_mod, "CONFIG_FILE", config_dir / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=_mock_engine()),
        patch.object(backup_mod, "get_settings", return_value=settings),
        patch.object(backup_mod, "get_session", return_value=session),
        patch.object(backup_mod, "get_client", return_value=client),
    )


def _members(zip_path_or_bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(zip_path_or_bytes) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _tables(db_bytes: bytes, tmp_path: Path) -> set[str]:
    path = tmp_path / "member-journal.db"
    path.write_bytes(db_bytes)
    conn = sqlite3.connect(str(path))
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


class TestBackupArtifacts:

    def _assert_no_key_file(self, members: dict, key_bytes: bytes):
        assert not [n for n in members if n.endswith(".export_key")]
        assert key_bytes not in b"\n".join(members.values())

    def test_legacy_zip_drops_the_table(self, tmp_path, fernet_key):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        journal, stored = _seed_config_dir(config_dir)
        patches = _backup_patches(config_dir, journal)
        with patches[0], patches[1], patches[2], patches[3]:
            members = _members(backup_mod._create_backup_zip())
        self._assert_no_key_file(members, fernet_key.read_bytes().strip())
        everything = b"\n".join(members.values())
        assert "journal.db" in members
        assert "cloud_storage_targets" not in _tables(members["journal.db"], tmp_path)
        assert _found(everything, PLAINTEXT) == []
        assert _found(everything, stored) == []

    async def test_standard_dbas_artifact_drops_the_table(self, tmp_path, fernet_key):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        journal, stored = _seed_config_dir(config_dir)
        p = _backup_patches(config_dir, journal)
        with p[0], p[1], p[2], p[3], p[4], p[5], p[6]:
            art = await backup_mod.build_backup_artifact(dest_dir=config_dir)
        members = _members(art.zip_path)
        self._assert_no_key_file(members, fernet_key.read_bytes().strip())
        everything = b"\n".join(members.values())
        assert "journal.db" in members
        assert "cloud_storage_targets" not in _tables(members["journal.db"], tmp_path)
        assert _found(everything, PLAINTEXT) == []
        assert _found(everything, stored) == []

    async def test_credential_carrying_artifact_holds_ciphertext_without_its_key(
        self, tmp_path, fernet_key,
    ):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        journal, stored = _seed_config_dir(config_dir)
        p = _backup_patches(config_dir, journal)
        with p[0], p[1], p[2], p[3], p[4], p[5], p[6]:
            art = await backup_mod.build_backup_artifact(
                dest_dir=config_dir,
                passphrase=PASSPHRASE,
                include_credentials=True,
                acknowledge_unrecoverable=True,
            )
        decrypted = tmp_path / "plain.zip"
        artifact_crypto.decrypt_file(art.zip_path, PASSPHRASE, decrypted)
        members = _members(decrypted)
        # The key that would turn the ciphertext back into plaintext never travels.
        self._assert_no_key_file(members, fernet_key.read_bytes().strip())
        everything = b"\n".join(members.values())
        assert "cloud_storage_targets" in _tables(members["journal.db"], tmp_path)
        # Ciphertext travels (ADR-012 D3); plaintext does not.
        assert sorted(_found(everything, stored)) == sorted(stored)
        assert _found(everything, PLAINTEXT) == []
