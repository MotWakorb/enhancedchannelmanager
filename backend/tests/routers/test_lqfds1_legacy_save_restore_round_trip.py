"""bead enhancedchannelmanager-lqfds.1 — a same-build legacy full backup must restore.

THE DEFECT
----------

POST /api/backup/save writes the legacy full ZIP (settings.json, journal.db,
ecm_backup.json). Its journal.db is the STANDARD-ARTIFACT copy: the allowlist
scrub (bead …-gi4zn) DROPS every table that is not configuration, including
``journal_entries``, and keeps ``alembic_version`` at head. Restoring that ZIP
on the same build answered HTTP 500: ``init_db()`` re-ran every migration from
0001 and failed inside 0002 with ``CircularDependencyError``; the rollback put
the prior database back.

Every test in the restore suites patched ``init_db`` out, so none of them ever
ran the migration bootstrap against a scrubbed journal.db. These tests do: the
producer, the endpoint and ``init_db`` are all real, against a throwaway
CONFIG_DIR. Only the Dispatcharr client reset is stubbed (no network).
"""
from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import text

import database
from routers import backup as backup_mod


def _head_revision() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(database.ALEMBIC_INI_PATH))
    return ScriptDirectory.from_config(cfg).get_current_head()


@pytest.fixture
def real_journal(tmp_path, monkeypatch):
    """Point both the database module and the backup router at a tmp CONFIG_DIR
    and build a real head-revision journal.db there with the production init_db.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    journal = config_dir / "journal.db"
    settings_file = config_dir / "settings.json"
    settings_file.write_text(json.dumps({"url": "http://dispatcharr.invalid:9191"}))

    monkeypatch.setattr(database, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(database, "JOURNAL_DB_FILE", journal)
    monkeypatch.setattr(backup_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(backup_mod, "CONFIG_FILE", settings_file)
    monkeypatch.setattr(backup_mod, "JOURNAL_DB_FILE", journal)
    monkeypatch.setattr(backup_mod, "BACKUPS_DIR", config_dir / "backups")
    # Restored by monkeypatch on teardown whatever init_db does to them.
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)

    database.init_db()
    with database.get_engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO journal_entries (timestamp, category, action_type, "
                "entity_name, description, user_initiated) VALUES "
                "(CURRENT_TIMESTAMP, 'channel', 'create', 'Round Trip One', "
                "'seeded before the save', 1)"
            )
        )
    try:
        yield journal
    finally:
        database.close_db()


def _tables(db_file: Path) -> set[str]:
    conn = sqlite3.connect(str(db_file))
    try:
        return {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def _schema_objects(db_file: Path) -> set[tuple[str, str]]:
    """Every table, index, view and trigger, by type and name."""
    conn = sqlite3.connect(str(db_file))
    try:
        return {
            (kind, name)
            for kind, name in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _alembic_version(db_file: Path) -> str:
    conn = sqlite3.connect(str(db_file))
    try:
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    finally:
        conn.close()


def test_scrubbed_standard_journal_boots_without_replaying_migrations(real_journal):
    """The scrubbed copy the producer ships must pass ``init_db`` as-is.

    Root-cause pin at the database layer: the scrub drops ``journal_entries``
    (correctly: audit history is not configuration) while ``alembic_version``
    stays at head. The bootstrap self-heal canary looked for
    ``idx_journal_batch_id`` on ``journal_entries``, read the ABSENT table as
    "stamped at head but schema at baseline", reset the version to 0001 and
    replayed every migration over a head-shaped schema.
    """
    # The producer itself: WAL checkpoint, then the allowlist scrub.
    with zipfile.ZipFile(backup_mod._create_backup_zip()) as zf:
        archived = zf.read("journal.db")
    scrubbed = real_journal.with_name("archived-journal.db")
    scrubbed.write_bytes(archived)
    assert "journal_entries" not in _tables(scrubbed), (
        "precondition: the standard-artifact scrub drops journal_entries"
    )
    assert _alembic_version(scrubbed) == _head_revision()

    database.close_db()
    for suffix in ("", "-wal", "-shm"):
        Path(str(real_journal) + suffix).unlink(missing_ok=True)
    scrubbed.replace(real_journal)

    database.init_db()

    assert _alembic_version(real_journal) == _head_revision()
    # create_all put the dropped table back with its model-declared index.
    conn = sqlite3.connect(str(real_journal))
    try:
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(journal_entries)")}
    finally:
        conn.close()
    assert "idx_journal_batch_id" in indexes


@pytest.mark.asyncio
async def test_same_build_save_then_restore_round_trip(real_journal, async_client):
    """POST /api/backup/save, then POST /api/backup/restore of that file: 200."""
    schema_before = _schema_objects(real_journal)
    with patch.object(backup_mod, "reset_client"):
        saved = await async_client.post("/api/backup/save")
        assert saved.status_code == 200, saved.text
        artifact = backup_mod.BACKUPS_DIR / saved.json()["filename"]

        with zipfile.ZipFile(artifact) as zf:
            members = set(zf.namelist())
        assert {"settings.json", "journal.db", "ecm_backup.json"} <= members
        assert "manifest.json" not in members, "precondition: a LEGACY full ZIP"

        restored = await async_client.post(
            "/api/backup/restore",
            files={
                "file": (artifact.name, io.BytesIO(artifact.read_bytes()), "application/zip")
            },
        )

    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["status"] == "ok"
    assert "journal.db" in body["restored_files"]
    # The restored database is the archived one, at head, and fully usable.
    assert _alembic_version(real_journal) == _head_revision()
    # Every table the scrub dropped is back, with every index, view and trigger
    # the live schema had: nothing a migration created is lost on the way.
    assert _schema_objects(real_journal) == schema_before
    with database.get_engine().connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM journal_entries")).scalar() == 0


# ---------------------------------------------------------------------------
# A failed legacy restore must reach the operator as a readable error.
#
# Before this bead an exception escaping ``_restore_from_zip`` became Starlette's
# plain-text "Internal Server Error". The UI could not parse a reason out of it
# and fell back to a bare "Restore failed" toast that vanished after a few
# seconds. The endpoints now answer 500 with a JSON ``detail`` that says what
# state the instance was left in, and never echo the exception text.
# ---------------------------------------------------------------------------

_SECRET_LOOKING_TEXT = "sqlite:////config/journal.db?token=do-not-echo"


async def _post_legacy_restore(async_client, endpoint: str, tmp_path: Path):
    from tests.routers.test_0hjrk_backup_save_restore import _make_backup_zip

    archive = _make_backup_zip()
    if endpoint == "/api/backup/restore-saved":
        backups = tmp_path / "backups"
        backups.mkdir()
        name = "ecm-backup-2026-01-01_000000.zip"
        (backups / name).write_bytes(archive)
        with patch.object(backup_mod, "BACKUPS_DIR", backups):
            return await async_client.post(endpoint, json={"filename": name})
    if endpoint == "/api/backup/restore-initial":
        unconfigured = type("S", (), {"is_configured": lambda self: False})()
        with patch.object(backup_mod, "get_settings", return_value=unconfigured):
            return await async_client.post(
                endpoint, files={"file": ("backup.zip", archive, "application/zip")}
            )
    return await async_client.post(
        endpoint, files={"file": ("backup.zip", archive, "application/zip")}
    )


_LEGACY_RESTORE_ENDPOINTS = [
    "/api/backup/restore",
    "/api/backup/restore-saved",
    "/api/backup/restore-initial",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", _LEGACY_RESTORE_ENDPOINTS)
async def test_rolled_back_restore_answers_json_detail(async_client, tmp_path, endpoint):
    with patch.object(
        backup_mod, "_restore_from_zip", side_effect=RuntimeError(_SECRET_LOOKING_TEXT)
    ):
        response = await _post_legacy_restore(async_client, endpoint, tmp_path)

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"] == backup_mod.LEGACY_RESTORE_FAILED_DETAIL
    assert "do-not-echo" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", _LEGACY_RESTORE_ENDPOINTS)
async def test_unrecovered_restore_says_the_prior_state_is_not_guaranteed(
    async_client, tmp_path, endpoint
):
    with patch.object(
        backup_mod,
        "_restore_from_zip",
        side_effect=backup_mod.LegacyRestoreRecoveryError(_SECRET_LOOKING_TEXT),
    ):
        response = await _post_legacy_restore(async_client, endpoint, tmp_path)

    assert response.status_code == 500
    assert response.json()["detail"] == backup_mod.LEGACY_RESTORE_RECOVERY_FAILED_DETAIL
    assert "do-not-echo" not in response.text


def test_legacy_restore_failure_refuses_free_text_detail():
    """The 500 bypasses the app-wide detail scrub, so it must take fixed text only."""
    with pytest.raises(ValueError):
        backup_mod.LegacyRestoreFailed(_SECRET_LOOKING_TEXT)


# ---------------------------------------------------------------------------
# Errors that already have their own response keep it (security review, LOW).
#
# ``save_settings`` runs inside the restore after the journal swap. Two of its
# errors have app-wide handlers that answer 503 with a specific payload: a
# contended settings lock (retry shortly) and untrusted MCP credential storage
# (repair MCP_SECRETS_DIR). The restore must roll back and then let them reach
# those handlers, not fold them into the generic restore-failed 500.
# ---------------------------------------------------------------------------


def _settings_write_timeout():
    from config import SettingsWriteTimeout

    return SettingsWriteTimeout("injected settings lock timeout")


def _mcp_key_storage_error():
    from config import MCPApiKeyStorageError

    return MCPApiKeyStorageError("injected storage failure")


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", _LEGACY_RESTORE_ENDPOINTS)
@pytest.mark.parametrize(
    "make_error, expected_detail, retry_after",
    [
        (
            _settings_write_timeout,
            "Settings are being saved by another writer. Please retry.",
            "5",
        ),
        (_mcp_key_storage_error, "mcp_api_key_storage_unavailable", None),
    ],
    ids=["settings-write-timeout", "mcp-key-storage"],
)
async def test_settings_save_errors_keep_their_own_503_after_rollback(
    async_client, tmp_path, endpoint, make_error, expected_detail, retry_after
):
    from config import mcp_api_key_storage_error_detail

    live = tmp_path / "live"
    live.mkdir()
    journal = live / "journal.db"
    prior_journal = b"SQLite format 3\x00 prior bytes, not the archived ones"
    journal.write_bytes(prior_journal)

    with (
        patch.object(backup_mod, "CONFIG_DIR", live),
        patch.object(backup_mod, "CONFIG_FILE", live / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "close_db"),
        patch.object(backup_mod, "init_db") as init_db,
        patch.object(backup_mod, "clear_settings_cache"),
        patch.object(backup_mod, "reset_client"),
        patch.object(backup_mod, "save_settings", side_effect=make_error()),
    ):
        response = await _post_legacy_restore(async_client, endpoint, tmp_path)

    assert response.status_code == 503, response.text
    if retry_after is not None:
        assert response.headers.get("retry-after") == retry_after
        assert response.json()["detail"] == expected_detail
    else:
        assert response.json()["detail"] == mcp_api_key_storage_error_detail(
            "settings save"
        )
    # Rolled back first: the prior journal inode is back and was reinitialized.
    assert journal.read_bytes() == prior_journal
    assert init_db.call_count == 2


# ---------------------------------------------------------------------------
# The handler, not only the constructor, enforces the fixed detail (INFO).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handler_refuses_a_detail_reassigned_after_construction():
    from main import legacy_restore_failed_handler

    exc = backup_mod.LegacyRestoreFailed(backup_mod.LEGACY_RESTORE_FAILED_DETAIL)
    exc.detail = _SECRET_LOOKING_TEXT
    response = await legacy_restore_failed_handler(None, exc)

    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": "Internal server error"}


@pytest.mark.asyncio
async def test_handler_refuses_a_subclass_that_skips_the_constructor_check():
    from main import legacy_restore_failed_handler

    class Bypass(backup_mod.LegacyRestoreFailed):
        def __init__(self, detail):  # noqa: D401 — deliberately skips the check
            Exception.__init__(self, detail)
            self.detail = detail

    response = await legacy_restore_failed_handler(None, Bypass(_SECRET_LOOKING_TEXT))

    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": "Internal server error"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    ["LEGACY_RESTORE_FAILED_DETAIL", "LEGACY_RESTORE_RECOVERY_FAILED_DETAIL"],
)
async def test_handler_sends_each_fixed_detail(detail):
    from main import legacy_restore_failed_handler

    text_ = getattr(backup_mod, detail)
    response = await legacy_restore_failed_handler(
        None, backup_mod.LegacyRestoreFailed(text_)
    )

    assert json.loads(response.body) == {"detail": text_}


# Bead 1pqgo: a restore looks up an archived outbound host; never on the network.
pytestmark = pytest.mark.usefixtures("no_real_dns")
