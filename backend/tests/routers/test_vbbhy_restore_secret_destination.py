"""A restore that moves a stored secret's destination clears that secret (bead vbbhy).

A standard backup carries every secret as ``***REDACTED***``, and every
settings restore keeps the live secret when the archive carries the
placeholder (or leaves the key out). Until this bead each restore also applied
the archive's destination, so a crafted or foreign backup could point SMTP,
Emby, Plex, Jellyfin or Dispatcharr at a new host and take the stored secret
there on the next send, poll or login.

Bead ivxuv made ``POST /api/settings`` refuse that move without the secret.
A restore must not refuse the whole restore, so the rule here is the restore's
version of it, decided by the same comparison the save makes
(``routers.settings.destination_changed``):

* the destination moves and the archive has no real value for the secret: the
  secret is cleared, and the restore's own report channel carries a note that
  names the service and asks for the secret again;
* the destination moves and the archive carries a real secret: that secret is
  used, no note;
* the destination does not move (also: only differs as the save would not
  count, or is the placeholder itself): the stored secret is kept, no note;
* a backup of this same instance restored onto it: nothing lost, no note.

Three paths, each with its own report channel: the legacy ZIP restore
(``_restore_from_zip``, the response ``notices``), the YAML section restore
(``_restore_settings``, its ``warnings``), and the DBAS ECM-settings importer
(``report.notes`` plus a credential re-entry row). The DBAS importer never
restores the Dispatcharr connection at all, which is pinned too.
"""
from __future__ import annotations

import io
import json
import zipfile
from unittest.mock import MagicMock, patch

import pytest
import yaml

import config
from credential_sentinel import REDACTION_SENTINEL
from dbas.restore_contracts import EntityType, RestoreReport
from routers import backup as backup_mod
from tests.routers.test_8hatb_pre_change_zip_restore_alert_methods import _journal

# Test-only values, built so no scanner reads them as a credential.
STORED_SECRET = "stored-" + "secret-" + "value"
ARCHIVED_SECRET = "archived-" + "secret-" + "value"

# (destination, secret, stored destination, moved destination, service word)
PAIRS = [
    ("smtp_host", "smtp_password", "mail.stored.test", "mail.other.test", "SMTP"),
    ("emby_base_url", "emby_api_key", "http://emby.stored:8096", "http://emby.other:8096", "Emby"),
    ("plex_base_url", "plex_token", "http://plex.stored:32400", "http://plex.other:32400", "Plex"),
    (
        "jellyfin_base_url", "jellyfin_api_key",
        "http://jellyfin.stored:8096", "http://jellyfin.other:8096", "Jellyfin",
    ),
    ("url", "password", "http://dispatcharr.stored:9191", "http://dispatcharr.other:9191", "Dispatcharr"),
    (
        "url", "dispatcharr_api_key",
        "http://dispatcharr.stored:9191", "http://dispatcharr.other:9191", "Dispatcharr",
    ),
]
PAIR_IDS = [f"{destination}+{secret}" for destination, secret, *_ in PAIRS]
# The DBAS importer never writes the Dispatcharr connection.
NON_DISPATCHARR_PAIRS = [p for p in PAIRS if p[0] != "url"]
NON_DISPATCHARR_IDS = [f"{d}+{s}" for d, s, *_ in NON_DISPATCHARR_PAIRS]

# A destination that differs only as the save does not count as a change:
# a base URL path (the save stores scheme and authority only).
SAME_AFTER_NORMALIZATION = {
    "emby_base_url": "http://emby.stored:8096/web/index.html",
    "plex_base_url": "http://plex.stored:32400/",
    "jellyfin_base_url": "http://jellyfin.stored:8096/jellyfin",
    "url": "http://dispatcharr.stored:9191/",
}


def _live_fields(destination: str, secret: str, stored_destination: str) -> dict:
    """Every pair configured, with ``destination`` and ``secret`` the one under test."""
    fields = {
        "url": "http://dispatcharr.stored:9191",
        "username": "admin",
        "smtp_host": "mail.stored.test",
        "emby_base_url": "http://emby.stored:8096",
        "plex_base_url": "http://plex.stored:32400",
        "jellyfin_base_url": "http://jellyfin.stored:8096",
    }
    fields[destination] = stored_destination
    fields[secret] = STORED_SECRET
    if secret == "dispatcharr_api_key":
        fields["auth_method"] = "api_key"
    return fields


def _note_texts(texts, service: str) -> list[str]:
    return [t for t in texts if service in t and "again" in t]


def _assert_note_is_clean(note: str, secret: str) -> None:
    # Names the service, never a field id or a value. ("password" is also the
    # plain word in "Dispatcharr password", so only the underscored ids are checked.)
    if "_" in secret:
        assert secret not in note
    assert STORED_SECRET not in note
    assert ARCHIVED_SECRET not in note
    assert "Settings" in note


@pytest.fixture
def isolated_settings(monkeypatch, tmp_path):
    """Real settings persistence under tmp_path; the cache cleared both ways (rd8id)."""
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "mcp" / "api-key")
    (tmp_path / "mcp").mkdir(mode=0o700)
    config.clear_settings_cache()
    yield
    config.clear_settings_cache()


# --------------------------------------------------------------------------
# Legacy ZIP restore
# --------------------------------------------------------------------------


def _zip_from_instance(tmp_path, live: config.DispatcharrSettings) -> bytes:
    """A standard backup of ``live``, from the real legacy producer."""
    source = tmp_path / "source"
    source.mkdir()
    settings_file = source / "settings.json"
    settings_file.write_text(json.dumps(live.model_dump(mode="json")))
    journal = _journal(source / "journal.db")
    engine = MagicMock()
    engine.connect.side_effect = RuntimeError("no checkpoint in fixture")
    with (
        patch.object(backup_mod, "CONFIG_DIR", source),
        patch.object(backup_mod, "CONFIG_FILE", settings_file),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=engine),
        patch.object(backup_mod, "get_settings", return_value=live),
    ):
        return backup_mod._create_backup_zip().getvalue()


def _rewrite_settings(archive: bytes, update: dict, drop: tuple = ()) -> bytes:
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    settings = json.loads(members["settings.json"])
    settings.update(update)
    for key in drop:
        settings.pop(key, None)
    members["settings.json"] = json.dumps(settings).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return out.getvalue()


def _zip_restore(tmp_path, live_fields: dict, *, update: dict, drop: tuple = ()):
    """Restore a standard backup of the live instance, with ``update`` applied
    to its settings.json, onto that instance. Returns (restored, notices)."""
    live = config.DispatcharrSettings(**live_fields)
    archive = _rewrite_settings(_zip_from_instance(tmp_path, live), update, drop)
    target = tmp_path / "live"
    target.mkdir()
    settings_file = target / "settings.json"
    stored = live.model_copy(deep=True)
    if stored.dispatcharr_api_key:
        stored.api_key = stored.dispatcharr_api_key  # as save_settings stores it
    settings_file.write_text(json.dumps(stored.model_dump(mode="json")))
    journal = _journal(target / "journal.db")
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        with patch.object(backup_mod, "CONFIG_DIR", target):
            plan = backup_mod._validate_backup_zip(zf)
        try:
            with (
                patch.object(backup_mod, "CONFIG_DIR", target),
                patch.object(backup_mod, "CONFIG_FILE", settings_file),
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
    assert "settings.json" in restored
    return json.loads(settings_file.read_text()), notices


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_zip_moved_destination_with_redacted_secret_clears_it_with_a_notice(
    isolated_settings, tmp_path, destination, secret, stored, moved, service,
):
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored), update={destination: moved},
    )

    assert restored[destination] == moved
    assert restored[secret] == ""
    if secret == "dispatcharr_api_key":
        assert restored["api_key"] == ""  # the legacy mirror cannot bring it back
    (note,) = _note_texts(notices, service)
    _assert_note_is_clean(note, secret)


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_zip_moved_destination_with_the_secret_left_out_clears_it(
    isolated_settings, tmp_path, destination, secret, stored, moved, service,
):
    drop = (secret, "api_key") if secret == "dispatcharr_api_key" else (secret,)
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored), update={destination: moved}, drop=drop,
    )

    assert restored[destination] == moved
    assert restored[secret] == ""
    assert len(_note_texts(notices, service)) == 1


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_zip_moved_destination_with_a_real_secret_uses_it(
    isolated_settings, tmp_path, destination, secret, stored, moved, service,
):
    update = {destination: moved, secret: ARCHIVED_SECRET}
    if secret == "dispatcharr_api_key":
        update["api_key"] = ARCHIVED_SECRET
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored), update=update,
    )

    assert restored[destination] == moved
    assert restored[secret] == ARCHIVED_SECRET
    assert _note_texts(notices, service) == []


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_zip_unchanged_destination_keeps_the_secret(
    isolated_settings, tmp_path, destination, secret, stored, moved, service,
):
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored), update={destination: stored},
    )

    assert restored[secret] == STORED_SECRET
    assert _note_texts(notices, service) == []


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_zip_same_instance_round_trip_keeps_everything_without_a_notice(
    isolated_settings, tmp_path, destination, secret, stored, moved, service,
):
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored), update={},
    )

    assert restored[destination] == stored
    assert restored[secret] == STORED_SECRET
    assert notices == []


@pytest.mark.parametrize("destination", sorted(SAME_AFTER_NORMALIZATION))
def test_zip_base_url_equal_after_normalization_is_not_a_move(
    isolated_settings, tmp_path, destination,
):
    pair = next(p for p in PAIRS if p[0] == destination)
    _, secret, stored, _, service = pair
    restored, notices = _zip_restore(
        tmp_path, _live_fields(destination, secret, stored),
        update={destination: SAME_AFTER_NORMALIZATION[destination]},
    )

    assert restored[secret] == STORED_SECRET
    assert _note_texts(notices, service) == []


def test_zip_smtp_host_differing_in_case_is_a_move(isolated_settings, tmp_path):
    """The save compares the SMTP host as typed (ivxuv); so does the restore."""
    restored, notices = _zip_restore(
        tmp_path, _live_fields("smtp_host", "smtp_password", "mail.stored.test"),
        update={"smtp_host": "MAIL.stored.test"},
    )

    assert restored["smtp_password"] == ""
    assert len(_note_texts(notices, "SMTP")) == 1


def test_zip_redacted_destination_is_not_a_move(isolated_settings, tmp_path):
    """A placeholder destination keeps the live one, so the secret stays."""
    restored, notices = _zip_restore(
        tmp_path, _live_fields("emby_base_url", "emby_api_key", "http://emby.stored:8096"),
        update={"emby_base_url": REDACTION_SENTINEL},
    )

    assert restored["emby_base_url"] == "http://emby.stored:8096"
    assert restored["emby_api_key"] == STORED_SECRET
    assert notices == []


def test_zip_destination_cleared_to_empty_keeps_the_secret(isolated_settings, tmp_path):
    """As the save: an empty destination sends the secret nowhere."""
    restored, notices = _zip_restore(
        tmp_path, _live_fields("plex_base_url", "plex_token", "http://plex.stored:32400"),
        update={"plex_base_url": ""},
    )

    assert restored["plex_base_url"] == ""
    assert restored["plex_token"] == STORED_SECRET
    assert notices == []


def test_zip_one_move_clears_only_its_own_secret(isolated_settings, tmp_path):
    fields = _live_fields("smtp_host", "smtp_password", "mail.stored.test")
    fields["emby_api_key"] = STORED_SECRET
    restored, notices = _zip_restore(
        tmp_path, fields, update={"smtp_host": "mail.other.test"},
    )

    assert restored["smtp_password"] == ""
    assert restored["emby_api_key"] == STORED_SECRET
    assert len(_note_texts(notices, "SMTP")) == 1
    assert _note_texts(notices, "Emby") == []


# --------------------------------------------------------------------------
# YAML section restore
# --------------------------------------------------------------------------


def _yaml_restore(live_fields: dict, archived: dict):
    current = config.DispatcharrSettings(**live_fields)
    if current.dispatcharr_api_key:
        current.api_key = current.dispatcharr_api_key
    with (
        patch.object(backup_mod, "get_settings", return_value=current),
        patch.object(backup_mod, "save_settings") as save,
        patch.object(backup_mod, "clear_settings_cache"),
        patch("notification_migration.migrate_after_settings_restore"),
    ):
        result = backup_mod._restore_settings(archived)
    return save.call_args[0][0], result["warnings"]


def _yaml_export_of(live_fields: dict) -> dict:
    """The settings section a standard YAML export of the live instance carries."""
    live = config.DispatcharrSettings(**live_fields)
    with patch.object(backup_mod, "get_settings", return_value=live):
        return backup_mod._redact_credentials_deep(backup_mod._gather_settings())


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_yaml_moved_destination_with_redacted_secret_clears_it_with_a_warning(
    destination, secret, stored, moved, service,
):
    fields = _live_fields(destination, secret, stored)
    archived = {**_yaml_export_of(fields), destination: moved}
    saved, warnings = _yaml_restore(fields, archived)

    assert getattr(saved, destination) == moved
    assert getattr(saved, secret) == ""
    if secret == "dispatcharr_api_key":
        assert saved.api_key == ""
    (note,) = _note_texts(warnings, service)
    _assert_note_is_clean(note, secret)
    # The generic "kept existing value" line would now be untrue.
    assert not any(f"field: {secret} (kept existing value)" in w for w in warnings)


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_yaml_moved_destination_with_the_secret_left_out_clears_it(
    destination, secret, stored, moved, service,
):
    saved, warnings = _yaml_restore(
        _live_fields(destination, secret, stored), {destination: moved},
    )

    assert getattr(saved, secret) == ""
    assert len(_note_texts(warnings, service)) == 1


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_yaml_moved_destination_with_a_real_secret_uses_it(
    destination, secret, stored, moved, service,
):
    saved, warnings = _yaml_restore(
        _live_fields(destination, secret, stored), {destination: moved, secret: ARCHIVED_SECRET},
    )

    assert getattr(saved, destination) == moved
    assert getattr(saved, secret) == ARCHIVED_SECRET
    assert _note_texts(warnings, service) == []


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_yaml_unchanged_destination_keeps_the_secret(
    destination, secret, stored, moved, service,
):
    saved, warnings = _yaml_restore(
        _live_fields(destination, secret, stored),
        {destination: stored, secret: REDACTION_SENTINEL},
    )

    assert getattr(saved, secret) == STORED_SECRET
    assert _note_texts(warnings, service) == []


@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
def test_yaml_same_instance_round_trip_keeps_everything_without_a_note(
    destination, secret, stored, moved, service,
):
    fields = _live_fields(destination, secret, stored)
    saved, warnings = _yaml_restore(fields, _yaml_export_of(fields))

    assert getattr(saved, destination) == stored
    assert getattr(saved, secret) == STORED_SECRET
    assert [w for w in warnings if "again" in w] == []


@pytest.mark.parametrize("destination", sorted(SAME_AFTER_NORMALIZATION))
def test_yaml_base_url_equal_after_normalization_is_not_a_move(destination):
    _, secret, stored, _, service = next(p for p in PAIRS if p[0] == destination)
    saved, warnings = _yaml_restore(
        _live_fields(destination, secret, stored),
        {destination: SAME_AFTER_NORMALIZATION[destination], secret: REDACTION_SENTINEL},
    )

    assert getattr(saved, secret) == STORED_SECRET
    assert _note_texts(warnings, service) == []


# --------------------------------------------------------------------------
# DBAS ECM-settings importer
# --------------------------------------------------------------------------


def _plan_values(settings: dict) -> dict:
    """Decode a DBAS artifact carrying ``settings`` and return the plan values."""
    from dbas.restore_artifact import decode_artifact_to_plan

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", '{"schema_version": 1}')
        zf.writestr("categories/settings.yaml", yaml.dump({"settings": settings}))
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        plan = decode_artifact_to_plan(zf, manifest={"schema_version": 1})
    (record,) = plan.category(EntityType.ECM_SETTINGS).entities
    return record["values"]


async def _dbas_restore(monkeypatch, live_fields: dict, archived: dict, *, is_dry_run=False):
    from dbas.importers import ecm_settings as ecm_settings_mod

    saved: dict = {}
    current = config.DispatcharrSettings(**live_fields)
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(
        ecm_settings_mod, "save_settings", lambda s: saved.update(s.model_dump())
    )
    monkeypatch.setattr(
        "notification_migration.migrate_after_settings_restore", lambda: None
    )
    report = RestoreReport(is_dry_run=is_dry_run)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings=_plan_values(archived),
        selected=True,
        report=report,
        is_dry_run=is_dry_run,
    )
    return saved, report


def _dbas_texts(report: RestoreReport) -> list[str]:
    return list(report.notes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination,secret,stored,moved,service", NON_DISPATCHARR_PAIRS, ids=NON_DISPATCHARR_IDS,
)
async def test_dbas_moved_destination_with_redacted_secret_clears_it_with_a_note(
    monkeypatch, destination, secret, stored, moved, service,
):
    fields = _live_fields(destination, secret, stored)
    archived = {**_yaml_export_of(fields), destination: moved}
    saved, report = await _dbas_restore(monkeypatch, fields, archived)

    assert saved[destination] == moved
    assert saved[secret] == ""
    (note,) = _note_texts(_dbas_texts(report), service)
    _assert_note_is_clean(note, secret)
    # The re-entry action item names the service for this secret.
    rows = [d for d in report.credential_reentry_details if secret in d.fields]
    assert len(rows) == 1
    assert service in rows[0].label


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination,secret,stored,moved,service", NON_DISPATCHARR_PAIRS, ids=NON_DISPATCHARR_IDS,
)
async def test_dbas_moved_destination_with_the_secret_left_out_clears_it(
    monkeypatch, destination, secret, stored, moved, service,
):
    saved, report = await _dbas_restore(
        monkeypatch, _live_fields(destination, secret, stored), {destination: moved},
    )

    assert saved[secret] == ""
    assert len(_note_texts(_dbas_texts(report), service)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination,secret,stored,moved,service", NON_DISPATCHARR_PAIRS, ids=NON_DISPATCHARR_IDS,
)
async def test_dbas_dry_run_says_it_would_clear_and_writes_nothing(
    monkeypatch, destination, secret, stored, moved, service,
):
    saved, report = await _dbas_restore(
        monkeypatch, _live_fields(destination, secret, stored),
        {destination: moved, secret: REDACTION_SENTINEL}, is_dry_run=True,
    )

    assert saved == {}
    (note,) = _note_texts(_dbas_texts(report), service)
    assert "would" in note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination,secret,stored,moved,service", NON_DISPATCHARR_PAIRS, ids=NON_DISPATCHARR_IDS,
)
async def test_dbas_moved_destination_with_a_real_secret_uses_it(
    monkeypatch, destination, secret, stored, moved, service,
):
    saved, report = await _dbas_restore(
        monkeypatch, _live_fields(destination, secret, stored),
        {destination: moved, secret: ARCHIVED_SECRET},
    )

    assert saved[destination] == moved
    assert saved[secret] == ARCHIVED_SECRET
    assert _note_texts(_dbas_texts(report), service) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination,secret,stored,moved,service", NON_DISPATCHARR_PAIRS, ids=NON_DISPATCHARR_IDS,
)
async def test_dbas_unchanged_destination_keeps_the_secret(
    monkeypatch, destination, secret, stored, moved, service,
):
    saved, report = await _dbas_restore(
        monkeypatch, _live_fields(destination, secret, stored),
        {destination: stored, secret: REDACTION_SENTINEL, "stats_poll_interval": 37},
    )

    assert saved[secret] == STORED_SECRET
    assert _note_texts(_dbas_texts(report), service) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,stored,moved,service", PAIRS, ids=PAIR_IDS)
async def test_dbas_same_instance_round_trip_keeps_everything_without_a_note(
    monkeypatch, destination, secret, stored, moved, service,
):
    fields = _live_fields(destination, secret, stored)
    archived = {**_yaml_export_of(fields), "stats_poll_interval": 37}
    saved, report = await _dbas_restore(monkeypatch, fields, archived)

    assert saved[destination] == stored
    assert saved[secret] == STORED_SECRET
    assert [n for n in report.notes if "again" in n] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["password", "dispatcharr_api_key"])
async def test_dbas_never_moves_the_dispatcharr_connection(monkeypatch, secret):
    fields = _live_fields("url", secret, "http://dispatcharr.stored:9191")
    saved, report = await _dbas_restore(
        monkeypatch, fields,
        {"url": "http://dispatcharr.other:9191", secret: REDACTION_SENTINEL, "stats_poll_interval": 37},
    )

    assert saved["url"] == "http://dispatcharr.stored:9191"
    assert saved[secret] == STORED_SECRET
    assert _note_texts(_dbas_texts(report), "Dispatcharr") == []


# --------------------------------------------------------------------------
# The save and the restore decide a move the same way
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "destination,new,stored,expected",
    [
        ("smtp_host", "mail.other.test", "mail.stored.test", True),
        ("smtp_host", "MAIL.stored.test", "mail.stored.test", True),
        ("smtp_host", "mail.stored.test", "mail.stored.test", False),
        ("smtp_host", "", "mail.stored.test", False),
        ("emby_base_url", "http://emby.stored:8096/web", "http://emby.stored:8096", False),
        ("emby_base_url", "HTTP://emby.stored:8096", "http://emby.stored:8096", False),
        ("emby_base_url", "http://u@emby.stored:8096", "http://emby.stored:8096", True),
        ("url", "http://dispatcharr.stored:9191/", "http://dispatcharr.stored:9191", False),
        ("url", "not a url", "http://dispatcharr.stored:9191", True),
        ("plex_base_url", "http://plex.other:32400", "", True),
    ],
)
def test_destination_changed_matches_the_save(destination, new, stored, expected):
    from routers.settings import destination_changed

    assert destination_changed(destination, new, stored) is expected
