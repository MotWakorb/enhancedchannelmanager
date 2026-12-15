"""bead enhancedchannelmanager-lqfds.8: a pre-v0.16.0 backup is refused by name.

Restoring a Full Backup whose journal.db was last used by an ECM release older
than v0.16.0 runs ``init_db`` on that database, which refuses it as an
unsupported upgrade path and rolls the restore back. Before this bead the
operator saw only the generic "could not be restored" text, with nothing to say
the backup's age was the cause or which release to go through.

The producer, the endpoints, the rollback and ``init_db`` are all real, against
a throwaway CONFIG_DIR (the ``real_journal`` fixture from the lqfds.1 suite).
Only the Dispatcharr client reset is stubbed.
"""
from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from routers import backup as backup_mod
from tests.routers.test_lqfds1_legacy_save_restore_round_trip import (  # noqa: F401
    _alembic_version,
    _head_revision,
    _schema_objects,
    real_journal,
)


def _pre_baseline_journal(directory: Path) -> bytes:
    """journal.db bytes shaped like a pre-v0.16.0 database.

    Baseline 0001 tables, no ``alembic_version``, and one baseline column
    (``unique_client_connections.username``) that such a database could lack.
    """
    from alembic import command
    from alembic.config import Config

    import database

    db_file = directory / "pre-baseline.db"
    cfg = Config(str(database.ALEMBIC_INI_PATH))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    command.upgrade(cfg, "0001")
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("DROP TABLE alembic_version")
        conn.execute("ALTER TABLE unique_client_connections DROP COLUMN username")
        conn.commit()
    finally:
        conn.close()
    return db_file.read_bytes()


def _with_journal(archive: Path, journal: bytes) -> bytes:
    """The same legacy Full Backup ZIP with its journal.db replaced."""
    out = io.BytesIO()
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = journal if item.filename == "journal.db" else src.read(item)
            dst.writestr(item, data)
    return out.getvalue()


async def _post(async_client, endpoint: str, archive: bytes):
    if endpoint == "/api/backup/restore-saved":
        name = "ecm-backup-2016-01-01_000000.zip"
        (backup_mod.BACKUPS_DIR / name).write_bytes(archive)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    ["/api/backup/restore", "/api/backup/restore-saved", "/api/backup/restore-initial"],
)
async def test_pre_baseline_backup_is_refused_with_the_release_to_go_through(
    real_journal, async_client, tmp_path, endpoint
):
    schema_before = _schema_objects(real_journal)
    with patch.object(backup_mod, "reset_client"):
        saved = await async_client.post("/api/backup/save")
        assert saved.status_code == 200, saved.text
        artifact = backup_mod.BACKUPS_DIR / saved.json()["filename"]
        archive = _with_journal(artifact, _pre_baseline_journal(tmp_path))

        response = await _post(async_client, endpoint, archive)

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    detail = response.json()["detail"]
    assert detail == backup_mod.LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL
    assert "older than v0.16.0" in detail
    assert "Nothing was changed" in detail
    # The rollback put the prior database back, at head, every object intact.
    assert _alembic_version(real_journal) == _head_revision()
    assert _schema_objects(real_journal) == schema_before


def test_the_unsupported_version_detail_is_a_fixed_constant():
    failed = backup_mod.LegacyRestoreFailed(
        backup_mod.LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL
    )
    assert failed.detail == backup_mod.LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL


@pytest.mark.asyncio
async def test_handler_sends_the_unsupported_version_detail():
    from main import legacy_restore_failed_handler

    detail = backup_mod.LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL
    response = await legacy_restore_failed_handler(
        None, backup_mod.LegacyRestoreFailed(detail)
    )

    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": detail}
