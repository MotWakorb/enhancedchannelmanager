"""A restore that refuses a server address keeps the whole live login for it (bead 38uza).

Bead 1pqgo made every settings restore run the save's outbound check on each
archived server address, and keep the live address and the live secrets when
the check refuses it. It did not keep the login name that goes with them: a
refused Dispatcharr URL still took the archive's ``username`` (and
``auth_method``), and a refused SMTP host the archive's ``smtp_user``, so the
restore paired the backup's identity with the live host.

Now a refused address keeps the live address, secrets and login together, on
the legacy ZIP restore, the YAML section restore and the DBAS ECM-settings
importer, and the operator note says the login was kept.

Separately, the DBAS importer reported every setting it held back for a refused
address with ``already_exists_identical``, which is untrue: the archive's
value differed. Those rows now carry ``SkipReason.SERVER_ADDRESS_REFUSED``.
The same importer also wrote a refused SMTP host while its note said the
current one was kept; that is covered here too.
"""
from __future__ import annotations

import asyncio

import pytest

import config
from dbas.restore_contracts import EntityType, SkipReason
from tests.routers.test_1pqgo_restore_outbound_url_check import (  # noqa: F401 - fixture
    _fields,
    fake_dns,
)
from tests.routers.test_vbbhy_restore_secret_destination import (  # noqa: F401 - fixture
    ARCHIVED_SECRET,
    STORED_SECRET,
    _dbas_restore_real,
    _store_live,
    _yaml_export_of,
    _yaml_restore_real,
    _zip_restore,
    isolated_settings,
)

REFUSED_URL = "http://169.254.169.254"
REFUSED_HOST = "169.254.169.254"
ARCHIVED_USER = "archived-login"
LIVE_USER = "admin"
LIVE_SMTP_USER = "live-mailer"


def _restore(path: str, tmp_path, fields: dict, update: dict):
    """Restore a standard backup of ``fields`` with ``update`` through the ZIP or
    YAML path. Returns (live settings after the restore, operator texts)."""
    if path == "zip":
        _, texts = _zip_restore(tmp_path, fields, update=update)
    else:
        _store_live(fields)
        texts = _yaml_restore_real({**_yaml_export_of(fields), **update})
    config.clear_settings_cache()
    return config.get_settings(), texts


def _refusal_note(texts, service: str) -> str:
    (note,) = [t for t in texts if service in t and "not restored" in t]
    return note


LEGACY_PATHS = ["zip", "yaml"]


# --------------------------------------------------------------------------
# Legacy ZIP and YAML restores: the Dispatcharr login stays with the live URL
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_refused_dispatcharr_url_keeps_the_live_username_and_auth_method(
    isolated_settings, tmp_path, path,
):
    fields = _fields("url", "password", "http://dispatcharr.stored:9191", "lan_friendly")
    live, texts = _restore(path, tmp_path, fields, {
        "url": REFUSED_URL,
        "username": ARCHIVED_USER,
        "auth_method": "api_key",
        "password": ARCHIVED_SECRET,
    })

    assert live.url == "http://dispatcharr.stored:9191"
    assert live.username == LIVE_USER
    assert live.auth_method == "password"
    assert live.password == STORED_SECRET
    note = _refusal_note(texts, "Dispatcharr URL")
    assert "Dispatcharr username" in note
    assert "Dispatcharr authentication method" in note
    # Names the settings, never the backup's values (1pqgo's tests cover the URL).
    assert ARCHIVED_USER not in note


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_refused_dispatcharr_url_with_the_same_username_does_not_mention_it(
    isolated_settings, tmp_path, path,
):
    fields = _fields("url", "password", "http://dispatcharr.stored:9191", "lan_friendly")
    live, texts = _restore(path, tmp_path, fields, {"url": REFUSED_URL})

    assert live.username == LIVE_USER
    note = _refusal_note(texts, "Dispatcharr URL")
    assert "username" not in note


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_accepted_dispatcharr_url_takes_the_archived_username(isolated_settings, tmp_path, path):
    fields = _fields("url", "password", "http://dispatcharr.stored:9191", "lan_friendly")
    live, texts = _restore(path, tmp_path, fields, {
        "url": "http://192.168.1.50:9191",
        "username": ARCHIVED_USER,
        "password": ARCHIVED_SECRET,
    })

    assert live.url == "http://192.168.1.50:9191"
    assert live.username == ARCHIVED_USER
    assert live.password == ARCHIVED_SECRET
    assert not [t for t in texts if "not restored" in t]


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_refused_smtp_host_keeps_the_live_smtp_username(isolated_settings, tmp_path, path):
    fields = _fields("smtp_host", "smtp_password", "mail.stored.test", "lan_friendly")
    fields["smtp_user"] = LIVE_SMTP_USER
    live, texts = _restore(path, tmp_path, fields, {
        "smtp_host": REFUSED_HOST,
        "smtp_user": ARCHIVED_USER,
        "smtp_password": ARCHIVED_SECRET,
    })

    assert live.smtp_host == "mail.stored.test"
    assert live.smtp_user == LIVE_SMTP_USER
    assert live.smtp_password == STORED_SECRET
    assert "SMTP username" in _refusal_note(texts, "SMTP host")


# --------------------------------------------------------------------------
# DBAS ECM-settings importer
# --------------------------------------------------------------------------


def _skips(report, *, labels=None) -> list[tuple[SkipReason, str]]:
    cat = report.category(EntityType.ECM_SETTINGS)
    return [
        (d.reason, d.label) for d in cat.skip_details if labels is None or d.label in labels
    ]


EMBY_LABELS = {"Emby base URL", "Emby API key"}
SMTP_LABELS = {"SMTP host", "SMTP password", "SMTP username"}


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dry_run", [False, True], ids=["apply", "dry-run"])
async def test_dbas_rows_held_for_a_refused_url_carry_their_own_skip_reason(
    isolated_settings, is_dry_run,
):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), "emby_base_url": REFUSED_URL, "emby_api_key": ARCHIVED_SECRET},
        is_dry_run=is_dry_run,
    )

    assert sorted(_skips(report, labels=EMBY_LABELS)) == sorted([
        (SkipReason.SERVER_ADDRESS_REFUSED, "Emby base URL"),
        (SkipReason.SERVER_ADDRESS_REFUSED, "Emby API key"),
    ])
    live = config.get_settings()
    assert live.emby_base_url == "http://emby.stored:8096"
    assert live.emby_api_key == STORED_SECRET
    cat = report.category(EntityType.ECM_SETTINGS)
    assert len(cat.skip_details) == (cat.would_skip if is_dry_run else cat.skipped)


@pytest.mark.asyncio
async def test_dbas_refused_url_with_unchanged_secret_reports_only_the_url_as_refused(
    isolated_settings,
):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), "emby_base_url": REFUSED_URL, "emby_api_key": STORED_SECRET},
    )

    assert sorted(_skips(report, labels=EMBY_LABELS)) == sorted([
        (SkipReason.SERVER_ADDRESS_REFUSED, "Emby base URL"),
        (SkipReason.ALREADY_EXISTS_IDENTICAL, "Emby API key"),
    ])


@pytest.mark.asyncio
async def test_dbas_accepted_url_has_no_refused_rows(isolated_settings):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), "emby_base_url": "http://192.168.1.50:8096",
         "emby_api_key": ARCHIVED_SECRET},
    )

    assert not [r for r, _ in _skips(report) if r == SkipReason.SERVER_ADDRESS_REFUSED]
    assert config.get_settings().emby_base_url == "http://192.168.1.50:8096"


@pytest.mark.asyncio
async def test_dbas_refused_smtp_host_is_not_written_and_keeps_the_live_login(isolated_settings):
    fields = _fields("smtp_host", "smtp_password", "mail.stored.test", "lan_friendly")
    fields["smtp_user"] = LIVE_SMTP_USER
    _store_live(fields)

    report = await _dbas_restore_real({
        **_yaml_export_of(fields),
        "smtp_host": REFUSED_HOST,
        "smtp_user": ARCHIVED_USER,
        "smtp_password": ARCHIVED_SECRET,
        "stats_poll_interval": 37,
    })

    for _ in range(2):
        live = config.get_settings()
        assert live.smtp_host == "mail.stored.test"
        assert live.smtp_user == LIVE_SMTP_USER
        assert live.smtp_password == STORED_SECRET
        assert live.stats_poll_interval == 37  # the rest of the category restores
        config.clear_settings_cache()
    assert sorted(_skips(report, labels=SMTP_LABELS)) == sorted([
        (SkipReason.SERVER_ADDRESS_REFUSED, "SMTP host"),
        (SkipReason.SERVER_ADDRESS_REFUSED, "SMTP password"),
        (SkipReason.SERVER_ADDRESS_REFUSED, "SMTP username"),
    ])
    assert "SMTP username" in _refusal_note(report.notes, "SMTP host")


def test_dbas_still_never_writes_the_dispatcharr_connection(isolated_settings):
    fields = _fields("url", "password", "http://dispatcharr.stored:9191", "lan_friendly")
    _store_live(fields)

    report = asyncio.run(_dbas_restore_real(
        {**_yaml_export_of(fields), "url": REFUSED_URL, "username": ARCHIVED_USER},
    ))

    live = config.get_settings()
    assert live.url == "http://dispatcharr.stored:9191"
    assert live.username == LIVE_USER
    reasons = dict((label, reason) for reason, label in _skips(report))
    assert reasons["Dispatcharr URL"] == SkipReason.EXCLUDED_BY_OPERATOR
    assert reasons["Dispatcharr username"] == SkipReason.EXCLUDED_BY_OPERATOR
