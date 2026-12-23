"""
Unit tests for backup endpoints.

Tests: GET /api/backup/create, POST /api/backup/restore, POST /api/backup/restore-initial,
       GET /api/backup/export, POST /api/backup/validate, POST /api/backup/restore-yaml
Mocks: get_settings(), get_engine(), close_db(), init_db(), clear_settings_cache(), reset_client()
"""
import io
import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path

import pytest
import yaml
from unittest.mock import AsyncMock, MagicMock, patch

import config as config_mod
from models import (
    ChannelPipelineRule,
    DummyEPGProfile,
    DummyEPGChannelAssignment,
    FFmpegProfile,
    NormalizationRuleGroup,
    NormalizationRule,
    ScheduledTask,
    TaskSchedule,
    TagGroup,
    Tag,
)


@pytest.fixture(autouse=True)
def _drop_restored_settings_from_cache():
    """Clear the process settings cache after each test.

    A restore test points ``CONFIG_FILE`` at ``tmp_path`` and patches the
    router's ``clear_settings_cache``, but ``save_settings`` still caches what
    it wrote. Without this, the restored ``admin``/``pass`` stays in
    ``config._cached_settings`` for every later test on the worker, and the
    credential scrubbers sweep it from unrelated text
    (bead enhancedchannelmanager-x7z20).
    """
    yield
    config_mod.clear_settings_cache()


def _write_empty_journal_db(path):
    """A REAL, empty SQLite database at ``path``.

    The magic-byte stub these tests used to write is not a database — sqlite3
    opens it and then fails on the first query. That was invisible while the
    journal.db scrub failed OPEN and shipped the raw copy; it fails the backup
    now (bead …-gi4zn, finding A-3), and a live instance always has a real
    database here, so the faithful fixture is the one that matches production.

    ZIP restore fixtures use the minimal historical schema because admission
    now verifies SQLite structure rather than trusting magic bytes.
    """
    sqlite3.connect(str(path)).close()


def _add_legacy_baseline_tables(path):
    """Add the tables present throughout the legacy ZIP backup era."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS journal_entries "
            "(id INTEGER PRIMARY KEY, timestamp TEXT, category TEXT, action_type TEXT, "
            "entity_name TEXT, description TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_tasks "
            "(id INTEGER PRIMARY KEY, task_id TEXT, task_name TEXT, enabled INTEGER, schedule_type TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS auto_creation_rules "
            "(id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER, priority INTEGER, "
            "conditions TEXT, actions TEXT)"
        )
        connection.commit()
    finally:
        connection.close()


def _minimal_journal_db_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "journal.db"
        _add_legacy_baseline_tables(path)
        return path.read_bytes()


def _make_backup_zip(
    include_settings=True,
    include_db=True,
    include_manifest=True,
    manifest_override=None,
    settings_content=None,
    db_content=None,
    extra_files=None,
):
    """Create a backup zip in memory for testing."""
    buf = io.BytesIO()
    files = []
    with zipfile.ZipFile(buf, "w") as zf:
        if include_settings:
            content = settings_content or json.dumps({"url": "http://test:9191", "username": "admin", "password": "pass"})
            zf.writestr("settings.json", content)
            files.append("settings.json")

        if include_db:
            content = db_content if db_content is not None else _minimal_journal_db_bytes()
            zf.writestr("journal.db", content)
            files.append("journal.db")

        if extra_files:
            for name, content in extra_files.items():
                zf.writestr(name, content)
                files.append(name)

        if include_manifest:
            manifest = manifest_override or {
                "version": "0.15.0",
                "created_at": "2026-01-01T00:00:00+00:00",
                "files": files,
            }
            zf.writestr("ecm_backup.json", json.dumps(manifest))

    buf.seek(0)
    return buf


class TestCreateBackup:
    """Tests for GET /api/backup/create."""

    @pytest.mark.asyncio
    async def test_creates_backup_zip(self, async_client, tmp_path):
        """Returns a valid zip file with settings, db, and manifest."""
        # Create test files in tmp config dir
        settings_file = tmp_path / "settings.json"
        settings_file.write_text('{"url": "http://test:9191"}')
        db_file = tmp_path / "journal.db"
        _write_empty_journal_db(db_file)

        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        assert "ecm-backup-" in response.headers["content-disposition"]

        # Validate zip contents
        buf = io.BytesIO(response.content)
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
            assert "ecm_backup.json" in names
            assert "settings.json" in names
            assert "journal.db" in names

            # Validate manifest
            manifest = json.loads(zf.read("ecm_backup.json"))
            assert "version" in manifest
            assert "created_at" in manifest
            assert "files" in manifest

    @pytest.mark.asyncio
    async def test_creates_backup_with_logo_dir(self, async_client, tmp_path):
        """Includes logo files in backup when they exist."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text('{"url": "test"}')
        db_file = tmp_path / "journal.db"
        _write_empty_journal_db(db_file)

        # Create logo directory with a file
        logos_dir = tmp_path / "uploads" / "logos"
        logos_dir.mkdir(parents=True)
        (logos_dir / "test.png").write_bytes(b"PNG_DATA")

        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200
        buf = io.BytesIO(response.content)
        with zipfile.ZipFile(buf) as zf:
            assert "uploads/logos/test.png" in zf.namelist()

    @pytest.mark.asyncio
    async def test_creates_backup_without_optional_dirs(self, async_client, tmp_path):
        """Creates backup successfully when optional dirs don't exist."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text('{}')
        db_file = tmp_path / "journal.db"
        _write_empty_journal_db(db_file)

        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_wal_checkpoint_failure_non_fatal(self, async_client, tmp_path):
        """WAL checkpoint failure does not prevent backup creation."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text('{}')
        db_file = tmp_path / "journal.db"
        _write_empty_journal_db(db_file)

        mock_engine = MagicMock()
        mock_engine.connect.side_effect = Exception("WAL error")

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_wal_checkpoint_busy_logs_warning(self, async_client, tmp_path, caplog):
        """When the WAL checkpoint returns busy=1, log WARN — not INFO.

        ``PRAGMA wal_checkpoint(TRUNCATE)`` returns ``(busy, log,
        checkpointed)``. ``busy=1`` means SQLite could not acquire the
        exclusive WAL lock and the WAL was NOT fully truncated, so the
        zipped journal.db may not contain the most recent writes (they
        still live in the un-truncated WAL on disk and are not part of
        the backup). Surface that as WARN — matching the database.py
        startup checkpoint pattern (bd-ej995 polish). An INFO "WAL
        checkpoint completed" would mislead operators into trusting an
        incomplete backup.
        """
        import logging

        settings_file = tmp_path / "settings.json"
        settings_file.write_text('{}')
        db_file = tmp_path / "journal.db"
        _write_empty_journal_db(db_file)

        # Mock the engine.connect() chain so the PRAGMA returns (1, 0, 0).
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchone.return_value = (1, 0, 0)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine), \
             caplog.at_level(logging.INFO, logger="routers.backup"):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200
        # The "incomplete" signal must surface at WARNING level.
        warn_records = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "incomplete" in r.message
        ]
        assert warn_records, (
            "expected a WARN log naming the incomplete WAL checkpoint; "
            f"got records: {[(r.levelname, r.message) for r in caplog.records]}"
        )
        # And explicitly: the bare INFO "WAL checkpoint completed" with
        # no qualifier must NOT have been logged for the busy case.
        misleading_info = [
            r for r in caplog.records
            if r.levelno == logging.INFO
            and "WAL checkpoint completed" in r.message
            and "incomplete" not in r.message
        ]
        assert not misleading_info, (
            "busy checkpoint must NOT log a bare 'completed' INFO — that would mislead: "
            f"got {[r.message for r in misleading_info]}"
        )


class TestRestoreBackup:
    """Tests for POST /api/backup/restore."""

    @pytest.mark.asyncio
    async def test_restores_from_valid_backup(self, async_client, tmp_path):
        """Restores files from a valid backup zip."""
        backup = _make_backup_zip()

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert "settings.json" in data["restored_files"]
        assert "journal.db" in data["restored_files"]
        assert data["backup_version"] == "0.15.0"

        # Verify files were written
        assert (tmp_path / "settings.json").exists()
        assert (tmp_path / "journal.db").exists()

    @pytest.mark.asyncio
    async def test_restores_logo_files(self, async_client, tmp_path):
        """Restores logo directory files."""
        backup = _make_backup_zip(extra_files={
            "uploads/logos/logo1.png": b"PNG1",
            "uploads/logos/logo2.png": b"PNG2",
        })

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        assert (tmp_path / "uploads" / "logos" / "logo1.png").exists()
        assert (tmp_path / "uploads" / "logos" / "logo2.png").exists()

    @pytest.mark.asyncio
    async def test_calls_close_db_and_init_db(self, async_client, tmp_path):
        """Restore closes and reinitializes database."""
        backup = _make_backup_zip()

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db") as mock_close, \
             patch("routers.backup.init_db") as mock_init, \
             patch("routers.backup.clear_settings_cache") as mock_clear, \
             patch("routers.backup.reset_client") as mock_reset:
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        mock_close.assert_called_once()
        mock_init.assert_called_once()
        mock_clear.assert_called_once()
        mock_reset.assert_called_once()

    @pytest.mark.asyncio
    async def test_rejects_non_zip_file(self, async_client):
        """Returns 400 for non-zip upload."""
        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", b"not a zip", "application/zip")},
        )
        assert response.status_code == 400
        assert "not a valid zip" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_zip_without_manifest(self, async_client):
        """Returns 400 for zip missing ecm_backup.json."""
        backup = _make_backup_zip(include_manifest=False)
        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", backup, "application/zip")},
        )
        assert response.status_code == 400
        assert "missing ecm_backup.json" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_invalid_settings_json(self, async_client):
        """Returns 400 when settings.json is not valid JSON."""
        backup = _make_backup_zip(settings_content="not json {{{")
        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", backup, "application/zip")},
        )
        assert response.status_code == 400
        assert "invalid settings.json" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_invalid_database(self, async_client):
        """Returns 400 when journal.db is not a SQLite file."""
        backup = _make_backup_zip(db_content=b"NOT_SQLITE_DATA_HERE")
        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", backup, "application/zip")},
        )
        assert response.status_code == 400
        assert "not a SQLite database" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_path_traversal(self, async_client):
        """Returns 400 for zip with path traversal entries."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ecm_backup.json", json.dumps({"version": "1.0", "files": []}))
            zf.writestr("../../../etc/passwd", "evil")
        buf.seek(0)

        response = await async_client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", buf, "application/zip")},
        )
        assert response.status_code == 400
        assert "unsafe file paths" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_clears_existing_logo_dir_on_restore(self, async_client, tmp_path):
        """Existing logo directory is cleared before restoring."""
        # Create pre-existing logo
        logos_dir = tmp_path / "uploads" / "logos"
        logos_dir.mkdir(parents=True)
        (logos_dir / "old_logo.png").write_bytes(b"OLD")

        backup = _make_backup_zip(extra_files={
            "uploads/logos/new_logo.png": b"NEW",
        })

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        # Old logo should be gone, new logo should exist
        assert not (logos_dir / "old_logo.png").exists()
        assert (logos_dir / "new_logo.png").exists()


class TestRestoreInitial:
    """Tests for POST /api/backup/restore-initial."""

    @pytest.mark.asyncio
    async def test_restores_when_unconfigured(self, async_client, tmp_path):
        """Allows restore when app is not yet configured."""
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_rejects_when_configured(self, async_client):
        """Returns 403 when app is already configured."""
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = True

        with patch("routers.backup.get_settings", return_value=mock_settings):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403
        assert "already configured" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_validates_zip_same_as_restore(self, async_client):
        """Initial restore endpoint validates zip the same way."""
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", b"not a zip", "application/zip")},
            )

        assert response.status_code == 400
        assert "not a valid zip" in response.json()["detail"]


class TestRestoreInitialIdentityGate:
    """POST /api/backup/restore-initial must gate on AUTH state, not Dispatcharr config.

    Bead enhancedchannelmanager-lf29s. The endpoint sat in
    ``main.AUTH_EXEMPT_PATHS`` with no auth dependency at all; its only guard
    was ``settings.is_configured()``, which reports whether a Dispatcharr URL
    and credentials are present. That is a Dispatcharr-configuration check
    standing in for an authentication check, and the two conditions are
    unrelated: any instance whose Dispatcharr connection was not yet configured
    accepted an anonymous ZIP that overwrites ``journal.db`` (the ``users``
    table, admin password hashes included) and the ``tls`` directory.

    The gate deliberately does NOT key on ``auth_settings.setup_complete``
    alone. A user row is durable instance state and remains authoritative if
    configuration persistence is interrupted or damaged.
    """

    @staticmethod
    def _auth_settings(require_auth=True, setup_complete=False):
        stub = MagicMock()
        stub.require_auth = require_auth
        stub.setup_complete = setup_complete
        return stub

    @staticmethod
    def _admin_user(is_admin=True):
        from models import User

        return User(
            id=9001,
            username="operator",
            is_admin=is_admin,
            is_active=True,
            auth_provider="local",
        )

    @staticmethod
    def _seed_user(session, username="operator"):
        from models import User

        session.add(
            User(
                username=username,
                email="%s@example.com" % username,
                is_admin=True,
                is_active=True,
                auth_provider="local",
            )
        )
        session.commit()

    @pytest.mark.asyncio
    async def test_rejects_anonymous_when_a_user_row_exists(self, async_client, test_session):
        """The core regression: an instance with an admin refuses an anonymous restore.

        ``setup_complete`` is left False here on purpose — that is the qg14z
        state of every instance that ran the setup wizard, and the state in
        which the live reproduction achieved a full admin takeover.
        """
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403
        assert "admin" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_rejects_anonymous_when_setup_complete_without_user_rows(
        self, async_client, test_session
    ):
        """``setup_complete`` is honoured as a second, independent refusal signal."""
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch(
                 "auth.dependencies.get_auth_settings",
                 return_value=self._auth_settings(setup_complete=True),
             ):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_allows_genuine_first_run_with_auth_enabled(
        self, async_client, test_session, tmp_path
    ):
        """A genuinely empty instance still restores — that is the endpoint's purpose.

        No user rows, ``setup_complete`` False, ``require_auth`` True: the
        disaster-recovery rebuild sitting empty waiting for its restore.
        """
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_allows_authenticated_admin_when_a_user_row_exists(
        self, async_client, test_session, tmp_path
    ):
        """The legitimate first-run restore path: the operator has signed in.

        ``POST /api/auth/setup`` issues no session cookie, so this branch is
        reached only after the operator has been through the login page. What
        sends them there is ``ProtectedRoute.handleSetupComplete`` re-reading
        ``GET /api/auth/status`` when the setup wizard finishes: the status
        cached at mount still says ``setup_complete`` is False even though
        setup has just persisted the flag (bead enhancedchannelmanager-qg14z).

        That re-read is part of this bead's fix. Until it existed the frontend
        rendered the app on the stale status with no session, and the Settings
        modal's "restore from backup" button called this endpoint anonymously
        and took the 403 above. A page reload hid it, because the reload fetched
        fresh status. Both the failure and the fix were
        reproduced in a browser against a disposable instance with no reload
        between finishing setup and clicking restore.
        """
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.get_token_from_request", return_value="a-valid-token"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(return_value=self._admin_user()),
             ), \
             patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_rejects_authenticated_non_admin(self, async_client, test_session):
        """A signed-in ordinary user cannot rewrite the user table."""
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.get_token_from_request", return_value="a-valid-token"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(return_value=self._admin_user(is_admin=False)),
             ):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_rejects_mcp_service_principal(self, async_client, test_session):
        """Parity with POST /api/backup/restore, which uses RequireHumanAdminIfEnabled.

        The static MCP key carries ``is_admin=True`` but is an automation
        credential, not an operator identity (bead 6n76m). Restore rewrites the
        settings blob wholesale, so it must be driven by a human admin.
        """
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.get_token_from_request", return_value="the-mcp-key"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(return_value=self._admin_user()),
             ), \
             patch("routers.backup.is_mcp_service_principal", return_value=True):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_rejects_invalid_token_when_a_user_row_exists(
        self, async_client, test_session
    ):
        """A rejected token is an anonymous caller, not a bypass."""
        from auth.dependencies import AuthenticationError

        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.get_token_from_request", return_value="forged"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(side_effect=AuthenticationError("Invalid token")),
             ):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_refuses_anonymous_when_operator_disabled_auth(
        self, async_client, test_session
    ):
        """bead jy006, policy decision of 2026-08-13 — REVERSED from what shipped here.

        This test asserted 200 until bead jy006. The reasoning then was that
        ``RequireAdminIfEnabled`` already serves anonymous callers on an
        auth-disabled instance, so refusing only here would break the
        operator's own restore without closing anything.

        The PO decided that question the other way. ``require_auth: false``
        stays open for ordinary data and configuration routes, but this one is
        an IDENTITY PRIMITIVE: the ZIP replaces ``journal.db`` wholesale, the
        ``users`` table and every admin password hash with it, so an anonymous
        caller who lands one owns the instance afterwards — including after the
        operator turns authentication back on. That is categorically unlike
        POST /api/settings, which is merely open while the mode is on.

        The paired positive control is
        ``test_allows_admin_when_operator_disabled_auth``: the operator with a
        session still restores, so this is a refusal of anonymity, not of the
        mode.
        """
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch(
                 "auth.dependencies.get_auth_settings",
                 return_value=self._auth_settings(require_auth=False),
             ):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403
        assert "admin" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_allows_admin_when_operator_disabled_auth(
        self, async_client, test_session, tmp_path
    ):
        """The positive control for the refusal above (bead jy006).

        ``get_current_user`` has no ``require_auth`` short-circuit of any kind,
        so an operator holding a session cookie authenticates normally on an
        auth-disabled instance and reaches the handler. Without this case the
        refusal above could not be distinguished from a hard lockout.
        """
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch(
                 "auth.dependencies.get_auth_settings",
                 return_value=self._auth_settings(require_auth=False),
             ), \
             patch("routers.backup.get_token_from_request", return_value="a-valid-token"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(return_value=self._admin_user()),
             ), \
             patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_allows_anonymous_when_auth_disabled_and_no_identity(
        self, async_client, test_session, tmp_path
    ):
        """The carve-out that keeps bead jy006 from being a lockout.

        A headless auth-disabled deployment that never created a user has
        nothing for a caller to take over, and refusing here would leave it no
        in-band way to restore at all — the only route to an admin would be the
        setup wizard, which changes the very posture the operator chose.
        """
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = False

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch(
                 "auth.dependencies.get_auth_settings",
                 return_value=self._auth_settings(require_auth=False),
             ), \
             patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"), \
             patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_configured_instance_still_refuses_outright(
        self, async_client, test_session
    ):
        """``is_configured()`` stays an independent refusal, not a replaced one."""
        self._seed_user(test_session)
        backup = _make_backup_zip()
        mock_settings = MagicMock()
        mock_settings.is_configured.return_value = True

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("auth.dependencies.get_auth_settings", return_value=self._auth_settings()), \
             patch("routers.backup.get_token_from_request", return_value="a-valid-token"), \
             patch(
                 "routers.backup.get_current_user",
                 new=AsyncMock(return_value=self._admin_user()),
             ):
            response = await async_client.post(
                "/api/backup/restore-initial",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 403
        assert "already configured" in response.json()["detail"]

    def test_path_is_no_longer_globally_auth_exempt(self):
        """The middleware allowlist no longer carries a wholesale-DB-rewrite path.

        Removing it costs nothing: the middleware only enforces when
        ``require_auth and setup_complete`` are both true, and the handler gate
        already refuses an anonymous caller whenever ``setup_complete`` is true.
        What it buys is that the anonymous multipart upload is turned away
        before FastAPI spools an attacker-controlled ZIP to disk. First-run
        reachability is unaffected because a genuine first run has
        ``setup_complete`` False, so the middleware does not engage at all.
        """
        from main import AUTH_EXEMPT_PATHS

        assert "/api/backup/restore-initial" not in AUTH_EXEMPT_PATHS


class TestExportYaml:
    """Tests for GET /api/backup/export."""

    @pytest.mark.asyncio
    async def test_returns_yaml_with_all_sections(self, async_client, test_session):
        """Export returns YAML with settings, database, and dispatcharr sections."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191", "username": "admin", "password": "secret"}

        mock_client = AsyncMock()
        mock_client.get_channels.return_value = {"count": 1, "next": None, "results": [{"id": 1, "streams": []}]}
        mock_client.get_streams.return_value = {"count": 0, "next": None, "results": []}
        mock_client.get_users.return_value = [{"id": 1, "username": "admin"}]
        mock_client.get_channel_groups.return_value = [{"id": 1, "name": "News"}]
        mock_client.get_m3u_accounts.return_value = [{"id": 1, "name": "Provider", "url": "http://m3u"}]
        mock_client.get_epg_sources.return_value = [{"id": 1, "name": "EPG1", "url": "http://epg"}]
        mock_client.get_stream_profiles.return_value = [{"id": 1, "name": "Default"}]
        mock_client.get_channel_profiles.return_value = [{"id": 1, "name": "HD"}]

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=mock_client):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        assert response.headers["content-type"] == "text/yaml; charset=utf-8"
        assert "ecm-export-" in response.headers["content-disposition"]

        data = yaml.safe_load(response.text)
        assert "ecm_export" in data
        assert "settings" in data
        assert "database" in data
        assert "dispatcharr" in data

    @pytest.mark.asyncio
    async def test_redacts_passwords(self, async_client, test_session):
        """Export redacts sensitive fields from settings.

        ``username`` used to be asserted PRESENT here, which recorded the
        defect bead …-gi4zn fixes rather than a decision: it is the identity
        half of the Dispatcharr connection credential whose secret half two
        lines above is redacted, and the debug-bundle redactor
        (``routers/channel_pipeline.py``) had already been redacting it for the
        whole time this assertion said it should survive. The export is
        described to operators as redacted, so it carries neither half.
        """
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {
            "url": "http://test:9191",
            "password": "supersecret",
            "smtp_password": "smtpsecret",
            "username": "admin",
        }

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        assert data["settings"]["password"] == "***REDACTED***"
        assert data["settings"]["smtp_password"] == "***REDACTED***"
        assert data["settings"]["username"] == "***REDACTED***"
        # Not a credential, and the operator needs it to reconnect.
        assert data["settings"]["url"] == "http://test:9191"

    @pytest.mark.asyncio
    async def test_exports_db_tables(self, async_client, test_session):
        """Export includes DB records from key tables."""
        # Seed test data
        tg = TagGroup(name="Countries", description="Country tags", is_builtin=False)
        test_session.add(tg)
        test_session.flush()
        test_session.add(Tag(group_id=tg.id, value="US", case_sensitive=False, enabled=True, is_builtin=False))

        ng = NormalizationRuleGroup(name="TestGroup", description="Test", enabled=True, priority=1, is_builtin=False)
        test_session.add(ng)
        test_session.flush()
        test_session.add(NormalizationRule(
            group_id=ng.id, name="Rule1", enabled=True, priority=1,
            condition_type="contains", condition_value="HD",
            action_type="remove", action_value="HD",
            is_builtin=False,
        ))

        test_session.add(FFmpegProfile(name="TestProfile", config='{"test": true}'))
        test_session.commit()

        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191"}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        db = data["database"]

        assert len(db["tag_groups"]) >= 1
        assert db["tag_groups"][0]["name"] == "Countries"
        assert len(db["tag_groups"][0]["tags"]) == 1

        assert len(db["normalization_rule_groups"]) >= 1
        assert db["normalization_rule_groups"][0]["rules"][0]["name"] == "Rule1"

        assert len(db["ffmpeg_profiles"]) >= 1
        assert db["ffmpeg_profiles"][0]["name"] == "TestProfile"

    @pytest.mark.asyncio
    async def test_dispatcharr_not_connected(self, async_client, test_session):
        """Export handles Dispatcharr not connected gracefully."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": ""}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        dispatcharr = data.get("dispatcharr", {})
        assert "_warning" in dispatcharr
        assert "not connected" in dispatcharr["_warning"]

    @pytest.mark.asyncio
    async def test_dispatcharr_error_graceful(self, async_client, test_session):
        """Export handles Dispatcharr API errors gracefully."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191"}

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = Exception("Connection refused")
        # Siblings requested in the SAME export call must still fetch normally
        # (isolation contract, enhancedchannelmanager-zt3kf) — configure them
        # with real data so the test can prove m3u_accounts degrading does not
        # blast-radius the rest of the dispatcharr blob.
        mock_client.get_epg_sources.return_value = [{"id": 1, "name": "EPG1", "url": "http://epg"}]
        mock_client.get_channel_groups.return_value = [{"id": 1, "name": "News"}]
        mock_client.get_channel_profiles.return_value = [{"id": 1, "name": "HD"}]
        mock_client.get_stream_profiles.return_value = [{"id": 1, "name": "Default"}]

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=mock_client):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        dispatcharr = data.get("dispatcharr", {})
        # The failing category is stubbed UNDER ITS OWN KEY, not at the top of
        # the dispatcharr blob (zt3kf — explicit per-category isolation, not a
        # shared connectivity-style failure).
        assert "_warning" in dispatcharr["m3u_accounts"]
        # bead enhancedchannelmanager-f88y3.11 (security review): the stub no
        # longer carries the exception's own text, which can name a provider
        # URL with credentials; an error with no upstream status gets fixed text.
        assert dispatcharr["m3u_accounts"]["_warning"] == (
            "Failed to fetch m3u_accounts — check server logs for details"
        )
        # Sibling categories requested in the SAME call are unaffected.
        assert dispatcharr["epg_sources"] == [{"id": 1, "name": "EPG1", "url": "http://epg"}]
        assert dispatcharr["channel_groups"] == [{"id": 1, "name": "News"}]
        assert dispatcharr["channel_profiles"] == [{"id": 1, "name": "HD"}]
        assert dispatcharr["stream_profiles"] == [{"id": 1, "name": "Default"}]

    @pytest.mark.asyncio
    async def test_export_metadata(self, async_client, test_session):
        """Export includes version and timestamp in metadata."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        assert "version" in data["ecm_export"]
        assert "exported_at" in data["ecm_export"]


class TestExportSections:
    """Tests for GET /api/backup/export-sections."""

    @pytest.mark.asyncio
    async def test_returns_section_list(self, async_client):
        """Returns available section keys and labels."""
        response = await async_client.get("/api/backup/export-sections")
        assert response.status_code == 200
        sections = response.json()
        # artifact_only categories (channels / dispatcharr_users) are excluded
        # from the legacy export-sections list (7i8rf), so the count stays 13.
        assert len(sections) == 13
        keys = {s["key"] for s in sections}
        assert "settings" in keys
        assert "tag_groups" in keys
        assert "ffmpeg_profiles" in keys
        assert all("label" in s for s in sections)


class TestSelectiveExport:
    """Tests for selective GET /api/backup/export?sections=..."""

    @pytest.mark.asyncio
    async def test_export_specific_sections(self, async_client, test_session):
        """Export with sections param only includes requested sections."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191"}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export?sections=settings,tag_groups")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        assert "settings" in data
        assert "database" in data
        assert "tag_groups" in data["database"]
        # These should NOT be in the export
        assert "scheduled_tasks" not in data.get("database", {})
        assert "auto_creation_rules" not in data.get("database", {})
        # Metadata should list selected sections
        assert sorted(data["ecm_export"]["sections_included"]) == ["settings", "tag_groups"]

    @pytest.mark.asyncio
    async def test_export_no_sections_returns_all(self, async_client, test_session):
        """Export without sections param includes everything."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191"}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        assert "settings" in data
        assert "database" in data
        # The legacy /export default excludes artifact_only categories (channels /
        # dispatcharr_users — 7i8rf), so the section count stays 13.
        assert len(data["ecm_export"]["sections_included"]) == 13

    @pytest.mark.asyncio
    async def test_export_invalid_section_returns_400(self, async_client):
        """Export with unknown section key returns 400."""
        response = await async_client.get("/api/backup/export?sections=bogus")
        assert response.status_code == 400
        assert "Unknown sections" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_export_db_only_sections(self, async_client, test_session):
        """Export with only DB sections omits settings."""
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "http://test:9191"}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.get_client", return_value=None):
            response = await async_client.get("/api/backup/export?sections=ffmpeg_profiles")

        assert response.status_code == 200
        data = yaml.safe_load(response.text)
        assert "settings" not in data
        assert "ffmpeg_profiles" in data.get("database", {})


class TestSavedBackups:
    """Tests for saved backup endpoints (list/download/delete)."""

    @pytest.mark.asyncio
    async def test_list_empty(self, async_client, tmp_path):
        """Returns empty list when no backups directory."""
        with patch("routers.backup.BACKUPS_DIR", tmp_path / "nonexistent"):
            response = await async_client.get("/api/backup/saved")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_list_with_files(self, async_client, tmp_path):
        """Returns backup files sorted newest first."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "ecm-backup-2026-01-01_000000.yaml").write_text("yaml1")
        (backups_dir / "ecm-backup-2026-01-02_000000.yaml").write_text("yaml2longer")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get("/api/backup/saved")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2
        # Newest first
        assert data[0]["filename"] == "ecm-backup-2026-01-02_000000.yaml"
        assert data[0]["size_bytes"] == 11
        assert "created_at" in data[0]

    @pytest.mark.asyncio
    async def test_download(self, async_client, tmp_path):
        """Downloads a saved backup file."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "ecm-backup-2026-01-01_000000.yaml").write_text("yaml_content")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get("/api/backup/saved/ecm-backup-2026-01-01_000000.yaml")

        assert response.status_code == 200
        assert response.text == "yaml_content"
        assert "text/yaml" in response.headers["content-type"]

    @pytest.mark.asyncio
    async def test_download_nonexistent_returns_404(self, async_client, tmp_path):
        """Returns 404 for missing backup file."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get("/api/backup/saved/ecm-backup-2026-01-01_000000.yaml")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_download_invalid_filename_returns_400(self, async_client):
        """Returns 400 for invalid filenames."""
        response = await async_client.get("/api/backup/saved/evil-file.txt")
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_delete(self, async_client, tmp_path):
        """Deletes a saved backup file."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        f = backups_dir / "ecm-backup-2026-01-01_000000.yaml"
        f.write_text("yaml_content")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.delete("/api/backup/saved/ecm-backup-2026-01-01_000000.yaml")

        assert response.status_code == 200
        assert not f.exists()

    @pytest.mark.asyncio
    async def test_delete_invalid_filename_returns_400(self, async_client):
        """Returns 400 for invalid filename on delete."""
        response = await async_client.delete("/api/backup/saved/evil-file.txt")
        assert response.status_code == 400


def test_symlink_supported_in_this_environment(tmp_path):
    """CI guard: assert that os.symlink works so symlink-escape security tests cannot silently skip.

    The symlink-escape security tests (test_download_rejects_symlink_escape,
    test_delete_rejects_symlink_escape) contain a ``try/except (OSError,
    NotImplementedError): pytest.skip(...)`` guard around os.symlink. On a CI
    runner that cannot create symlinks, those tests would silently vanish and
    the path-injection containment check would go untested.

    This meta-test catches that: if os.symlink fails here, *this* test fails
    loudly rather than letting the security tests silently skip. Fix: ensure
    the CI environment runs on a filesystem that supports symlinks (the standard
    Linux runners all do).
    """
    import os

    target = tmp_path / "target.txt"
    target.write_text("meta")
    link = tmp_path / "link.txt"
    os.symlink(target, link)  # raises OSError on symlink-less runners — intentional
    assert link.is_symlink()
    assert link.read_text() == "meta"


class TestSavedBackupsPathInjection:
    """Path-injection regression tests for download/delete saved backup endpoints.

    Remediates CodeQL HIGH alerts 1416-1419 (py/path-injection, CWE-22/23/36/73/99).
    Backstops the canonicalize-and-verify containment check in
    routers.backup.download_saved_backup / delete_saved_backup.
    """

    # Traversal payloads that must be rejected at the 400 boundary before any
    # filesystem call reaches Path.exists / Path.read_text / Path.unlink.
    # Each is URL-encoded where needed to survive the FastAPI path parameter.
    TRAVERSAL_PAYLOADS = [
        # URL-encoded '../' traversal
        "..%2Fecm-backup-2026-01-01_000000.yaml",
        "..%2F..%2Fetc%2Fpasswd",
        # URL-encoded absolute paths
        "%2Fetc%2Fpasswd",
        "%2Ftmp%2Fecm-backup-2026-01-01_000000.yaml",
        # Null-byte splice (URL-encoded) — legacy-Python filename smuggling
        "ecm-backup-2026-01-01_000000.yaml%00.evil",
        # Backslash (Windows-style traversal)
        "..%5Cecm-backup-2026-01-01_000000.yaml",
    ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", TRAVERSAL_PAYLOADS)
    async def test_download_rejects_traversal_payloads(self, async_client, tmp_path, payload):
        """download_saved_backup must reject traversal / absolute / null-byte payloads with 400."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get(f"/api/backup/saved/{payload}")
        # Any non-2xx rejection is acceptable; the critical guarantee is that
        # we never reach Path.read_text on an attacker-controlled path.
        assert response.status_code in (400, 404, 422), (
            f"payload {payload!r} was not rejected: status={response.status_code}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", TRAVERSAL_PAYLOADS)
    async def test_delete_rejects_traversal_payloads(self, async_client, tmp_path, payload):
        """delete_saved_backup must reject traversal / absolute / null-byte payloads with 400."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.delete(f"/api/backup/saved/{payload}")
        assert response.status_code in (400, 404, 422), (
            f"payload {payload!r} was not rejected: status={response.status_code}"
        )

    @pytest.mark.asyncio
    async def test_download_rejects_symlink_escape(self, async_client, tmp_path):
        """A symlink inside BACKUPS_DIR pointing outside must not leak contents.

        Creates a symlink whose *name* passes the regex but whose resolved
        target is outside BACKUPS_DIR. After canonicalization, .relative_to()
        must raise and produce a 400.
        """
        import os

        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.yaml"
        secret.write_text("top-secret-contents")

        # Symlink name satisfies _BACKUP_FILENAME_RE but points outside the dir.
        link_name = "ecm-backup-2099-12-31_235959.yaml"
        link_path = backups_dir / link_name
        try:
            os.symlink(secret, link_path)
        except (OSError, NotImplementedError):
            pytest.skip("Symlinks not supported in this environment")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get(f"/api/backup/saved/{link_name}")

        # The canonicalized path resolves outside BACKUPS_DIR, so the
        # containment check must reject with 400. If the check regressed, the
        # response body would contain "top-secret-contents".
        assert response.status_code == 400
        assert "top-secret-contents" not in response.text

    @pytest.mark.asyncio
    async def test_delete_rejects_symlink_escape(self, async_client, tmp_path):
        """A symlink inside BACKUPS_DIR pointing outside must not be deleted via resolve()."""
        import os

        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.yaml"
        secret.write_text("do-not-delete-me")

        link_name = "ecm-backup-2099-12-31_235959.yaml"
        link_path = backups_dir / link_name
        try:
            os.symlink(secret, link_path)
        except (OSError, NotImplementedError):
            pytest.skip("Symlinks not supported in this environment")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.delete(f"/api/backup/saved/{link_name}")

        assert response.status_code == 400
        # The real file outside BACKUPS_DIR must still exist — the symlink
        # resolution must not have caused us to unlink the target.
        assert secret.exists()
        assert secret.read_text() == "do-not-delete-me"

    @pytest.mark.asyncio
    async def test_download_valid_filename_still_works(self, async_client, tmp_path):
        """Regression: the containment check must not break legitimate downloads."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "ecm-backup-2026-01-15_123456.yaml").write_text("legitimate")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.get(
                "/api/backup/saved/ecm-backup-2026-01-15_123456.yaml"
            )

        assert response.status_code == 200
        assert response.text == "legitimate"

    @pytest.mark.asyncio
    async def test_delete_valid_filename_still_works(self, async_client, tmp_path):
        """Regression: the containment check must not break legitimate deletes."""
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        target = backups_dir / "ecm-backup-2026-01-15_123456.yaml"
        target.write_text("legitimate")

        with patch("routers.backup.BACKUPS_DIR", backups_dir):
            response = await async_client.delete(
                "/api/backup/saved/ecm-backup-2026-01-15_123456.yaml"
            )

        assert response.status_code == 200
        assert not target.exists()


def _make_yaml_export(**overrides):
    """Create a YAML export string for testing.

    Returns bytes suitable for upload via async_client.
    """
    data = {
        "ecm_export": {"version": "0.16.0", "exported_at": "2026-01-01T00:00:00+00:00"},
        "settings": {"url": "http://test:9191", "username": "admin", "password": "***REDACTED***"},
        "database": {
            "scheduled_tasks": [
                {
                    "task_id": "stream_probe",
                    "task_name": "Stream Prober",
                    "description": "Probes streams",
                    "enabled": True,
                    "schedule_type": "manual",
                    "config": {"timeout": 30},
                },
            ],
            "task_schedules": [
                {
                    "task_id": "stream_probe",
                    "name": "Daily probe",
                    "enabled": True,
                    "schedule_type": "daily",
                    "schedule_time": "03:00",
                    "timezone": "US/Eastern",
                    "parameters": {"max_concurrent": 8},
                },
            ],
            "normalization_rule_groups": [
                {
                    "name": "Quality Tags",
                    "description": "Remove quality tags",
                    "enabled": True,
                    "priority": 1,
                    "is_builtin": False,
                    "rules": [
                        {
                            "name": "Strip HD",
                            "enabled": True,
                            "priority": 1,
                            "condition_type": "ends_with",
                            "condition_value": "HD",
                            "action_type": "remove",
                            "is_builtin": False,
                        },
                    ],
                },
            ],
            "tag_groups": [
                {
                    "name": "Countries",
                    "description": "Country tags",
                    "is_builtin": False,
                    "tags": [
                        {"value": "US", "case_sensitive": False, "enabled": True, "is_builtin": False},
                        {"value": "UK", "case_sensitive": False, "enabled": True, "is_builtin": False},
                    ],
                },
            ],
            "auto_creation_rules": [
                {
                    "name": "Sports Rule",
                    "enabled": True,
                    "priority": 1,
                    "conditions": [{"type": "group_name", "operator": "contains", "value": "Sports"}],
                    "actions": [{"type": "create_channel"}],
                    "run_on_refresh": False,
                    "stop_on_first_match": True,
                },
            ],
            "ffmpeg_profiles": [
                {"name": "Test Profile", "config": {"codec": "libx264", "bitrate": "5000k"}},
            ],
            "dummy_epg_profiles": [
                {
                    "name": "Sports EPG",
                    "enabled": True,
                    "name_source": "channel",
                    "stream_index": 1,
                    "title_pattern": "(?P<title>.+)",
                    "event_timezone": "US/Eastern",
                    "program_duration": 180,
                    "tvg_id_template": "ecm-{channel_number}",
                    "channel_assignments": [
                        {"channel_id": 1, "channel_name": "ESPN", "tvg_id_override": None},
                    ],
                },
            ],
        },
        "dispatcharr": {"_warning": "Dispatcharr not connected — section empty"},
    }
    data.update(overrides)
    return yaml.dump(data, default_flow_style=False).encode()


class TestValidateYaml:
    """Tests for POST /api/backup/validate."""

    @pytest.mark.asyncio
    async def test_validates_valid_yaml(self, async_client):
        """Returns section metadata with item counts for valid export."""
        content = _make_yaml_export()
        response = await async_client.post(
            "/api/backup/validate",
            files={"file": ("export.yaml", content, "text/yaml")},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["valid"] is True
        assert data["version"] == "0.16.0"
        # artifact_only categories (channels / dispatcharr_users) are hidden from
        # the legacy validate list (7i8rf), so the count stays 13.
        assert len(data["sections"]) == 13

        # Check a few sections
        by_key = {s["key"]: s for s in data["sections"]}
        assert by_key["settings"]["item_count"] == 3
        assert by_key["settings"]["available"] is True
        assert by_key["tag_groups"]["item_count"] == 1
        assert by_key["ffmpeg_profiles"]["item_count"] == 1
        assert by_key["scheduled_tasks"]["item_count"] == 1

    @pytest.mark.asyncio
    async def test_rejects_invalid_yaml(self, async_client):
        """Returns 400 for invalid YAML content."""
        response = await async_client.post(
            "/api/backup/validate",
            files={"file": ("bad.yaml", b": : : {{{invalid", "text/yaml")},
        )
        assert response.status_code == 400
        assert "Invalid YAML" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_non_ecm_yaml(self, async_client):
        """Returns 400 for YAML without ecm_export header."""
        content = yaml.dump({"some_other": "data"}).encode()
        response = await async_client.post(
            "/api/backup/validate",
            files={"file": ("other.yaml", content, "text/yaml")},
        )
        assert response.status_code == 400
        assert "missing ecm_export" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_empty_sections_marked_unavailable(self, async_client):
        """Sections with no items are marked as unavailable."""
        content = _make_yaml_export(database={
            "scheduled_tasks": [],
            "task_schedules": [],
            "normalization_rule_groups": [],
            "tag_groups": [],
            "auto_creation_rules": [],
            "ffmpeg_profiles": [],
            "dummy_epg_profiles": [],
        })
        response = await async_client.post(
            "/api/backup/validate",
            files={"file": ("export.yaml", content, "text/yaml")},
        )
        assert response.status_code == 200
        data = response.json()
        by_key = {s["key"]: s for s in data["sections"]}
        for key in ("scheduled_tasks", "tag_groups", "ffmpeg_profiles"):
            assert by_key[key]["item_count"] == 0
            assert by_key[key]["available"] is False


class TestRestoreYaml:
    """Tests for POST /api/backup/restore-yaml."""

    @pytest.mark.asyncio
    async def test_restores_all_sections(self, async_client, test_session):
        """Restores all sections from a valid YAML export."""
        content = _make_yaml_export()
        all_sections = json.dumps([
            "settings", "scheduled_tasks", "task_schedules",
            "normalization_rule_groups", "tag_groups",
            "auto_creation_rules", "ffmpeg_profiles", "dummy_epg_profiles",
        ])

        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {"url": "", "username": "", "password": "existing_pass", "smtp_password": "existing_smtp"}

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.save_settings") as mock_save, \
             patch("routers.backup.clear_settings_cache"):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={"sections": all_sections},
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert len(data["sections_restored"]) == 8
        assert data["sections_failed"] == []

        # Verify DB records were created
        assert test_session.query(ScheduledTask).count() == 1
        assert test_session.query(TaskSchedule).count() == 1
        assert test_session.query(TagGroup).count() == 1
        assert test_session.query(Tag).count() == 2
        assert test_session.query(NormalizationRuleGroup).count() == 1
        assert test_session.query(NormalizationRule).count() == 1
        assert test_session.query(ChannelPipelineRule).count() == 1
        assert test_session.query(FFmpegProfile).count() == 1
        assert test_session.query(DummyEPGProfile).count() == 1
        assert test_session.query(DummyEPGChannelAssignment).count() == 1

    @pytest.mark.asyncio
    async def test_selective_restore(self, async_client, test_session):
        """Only restores selected sections."""
        content = _make_yaml_export()
        sections = json.dumps(["tag_groups", "ffmpeg_profiles"])

        response = await async_client.post(
            "/api/backup/restore-yaml",
            data={"sections": sections},
            files={"file": ("export.yaml", content, "text/yaml")},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert set(data["sections_restored"]) == {"tag_groups", "ffmpeg_profiles"}

        # Only selected sections should have data
        assert test_session.query(TagGroup).count() == 1
        assert test_session.query(FFmpegProfile).count() == 1
        # Unselected sections should be empty
        assert test_session.query(ScheduledTask).count() == 0
        assert test_session.query(ChannelPipelineRule).count() == 0

    @pytest.mark.asyncio
    async def test_settings_restore_preserves_redacted(self, async_client, test_session):
        """Redacted password fields are kept from existing settings.

        The stored url is the archive's: a url the archive moves clears the
        kept Dispatcharr secrets instead (bead vbbhy).
        """
        content = _make_yaml_export()

        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {
            "url": "http://test:9191",
            "username": "old_user",
            "password": "real_password",
            "smtp_password": "real_smtp",
        }

        with patch("routers.backup.get_settings", return_value=mock_settings), \
             patch("routers.backup.save_settings") as mock_save, \
             patch("routers.backup.clear_settings_cache"):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={"sections": json.dumps(["settings"])},
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        data = response.json()
        assert "Skipped redacted field: password" in data["warnings"][0]

        # Verify save_settings was called with merged data
        saved = mock_save.call_args[0][0]
        assert saved.password == "real_password"
        assert saved.smtp_password == "real_smtp"
        assert saved.url == "http://test:9191"
        assert saved.username == "admin"

    @pytest.mark.asyncio
    async def test_partial_failure_handling(self, async_client, test_session):
        """Reports partial failures without aborting other sections.

        CodeQL py/stack-trace-exposure (#1412): the response error list MUST
        sanitize exception messages — the section key + exception class name
        is the contract; the raw str(e) (which can contain DB paths, SQL
        fragments, or schema details) MUST NOT leak.
        """
        content = _make_yaml_export()
        sections = json.dumps(["tag_groups", "auto_creation_rules"])

        # Use a distinctive secret-bearing message to assert it is NOT echoed
        # back to the client. The test exercises the sanitization explicitly.
        secret_msg = "DB error: /var/lib/secret/db.sqlite locked"

        # Make auto_creation_rules restore fail by patching the registry
        with patch.dict(
            "routers.backup._SECTION_RESTORERS",
            {"auto_creation_rules": MagicMock(side_effect=Exception(secret_msg))},
        ):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={"sections": sections},
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "tag_groups" in data["sections_restored"]
        assert "auto_creation_rules" in data["sections_failed"]
        # New contract: errors carry the section key + exception class only.
        assert any("auto_creation_rules: Exception" in e for e in data["errors"])
        # Negative assertion: the original message body MUST NOT leak.
        for entry in data["errors"]:
            assert "/var/lib/secret" not in entry
            assert "DB error" not in entry

        # tag_groups should still have been restored
        assert test_session.query(TagGroup).count() == 1

    @pytest.mark.asyncio
    async def test_settings_storage_failure_is_section_local_and_restore_continues(
        self, async_client, test_session
    ):
        content = _make_yaml_export()
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {
            "url": "",
            "username": "",
            "password": "existing_pass",
            "smtp_password": "existing_smtp",
        }

        with patch(
            "routers.backup.get_settings", return_value=mock_settings
        ), patch(
            "routers.backup.save_settings",
            side_effect=config_mod.MCPApiKeyStorageError("untrusted authority"),
        ):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={
                    "sections": json.dumps(
                        ["tag_groups", "settings", "scheduled_tasks"]
                    )
                },
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["sections_restored"] == ["tag_groups", "scheduled_tasks"]
        assert body["sections_failed"] == ["settings"]
        assert test_session.query(TagGroup).count() == 1
        assert test_session.query(ScheduledTask).count() == 1
        assert any("settings" in error.lower() for error in body["errors"])
        assert all("untrusted authority" not in error for error in body["errors"])

    @pytest.mark.parametrize(
        "settings_failure",
        [
            config_mod.MCPApiKeyStorageError("untrusted authority"),
            OSError("settings write failed"),
        ],
        ids=["mcp-storage", "generic-write"],
    )
    @pytest.mark.asyncio
    async def test_settings_failure_blocks_dispatcharr_restore_but_local_restore_continues(
        self, async_client, test_session, settings_failure
    ):
        content = _make_yaml_export()
        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = {
            "url": "http://old:9191",
            "username": "old_user",
            "password": "existing_pass",
            "smtp_password": "existing_smtp",
        }
        restore_m3u_accounts = AsyncMock(return_value={"warnings": []})

        with patch(
            "routers.backup.get_settings", return_value=mock_settings
        ), patch(
            "routers.backup.save_settings",
            side_effect=settings_failure,
        ), patch.dict(
            "routers.backup._DISPATCHARR_RESTORERS",
            {"m3u_accounts": restore_m3u_accounts},
        ):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={
                    "sections": json.dumps(
                        ["m3u_accounts", "settings", "scheduled_tasks"]
                    )
                },
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["sections_restored"] == ["scheduled_tasks"]
        assert body["sections_failed"] == ["settings", "m3u_accounts"]
        assert any(
            "m3u_accounts: settings restore failed" in error
            for error in body["errors"]
        )
        assert test_session.query(ScheduledTask).count() == 1
        restore_m3u_accounts.assert_not_awaited()

    @pytest.mark.parametrize("settings_mode", ["missing", "empty"])
    @pytest.mark.asyncio
    async def test_invalid_selected_settings_block_dispatcharr_restore(
        self, async_client, test_session, settings_mode
    ):
        export_data = yaml.safe_load(_make_yaml_export())
        if settings_mode == "missing":
            export_data.pop("settings", None)
        else:
            export_data["settings"] = {}
        content = yaml.dump(export_data, default_flow_style=False).encode()
        restore_m3u_accounts = AsyncMock(return_value={"warnings": []})

        with patch("routers.backup.get_settings") as get_settings, patch.dict(
            "routers.backup._DISPATCHARR_RESTORERS",
            {"m3u_accounts": restore_m3u_accounts},
        ):
            response = await async_client.post(
                "/api/backup/restore-yaml",
                data={
                    "sections": json.dumps(
                        ["m3u_accounts", "settings", "scheduled_tasks"]
                    )
                },
                files={"file": ("export.yaml", content, "text/yaml")},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert body["sections_restored"] == ["scheduled_tasks"]
        assert body["sections_failed"] == ["settings", "m3u_accounts"]
        assert test_session.query(ScheduledTask).count() == 1
        get_settings.assert_not_called()
        restore_m3u_accounts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_channel_groups_restore_upserts_by_name(self):
        """Channel groups restore must NOT delete existing groups — channels and
        streams reference them by ID, so deleting would orphan those FKs. Only
        groups missing by name should be created."""
        from routers.backup import _restore_channel_groups

        mock_client = AsyncMock()
        mock_client.get_channel_groups.return_value = [
            {"id": 1, "name": "My Teams"},
            {"id": 2, "name": "Local"},
        ]

        items = [
            {"id": 99, "name": "My Teams"},
            {"id": 100, "name": "Local"},
            {"id": 101, "name": "Sports"},
        ]

        with patch("routers.backup.get_client", return_value=mock_client):
            result = await _restore_channel_groups(items)

        mock_client.delete_channel_group.assert_not_called()
        mock_client.create_channel_group.assert_called_once_with("Sports")
        assert result["warnings"] == []

    @pytest.mark.asyncio
    async def test_rejects_invalid_yaml(self, async_client):
        """Returns 400 for invalid YAML content."""
        response = await async_client.post(
            "/api/backup/restore-yaml",
            data={"sections": json.dumps(["settings"])},
            files={"file": ("bad.yaml", b":: invalid yaml {{", "text/yaml")},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_rejects_unknown_sections(self, async_client):
        """Returns 400 for unknown section keys."""
        content = _make_yaml_export()
        response = await async_client.post(
            "/api/backup/restore-yaml",
            data={"sections": json.dumps(["nonexistent_section"])},
            files={"file": ("export.yaml", content, "text/yaml")},
        )
        assert response.status_code == 400
        assert "Unknown sections" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_rejects_empty_sections(self, async_client):
        """Returns 400 when no sections selected."""
        content = _make_yaml_export()
        response = await async_client.post(
            "/api/backup/restore-yaml",
            data={"sections": json.dumps([])},
            files={"file": ("export.yaml", content, "text/yaml")},
        )
        assert response.status_code == 400
        assert "at least one section" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_restore_replaces_existing_data(self, async_client, test_session):
        """Restore deletes existing records before recreating."""
        # Seed existing data
        test_session.add(TagGroup(name="OldGroup", is_builtin=False))
        test_session.add(FFmpegProfile(name="OldProfile", config='{}'))
        test_session.commit()

        assert test_session.query(TagGroup).count() == 1
        assert test_session.query(FFmpegProfile).count() == 1

        content = _make_yaml_export()
        response = await async_client.post(
            "/api/backup/restore-yaml",
            data={"sections": json.dumps(["tag_groups", "ffmpeg_profiles"])},
            files={"file": ("export.yaml", content, "text/yaml")},
        )

        assert response.status_code == 200
        # Old records replaced with new ones
        assert test_session.query(TagGroup).count() == 1
        assert test_session.query(TagGroup).first().name == "Countries"
        assert test_session.query(FFmpegProfile).count() == 1
        assert test_session.query(FFmpegProfile).first().name == "Test Profile"


def _create_journal_db_with_alert_methods(path, rows):
    """Create a real SQLite journal.db at `path` with the alert_methods table
    and the supplied rows. Each row is a dict with at least name, method_type,
    config (dict — will be JSON-encoded for storage)."""
    import sqlite3
    _add_legacy_baseline_tables(path)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE alert_methods ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, "
            "method_type TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "config TEXT NOT NULL, "
            "notify_info INTEGER NOT NULL DEFAULT 0, "
            "notify_success INTEGER NOT NULL DEFAULT 1, "
            "notify_warning INTEGER NOT NULL DEFAULT 1, "
            "notify_error INTEGER NOT NULL DEFAULT 1, "
            "alert_sources TEXT, "
            "last_sent_at TEXT, "
            "created_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00', "
            "updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00'"
            ")"
        )
        for row in rows:
            conn.execute(
                "INSERT INTO alert_methods (id, name, method_type, config) VALUES (?, ?, ?, ?)",
                (
                    row.get("id"),
                    row["name"],
                    row["method_type"],
                    json.dumps(row["config"]),
                ),
            )
        conn.commit()
    finally:
        conn.close()


class TestZipExportRedaction:
    """ZIP export must scrub credentials from settings.json AND journal.db.

    Closes the secret-leak gap (bd-l0nhi): the YAML export path was already
    redacting password + smtp_password, but the ZIP path wrote both files
    raw, leaking 5 settings credentials AND alert_methods.config rows that
    began carrying SMTP password as of PR #163.
    """

    @pytest.mark.asyncio
    async def test_zip_export_redacts_all_settings_credentials(
        self, async_client, tmp_path
    ):
        """Exported settings.json must contain ***REDACTED*** for every
        credential field in ``_SETTINGS_CREDENTIAL_FIELDS`` and none of the
        raw values may appear anywhere in the ZIP archive.

        bd-jmi1c P0-2 / bd-46g4t: extended from 5 to 6 fields when
        ``dispatcharr_api_key`` (canonical) was added in v0.17.1. The legacy
        ``api_key`` stays in the seed dict so the back-compat mirror in
        ``save_settings()`` is also covered.

        bead …-9kwzp.9: extended to 8 when the tuple started DERIVING
        ``config.ADMIN_ONLY_READ_REDACTED_FIELDS``. The seed dict has to keep
        pace with the tuple or this docstring's "every credential field" claim
        goes quietly false, which is precisely how the two missing fields
        stayed invisible. The dedicated derivation tests live in
        ``test_9kwzp9_backup_settings_read_parity.py``.
        """
        settings_file = tmp_path / "settings.json"
        # Distinctive values so we can search the ZIP for raw leaks.
        raw_creds = {
            "password": "raw-pass-DUDLAH",
            "dispatcharr_api_key": "raw-canonical-VANSIR-TEST",
            "api_key": "raw-apikey-PORDOX",
            "smtp_password": "raw-smtp-VOLTUM",
            "telegram_bot_token": "raw-tg-bot-NIXAR",
            "mcp_api_key": "raw-mcp-MERLIN",
            "discord_webhook_url": "https://discord.com/api/webhooks/1/raw-KELVAR",
            "telegram_chat_id": "raw-tg-chat-OSMIRE",
        }
        settings_dict = {"url": "http://test:9191", "username": "admin", **raw_creds}
        # File must exist for the CONFIG_FILE.exists() guard, but the actual
        # values come from get_settings() — patched below.
        settings_file.write_text(json.dumps(settings_dict))
        db_file = tmp_path / "journal.db"
        # Real (empty) SQLite DB — _scrub_journal_db_to_temp will open it.
        import sqlite3
        sqlite3.connect(str(db_file)).close()

        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        mock_settings = MagicMock()
        mock_settings.model_dump.return_value = settings_dict

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine), \
             patch("routers.backup.get_settings", return_value=mock_settings):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200
        archive_bytes = response.content
        # Belt-and-suspenders: raw values must not appear anywhere in the
        # entire archive — defends against future leak paths beyond settings.json.
        for field, value in raw_creds.items():
            assert value.encode() not in archive_bytes, (
                f"raw {field} value leaked into the ZIP archive"
            )

        buf = io.BytesIO(archive_bytes)
        with zipfile.ZipFile(buf) as zf:
            settings_in_zip = json.loads(zf.read("settings.json"))
        for field in raw_creds:
            assert settings_in_zip[field] == "***REDACTED***", (
                f"settings.{field} not redacted in ZIP"
            )
        # Non-credential fields must survive untouched.
        assert settings_in_zip["url"] == "http://test:9191"
        assert settings_in_zip["username"] == "admin"

    @pytest.mark.asyncio
    async def test_zip_export_redacts_alert_methods_smtp_password(
        self, async_client, tmp_path
    ):
        """alert_methods.config rows with credential-class keys must be
        scrubbed before the journal.db gets zipped (bd-l0nhi, PR #163 leak)."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps({"url": "http://test:9191"}))
        db_file = tmp_path / "journal.db"
        smtp_password_literal = "TOPSECRET-SMTP-LITERAL-XYZ"
        webhook_url_literal = "https://discord.example/leakme-WEBHOOK-XYZ"
        bot_token_literal = "tg-bot-LEAK-XYZ"
        ntfy_token_literal = "ntfy-token-LEAK-XYZ"
        _create_journal_db_with_alert_methods(db_file, [
            {
                "id": 1,
                "name": "SMTP Alerts",
                "method_type": "smtp",
                "config": {
                    "host": "smtp.example.com",
                    "port": 587,
                    "username": "alerts@example.com",
                    "password": smtp_password_literal,
                },
            },
            {
                "id": 2,
                "name": "Discord Alerts",
                "method_type": "discord",
                "config": {"webhook_url": webhook_url_literal},
            },
            {
                "id": 3,
                "name": "Telegram Alerts",
                "method_type": "telegram",
                "config": {"bot_token": bot_token_literal, "chat_id": "1234"},
            },
            {
                "id": 4,
                "name": "ntfy Alerts",
                "method_type": "ntfy",
                "config": {
                    "server_url": "https://ntfy.example.test/base",
                    "topic": "ecm",
                    "access_token": ntfy_token_literal,
                },
            },
        ])

        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/backup/create")

        assert response.status_code == 200
        # The whole archive payload must not contain any of the raw secrets.
        archive_bytes = response.content
        for literal in (smtp_password_literal, webhook_url_literal, bot_token_literal, ntfy_token_literal):
            assert literal.encode() not in archive_bytes, (
                f"raw alert_methods credential {literal!r} leaked into the ZIP"
            )

        # The scrubbed DB inside the ZIP should still be a valid SQLite
        # database with the rows replaced by REDACTED.
        buf = io.BytesIO(archive_bytes)
        with zipfile.ZipFile(buf) as zf:
            extracted = tmp_path / "extracted-journal.db"
            extracted.write_bytes(zf.read("journal.db"))
        import sqlite3
        conn = sqlite3.connect(str(extracted))
        try:
            cur = conn.cursor()
            cur.execute("SELECT id, config FROM alert_methods ORDER BY id")
            rows = cur.fetchall()
        finally:
            conn.close()
        configs = {row_id: json.loads(cfg) for row_id, cfg in rows}
        assert configs[1]["password"] == "***REDACTED***"
        assert configs[1]["host"] == "smtp.example.com"  # non-cred preserved
        assert configs[2]["webhook_url"] == "***REDACTED***"
        assert configs[3]["bot_token"] == "***REDACTED***"
        assert configs[4]["access_token"] == "***REDACTED***"
        assert configs[4]["server_url"] == "https://ntfy.example.test/base"
        assert configs[4]["topic"] == "***REDACTED***"
        # ``chat_id`` was asserted here as "non-cred preserved". Bead …-gi4zn
        # reclassifies it: a Telegram chat id is a bearer capability to post
        # into a chat, which is why the SETTINGS-level ``telegram_chat_id`` is
        # already in ``config.ADMIN_ONLY_READ_REDACTED_FIELDS`` and withheld
        # from a non-admin read. The identical value nested inside
        # alert_methods.config was the unprotected half of that pair.
        assert configs[3]["chat_id"] == "***REDACTED***"


class TestZipRestoreRedactionAware:
    """ZIP restore must preserve existing creds when the ZIP contains the
    REDACTED sentinel — both for settings.json and for alert_methods.config.

    Backward compat: legacy raw credentials still restore, except mcp_api_key,
    which always remains bound to the destination instance.
    """

    @pytest.mark.asyncio
    async def test_zip_restore_preserves_existing_creds_when_redacted(
        self, async_client, tmp_path
    ):
        """settings.json with ***REDACTED*** sentinels must keep the
        existing on-disk credential values."""
        settings_file = tmp_path / "settings.json"
        existing = {
            "url": "http://old:9191",
            "username": "existing_user",
            "password": "EXISTING-PASS-9999",
            "api_key": "EXISTING-API-9999",
            "smtp_password": "EXISTING-SMTP-9999",
            "telegram_bot_token": "EXISTING-TG-9999",
            "mcp_api_key": "EXISTING-MCP-9999",
        }
        settings_file.write_text(json.dumps(existing))
        authority_file = tmp_path / "api-key"
        authority_file.write_text("EXISTING-MCP-9999\n")
        authority_file.chmod(0o600)
        db_file = tmp_path / "journal.db"

        # Build a ZIP whose settings.json carries the redacted sentinels and a
        # *new* username — that non-cred field must override; the creds must
        # survive from the existing on-disk file. The url is the stored one: a
        # url the archive moves clears the kept Dispatcharr secrets instead
        # (bead vbbhy, tests/routers/test_vbbhy_restore_secret_destination.py).
        zipped_settings = json.dumps({
            "url": "http://old:9191",
            "username": "restored_user",
            "password": "***REDACTED***",
            "api_key": "***REDACTED***",
            "smtp_password": "***REDACTED***",
            "telegram_bot_token": "***REDACTED***",
            "mcp_api_key": "***REDACTED***",
        })
        backup = _make_backup_zip(settings_content=zipped_settings)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch.object(config_mod, "MCP_KEY_FILE", authority_file), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        restored = json.loads(settings_file.read_text())
        # Credentials kept from existing file
        assert restored["password"] == "EXISTING-PASS-9999"
        assert restored["api_key"] == "EXISTING-API-9999"
        assert restored["smtp_password"] == "EXISTING-SMTP-9999"
        assert restored["telegram_bot_token"] == "EXISTING-TG-9999"
        assert restored["mcp_api_key"] == "EXISTING-MCP-9999"
        # Non-credential fields took the restored values
        assert restored["url"] == "http://old:9191"
        assert restored["username"] == "restored_user"

    @pytest.mark.asyncio
    async def test_zip_restore_preserves_alert_method_creds_when_redacted(
        self, async_client, tmp_path
    ):
        """alert_methods.config rows whose credential-class fields are
        REDACTED in the restored DB must be re-merged from the pre-restore
        snapshot, matched by row id."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps({"url": "http://test:9191"}))
        db_file = tmp_path / "journal.db"

        # Pre-existing DB has real creds in row id=1 (SMTP) and id=2 (Discord).
        existing_smtp_pass = "PRESERVE-SMTP-PASS-1234"
        existing_webhook = "https://discord.example/PRESERVE-WEBHOOK"
        _create_journal_db_with_alert_methods(db_file, [
            {
                "id": 1,
                "name": "SMTP",
                "method_type": "smtp",
                "config": {"host": "smtp.old", "password": existing_smtp_pass},
            },
            {
                "id": 2,
                "name": "Discord",
                "method_type": "discord",
                "config": {"webhook_url": existing_webhook},
            },
        ])

        # Build a ZIP whose journal.db has the same row ids but with REDACTED
        # config keys — emulates a redacted backup made elsewhere.
        zipped_db = tmp_path / "zipped-journal.db"
        _create_journal_db_with_alert_methods(zipped_db, [
            {
                "id": 1,
                "name": "SMTP-from-zip",
                "method_type": "smtp",
                "config": {"host": "smtp.new", "password": "***REDACTED***"},
            },
            {
                "id": 2,
                "name": "Discord-from-zip",
                "method_type": "discord",
                "config": {"webhook_url": "***REDACTED***"},
            },
        ])
        backup = _make_backup_zip(db_content=zipped_db.read_bytes())

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        # Verify post-restore DB carries restored row contents BUT with creds
        # re-merged from the pre-restore snapshot.
        import sqlite3
        conn = sqlite3.connect(str(db_file))
        try:
            cur = conn.cursor()
            cur.execute("SELECT id, name, config FROM alert_methods ORDER BY id")
            rows = cur.fetchall()
        finally:
            conn.close()
        by_id = {row_id: (name, json.loads(cfg)) for row_id, name, cfg in rows}
        # Names came from the ZIP (full row replacement)
        assert by_id[1][0] == "SMTP-from-zip"
        assert by_id[2][0] == "Discord-from-zip"
        # Non-credential fields came from the ZIP
        assert by_id[1][1]["host"] == "smtp.new"
        # Credential fields re-merged from pre-restore snapshot
        assert by_id[1][1]["password"] == existing_smtp_pass
        assert by_id[2][1]["webhook_url"] == existing_webhook

    @pytest.mark.asyncio
    async def test_real_restore_endpoint_does_not_transplant_ntfy_on_row_id_collision(
        self, async_client, tmp_path
    ):
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps({"url": "http://test:9191"}))
        db_file = tmp_path / "journal.db"
        local_topic = "local-private-topic"
        local_token = "<local-private-token>"
        _create_journal_db_with_alert_methods(db_file, [{
            "id": 1,
            "name": "Local ntfy",
            "method_type": "ntfy",
            "config": {
                "server_url": "https://ntfy.example.test",
                "topic": local_topic,
                "access_token": local_token,
            },
        }])

        zipped_db = tmp_path / "zipped-journal.db"
        _create_journal_db_with_alert_methods(zipped_db, [{
            "id": 1,
            "name": "Colliding SMTP",
            "method_type": "smtp",
            "config": {"host": "smtp.archive", "password": "***REDACTED***"},
        }])
        backup = _make_backup_zip(db_content=zipped_db.read_bytes())

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        conn = sqlite3.connect(str(db_file))
        try:
            method_type, config = conn.execute(
                "SELECT method_type, config FROM alert_methods WHERE id=1"
            ).fetchone()
        finally:
            conn.close()
        assert method_type == "smtp"
        assert local_topic not in config
        assert local_token not in config

    @pytest.mark.asyncio
    async def test_zip_restore_legacy_non_redacted_preserves_only_destination_mcp_key(
        self, async_client, tmp_path
    ):
        """Backward-compat smoke: a legacy ZIP with raw credential values
        restores them as-is except for the destination's MCP bearer key."""
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps({
            "url": "http://existing:9191",
            "password": "should-be-overwritten",
            "mcp_api_key": "destination-mcp-key",
        }))
        authority_file = tmp_path / "api-key"
        authority_file.write_text("destination-mcp-key\n")
        authority_file.chmod(0o600)
        db_file = tmp_path / "journal.db"

        legacy_settings = json.dumps({
            "url": "http://restored:9191",
            "username": "restored_user",
            "password": "raw-restored-pass",
            "smtp_password": "raw-restored-smtp",
            "mcp_api_key": "hostile-legacy-mcp-key",
        })
        backup = _make_backup_zip(settings_content=legacy_settings)

        with patch("routers.backup.CONFIG_DIR", tmp_path), \
             patch("routers.backup.CONFIG_FILE", settings_file), \
             patch("routers.backup.JOURNAL_DB_FILE", db_file), \
             patch.object(config_mod, "MCP_KEY_FILE", authority_file), \
             patch("routers.backup.close_db"), \
             patch("routers.backup.init_db"), \
             patch("routers.backup.clear_settings_cache"), \
             patch("routers.backup.reset_client"):
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", backup, "application/zip")},
            )

        assert response.status_code == 200
        restored = json.loads(settings_file.read_text())
        # Legacy credentials still come from the ZIP, except the instance-bound
        # MCP bearer key, which cannot be imported from an untrusted artifact.
        assert restored["url"] == "http://restored:9191"
        assert restored["username"] == "restored_user"
        assert restored["password"] == "raw-restored-pass"
        assert restored["smtp_password"] == "raw-restored-smtp"
        assert restored["mcp_api_key"] == "destination-mcp-key"


# Bead 1pqgo: a restore looks up an archived outbound host; never on the network.
pytestmark = pytest.mark.usefixtures("no_real_dns")
