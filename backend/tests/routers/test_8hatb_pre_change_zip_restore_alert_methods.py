"""Restoring a ZIP backup taken before GH #1026 keeps Discord and Telegram.

#1027 review finding 2. Before #1026 the shared Discord webhook and Telegram
bot lived in ``settings.json``; a standard (redacted) backup carries them as
``***REDACTED***``. On an upgraded instance those fields are empty and the
destinations are ``alert_methods`` rows. Restoring the old archive:

* ``_merge_settings_preserving_redacted`` keeps the live (empty) legacy
  fields, because a placeholder never overwrites a live value;
* the archived ``journal.db`` predates the migration, so it has no Discord or
  Telegram rows, and it replaces the live database;
* the post-restore migration then finds nothing to migrate.

Net effect before the fix: every Discord and Telegram destination silently
vanished. Now the live rows of a type whose legacy secret the archive
redacted are carried into the restored database, and when there is no live
row to carry the restore response says the destination must be re-entered.

The archive is produced by the real standard-backup producer
(``_create_backup_zip``) from a source instance that still has the legacy
settings fields, and restored with the real ``_restore_from_zip``. Only the
database lifecycle (close/init) and the Dispatcharr client reset are stubbed.
"""
import json
import sqlite3
import zipfile
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine

import database
import config
from credential_sentinel import REDACTION_SENTINEL
from routers import backup as backup_mod

WEBHOOK = "https://discord.com/api/webhooks/" + "5150/" + "prechange" + "hook"
OTHER_WEBHOOK = "https://discord.com/api/webhooks/" + "5151/" + "added" + "later"
BOT_TOKEN = "246813579:" + "AAEprechange" + "token0001"
CHAT_ID = "-100246813579"


def _journal(path, rows=()):
    """A journal.db with the real current schema and ``rows`` in alert_methods."""
    engine = create_engine(f"sqlite:///{path}")
    database.Base.metadata.create_all(bind=engine)
    engine.dispose()
    with sqlite3.connect(path) as conn:
        for row in rows:
            row = {
                "enabled": 1, "notify_info": 1, "notify_success": 1,
                "notify_warning": 1, "notify_error": 1,
                "created_at": "2026-10-01 00:00:00", "updated_at": "2026-10-01 00:00:00", **row,
            }
            row["config"] = json.dumps(row["config"])
            columns = ", ".join(row)
            conn.execute(
                f"INSERT INTO alert_methods ({columns}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
        conn.commit()
        # database.py's engine listener turns WAL on; fold the WAL back in so
        # the file alone holds every row (the producer copies the file, and
        # its own checkpoint is stubbed in these fixtures).
        conn.execute("PRAGMA journal_mode=DELETE")
    return path


def _settings_file(path, **fields):
    settings = config.DispatcharrSettings(url="http://dispatcharr:9191", **fields)
    path.write_text(json.dumps(settings.model_dump(mode="json")))
    return path


def _rewrite_archive(archive, *, drop_marker=False, settings_update=None):
    """Rewrite ``archive`` in place: optionally drop the post-change manifest
    marker and update archived settings.json keys."""
    with zipfile.ZipFile(archive) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    manifest = json.loads(members["ecm_backup.json"])
    if drop_marker:
        manifest.pop(backup_mod.LEGACY_NOTIFICATIONS_MIGRATED_MARKER, None)
    members["ecm_backup.json"] = json.dumps(manifest).encode()
    if settings_update:
        settings = json.loads(members["settings.json"])
        settings.update(settings_update)
        members["settings.json"] = json.dumps(settings).encode()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return archive


def _pre_change_standard_archive(tmp_path, source_rows=(), **legacy):
    """A standard backup as a pre-#1026 producer wrote it.

    The current producer's output minus the manifest marker: settings.json and
    the scrubbed journal.db have the same shape before and after the change
    (every credential-class settings field, the three legacy ones included, is
    written as the sentinel), and the marker is the only thing #1026 adds.
    """
    return _rewrite_archive(_standard_archive(tmp_path, source_rows, **legacy), drop_marker=True)


def _standard_archive(tmp_path, source_rows=(), **legacy):
    """A standard backup from the current producer."""
    source = tmp_path / "source"
    source.mkdir()
    settings = _settings_file(source / "settings.json", **legacy)
    journal = _journal(source / "journal.db", rows=[{
        "id": 1, "name": "Email", "method_type": "smtp",
        "config": {"to_emails": ["ops@example.test"]},
    }, *source_rows])
    engine = MagicMock()
    engine.connect.side_effect = RuntimeError("no checkpoint in fixture")
    with (
        patch.object(backup_mod, "CONFIG_DIR", source),
        patch.object(backup_mod, "CONFIG_FILE", settings),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=engine),
    ):
        artifact = backup_mod._create_backup_zip().getvalue()
    archive = tmp_path / "standard.zip"
    archive.write_bytes(artifact)
    return archive


def _restore(tmp_path, archive, live_rows):
    """Restore ``archive`` onto an upgraded instance holding ``live_rows``."""
    live = tmp_path / "live"
    live.mkdir()
    settings = _settings_file(live / "settings.json")  # legacy fields already migrated away
    journal = _journal(live / "journal.db", rows=live_rows)
    with zipfile.ZipFile(archive) as zf:
        with patch.object(backup_mod, "CONFIG_DIR", live):
            plan = backup_mod._validate_backup_zip(zf)
        try:
            with (
                patch.object(backup_mod, "CONFIG_DIR", live),
                patch.object(backup_mod, "CONFIG_FILE", settings),
                patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
                patch.object(backup_mod, "close_db"),
                patch.object(backup_mod, "init_db"),
                patch.object(backup_mod, "clear_settings_cache"),
                patch.object(backup_mod, "reset_client"),
                patch("notification_migration.migrate_after_settings_restore"),
            ):
                restored = backup_mod._restore_from_zip(zf, plan)
                notices = backup_mod._post_restore_account_notices()
        finally:
            plan.close()
    assert "journal.db" in restored
    return journal, notices


def _rows(journal):
    with sqlite3.connect(journal) as conn:
        conn.row_factory = sqlite3.Row
        return [
            {**dict(row), "config": json.loads(row["config"])}
            for row in conn.execute("SELECT * FROM alert_methods ORDER BY id")
        ]


def _archived_settings(archive):
    with zipfile.ZipFile(archive) as zf:
        return json.loads(zf.read("settings.json"))


def _manifest(archive):
    with zipfile.ZipFile(archive) as zf:
        return json.loads(zf.read("ecm_backup.json"))


def test_current_producer_stamps_the_post_change_marker(tmp_path):
    """The marker is what tells a restore the archive's Discord / Telegram
    destinations are journal.db rows. The settings sentinel cannot: the
    producer writes it for every credential field, empty or not."""
    archive = _standard_archive(tmp_path)
    assert _manifest(archive)[backup_mod.LEGACY_NOTIFICATIONS_MIGRATED_MARKER] is True
    assert _archived_settings(archive)["discord_webhook_url"] == REDACTION_SENTINEL


def test_fixture_archive_is_a_redacted_pre_change_backup(tmp_path):
    archive = _pre_change_standard_archive(
        tmp_path, discord_webhook_url=WEBHOOK, telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID,
    )
    assert backup_mod.LEGACY_NOTIFICATIONS_MIGRATED_MARKER not in _manifest(archive)
    settings = _archived_settings(archive)
    assert settings["discord_webhook_url"] == REDACTION_SENTINEL
    assert settings["telegram_bot_token"] == REDACTION_SENTINEL
    assert settings["telegram_chat_id"] == REDACTION_SENTINEL
    assert WEBHOOK.encode() not in archive.read_bytes()
    archived_journal = tmp_path / "archived.db"
    with zipfile.ZipFile(archive) as zf:
        archived_journal.write_bytes(zf.read("journal.db"))
    assert [(r["method_type"], r["config"]) for r in _rows(archived_journal)] == [
        ("smtp", {"to_emails": ["ops@example.test"]}),
    ]


def test_live_discord_and_telegram_rows_survive_a_redacted_pre_change_restore(tmp_path):
    archive = _pre_change_standard_archive(
        tmp_path, discord_webhook_url=WEBHOOK, telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID,
    )
    live_rows = [
        {"id": 1, "name": "Discord", "method_type": "discord",
         "config": {"webhook_url": WEBHOOK, "username": "ECM Alerts"},
         "alert_sources": json.dumps({"emby": {"enabled": False}})},
        {"id": 2, "name": "Telegram", "method_type": "telegram",
         "config": {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}, "notify_info": 0},
        {"id": 3, "name": "Errors", "method_type": "discord",
         "config": {"webhook_url": OTHER_WEBHOOK}, "enabled": 0},
    ]

    journal, notices = _restore(tmp_path, archive, live_rows)

    rows = _rows(journal)
    by_type = {}
    for row in rows:
        by_type.setdefault(row["method_type"], []).append(row)
    # The archive's own row is restored.
    assert [r["config"] for r in by_type["smtp"]] == [{"to_emails": ["ops@example.test"]}]
    # Every live Discord / Telegram row is carried over whole: secret, name,
    # enabled state, severities and category filters.
    discord = {r["name"]: r for r in by_type["discord"]}
    assert discord["Discord"]["config"] == {"webhook_url": WEBHOOK, "username": "ECM Alerts"}
    assert json.loads(discord["Discord"]["alert_sources"]) == {"emby": {"enabled": False}}
    assert discord["Errors"]["config"] == {"webhook_url": OTHER_WEBHOOK}
    assert discord["Errors"]["enabled"] == 0
    [telegram] = by_type["telegram"]
    assert telegram["config"] == {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}
    assert telegram["notify_info"] == 0
    # The operator is told why these were not replaced by the backup's.
    [kept] = [n for n in notices if "Alert Methods" in n]
    assert "3 Discord/Telegram destination(s) were kept" in kept


def test_a_destination_the_archive_already_holds_is_not_duplicated(tmp_path):
    """A pre-change instance could also have a Discord alert-method row
    (created through the API). The archive carries it with the webhook
    redacted, and the existing by-id merge puts the live webhook back; the
    carry-over must then see the same destination and not add a second."""
    archive = _pre_change_standard_archive(
        tmp_path, discord_webhook_url=WEBHOOK,
        source_rows=[{"id": 5, "name": "API Discord", "method_type": "discord",
                      "config": {"webhook_url": WEBHOOK}}],
    )
    live_rows = [{"id": 5, "name": "API Discord", "method_type": "discord", "config": {"webhook_url": WEBHOOK}}]

    journal, _notices = _restore(tmp_path, archive, live_rows)

    discord = [r for r in _rows(journal) if r["method_type"] == "discord"]
    assert [(r["id"], r["config"]["webhook_url"]) for r in discord] == [(5, WEBHOOK)]


def test_restore_with_no_live_row_to_keep_says_to_re_enter_it(tmp_path):
    archive = _pre_change_standard_archive(
        tmp_path, discord_webhook_url=WEBHOOK, telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID,
    )

    journal, notices = _restore(tmp_path, archive, live_rows=[])

    assert [r["method_type"] for r in _rows(journal)] == ["smtp"]
    [notice] = [n for n in notices if "Alert Methods" in n]
    assert "shared Discord webhook" in notice
    assert "shared Telegram bot" in notice
    assert "add it again" in notice


def test_only_a_type_the_archive_redacted_is_carried(tmp_path):
    """Archives produced before bead 9kwzp.9 redacted only the Telegram token;
    an unconfigured webhook was written as "". Such an archive says Discord
    was not configured, so the restore replaces Discord rows as archived, and
    keeps the live Telegram row whose token it could not carry."""
    archive = _rewrite_archive(
        _pre_change_standard_archive(tmp_path),
        settings_update={"discord_webhook_url": "", "telegram_chat_id": ""},
    )
    live_rows = [
        {"id": 1, "name": "Discord", "method_type": "discord", "config": {"webhook_url": WEBHOOK}},
        {"id": 2, "name": "Telegram", "method_type": "telegram",
         "config": {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}},
    ]

    journal, _notices = _restore(tmp_path, archive, live_rows)

    assert sorted(r["method_type"] for r in _rows(journal)) == ["smtp", "telegram"]


def test_post_change_archive_restores_alert_methods_as_archived(tmp_path):
    """An archive stamped with the marker holds its Discord / Telegram
    destinations as rows: nothing is carried, and the restore replaces the
    alert methods as for any other table, even though its settings.json
    carries the (empty) legacy fields as the sentinel."""
    archive = _standard_archive(tmp_path)
    live_rows = [{"id": 1, "name": "Discord", "method_type": "discord", "config": {"webhook_url": WEBHOOK}}]

    journal, notices = _restore(tmp_path, archive, live_rows)

    assert [r["method_type"] for r in _rows(journal)] == ["smtp"]
    assert not any("Alert Methods" in n for n in notices)


@pytest.mark.asyncio
async def test_credential_bearing_pre_change_zip_is_migrated_into_rows(
    async_client, test_session, tmp_path, monkeypatch,
):
    """A non-redacted pre-change ZIP carries the real values: the restore
    writes them to settings.json and the post-restore migration turns them
    into Discord / Telegram rows on the live database."""
    import alert_methods
    from models import AlertMethod

    live = tmp_path / "live"
    live.mkdir()
    settings_path = _settings_file(live / "settings.json")
    journal = _journal(live / "journal.db")
    monkeypatch.setattr(config, "CONFIG_DIR", live)
    monkeypatch.setattr(config, "CONFIG_FILE", settings_path)
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", live / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", live / "mcp" / "api-key")
    (live / "mcp").mkdir(mode=0o700)
    monkeypatch.setattr(alert_methods, "_manager", None)
    config.clear_settings_cache()

    source_journal = _journal(tmp_path / "archived-journal.db")
    archive = tmp_path / "legacy-credentialed.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        legacy = config.DispatcharrSettings(
            url="http://dispatcharr:9191", discord_webhook_url=WEBHOOK,
            telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID,
        ).model_dump(mode="json")
        zf.writestr("settings.json", json.dumps(legacy))
        zf.writestr("journal.db", source_journal.read_bytes())
        zf.writestr("ecm_backup.json", json.dumps({"version": "0.18.2-0040", "files": ["settings.json", "journal.db"]}))

    try:
        with zipfile.ZipFile(archive) as zf:
            with patch.object(backup_mod, "CONFIG_DIR", live):
                plan = backup_mod._validate_backup_zip(zf)
            try:
                with (
                    patch.object(backup_mod, "CONFIG_DIR", live),
                    patch.object(backup_mod, "CONFIG_FILE", settings_path),
                    patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
                    patch.object(backup_mod, "close_db"),
                    patch.object(backup_mod, "init_db"),
                    patch.object(backup_mod, "reset_client"),
                ):
                    backup_mod._restore_from_zip(zf, plan)
            finally:
                plan.close()

        test_session.expire_all()
        rows = test_session.query(AlertMethod).order_by(AlertMethod.id).all()
        assert [(r.method_type, json.loads(r.config)) for r in rows] == [
            ("discord", {"webhook_url": WEBHOOK, "username": "ECM Alerts"}),
            ("telegram", {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}),
        ]
        config.clear_settings_cache()
        on_disk = config.get_settings()
        assert (on_disk.discord_webhook_url, on_disk.telegram_bot_token) == ("", "")
    finally:
        config.clear_settings_cache()


# Bead 1pqgo: a restore looks up an archived outbound host; never on the network.
pytestmark = pytest.mark.usefixtures("no_real_dns")
