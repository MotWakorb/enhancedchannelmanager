"""A restore runs the save's outbound-URL check on each base URL it would write (bead 1pqgo).

``POST /api/settings`` validates every changed, non-empty outbound base URL
(the Dispatcharr URL and the Emby, Plex and Jellyfin base URLs) through
``routers.settings._sanitize_base_url``: scheme allowlist, scheme and authority
only, then the mode-aware host policy with one DNS lookup, where a host that
does not resolve is not a denial (kgz3k, GH #754). Until this bead none of the
settings restores ran it, and the runtime clients do not re-check, so a backup
carrying ``emby_base_url=http://169.254.169.254`` and its own key made the
poller call the metadata address.

A restore warns and keeps going, as vbbhy's does:

* an archived URL the check refuses is not stored; the current one is kept,
  any secret the archive brought for that service is not taken, and the
  path's report channel says so, naming the service and the reason;
* an archived URL the check accepts is stored as the save stores it;
* a same-instance round trip changes nothing and says nothing.

``ssrf_outbound_mode``: a restore may tighten the mode, never loosen it, and
the URLs are checked against the mode in effect after the restore.

Three paths: the legacy ZIP restore (response ``notices``), the YAML section
restore (``warnings``) and the DBAS ECM-settings importer (``report.notes``).
The DBAS importer never writes the Dispatcharr URL. DNS never leaves the test:
the resolver is patched as the kgz3k and Save tests patch it.
"""
from __future__ import annotations

import ipaddress
import logging
import socket

import pytest

import config
from credential_sentinel import REDACTION_SENTINEL
from routers import backup as backup_mod
from security import ssrf
from tests.routers.test_vbbhy_restore_secret_destination import (
    ARCHIVED_SECRET,
    STORED_SECRET,
    _dbas_restore_real,
    _live_fields,
    _store_live,
    _yaml_export_of,
    _yaml_restore_real,
    _zip_restore,
    isolated_settings,  # noqa: F401 - fixture
)

# Hostnames the patched resolver knows; any other name does not resolve.
DNS = {
    "rebind.evil.test": ["93.184.216.34", "169.254.169.254"],
    "lan.evil.test": ["192.168.1.9"],
    "media.public.test": ["93.184.216.34"],
}
RESOLVED: list[str] = []


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """No real DNS: the chokepoint's one resolver, patched (``tests.conftest.patch_ssrf_dns``)."""
    RESOLVED.clear()

    def resolve(host, port):
        RESOLVED.append(host)
        if host not in DNS:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [ipaddress.ip_address(ip) for ip in DNS[host]]

    monkeypatch.setattr(ssrf, "_resolve", resolve)


# (destination, secret, service word, stored destination)
FIELDS = [
    ("emby_base_url", "emby_api_key", "Emby", "http://emby.stored:8096"),
    ("plex_base_url", "plex_token", "Plex", "http://plex.stored:32400"),
    ("jellyfin_base_url", "jellyfin_api_key", "Jellyfin", "http://jellyfin.stored:8096"),
    ("url", "password", "Dispatcharr", "http://dispatcharr.stored:9191"),
]
FIELD_IDS = [f[0] for f in FIELDS]
DBAS_FIELDS = [f for f in FIELDS if f[0] != "url"]
DBAS_FIELD_IDS = [f[0] for f in DBAS_FIELDS]

# (live mode, archived URL): refused by the save under that mode.
BLOCKED = [
    ("lan_friendly", "http://169.254.169.254"),
    ("public_only", "http://169.254.169.254/latest/meta-data"),
    ("public_only", "http://127.0.0.1:8096"),
    ("public_only", "http://10.1.2.3:8096"),
    ("lan_friendly", "http://rebind.evil.test:8096"),
    ("public_only", "http://lan.evil.test:8096"),
    ("lan_friendly", "file:///etc/passwd"),
]
BLOCKED_IDS = [
    "metadata", "metadata-path-public", "loopback-public", "private-public",
    "dns-rebind", "dns-private-public", "scheme",
]

# (live mode, archived URL, what is stored): accepted by the save.
ALLOWED = [
    ("lan_friendly", "http://192.168.1.50:8096", "http://192.168.1.50:8096"),
    ("lan_friendly", "http://127.0.0.1:8096", "http://127.0.0.1:8096"),
    ("public_only", "http://media.public.test:8096", "http://media.public.test:8096"),
    # The save stores scheme and authority only.
    ("public_only", "https://media.public.test/web/index.html?x=1", "https://media.public.test"),
    # Fail-open on a host that does not resolve, exactly as the save.
    ("public_only", "http://offline.test:8096", "http://offline.test:8096"),
]
ALLOWED_IDS = ["private-lan", "loopback-lan", "public-dns", "path-stripped", "unresolvable"]


def _fields(destination, secret, stored, mode) -> dict:
    fields = _live_fields(destination, secret, stored)
    fields["ssrf_outbound_mode"] = mode
    return fields


def _refusal_notes(texts, service: str) -> list[str]:
    return [t for t in texts if service in t and "not restored" in t]


def _assert_refusal_note(texts, service: str, url: str) -> None:
    (note,) = _refusal_notes(texts, service)
    assert "outbound policy" in note or "scheme" in note
    # The archived URL can carry userinfo; the note names the service, not the URL.
    assert url not in note
    assert ARCHIVED_SECRET not in note and STORED_SECRET not in note
    # Nothing was cleared, so no "enter it again" note for this service.
    assert not [t for t in texts if service in t and "again" in t]


def _mode_notes(texts) -> list[str]:
    return [t for t in texts if "outbound policy mode" in t]


# --------------------------------------------------------------------------
# The runtime client does not re-check: the restore is the last gate.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_emby_client_calls_whatever_base_url_is_stored():
    import respx

    from emby_client import EmbyClient

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("http://169.254.169.254/Sessions").respond(200, json=[])
        client = EmbyClient(base_url="http://169.254.169.254", api_key=ARCHIVED_SECRET)
        try:
            await client.get_sessions()
        finally:
            await client.close()
    assert route.called


# --------------------------------------------------------------------------
# Legacy ZIP restore
# --------------------------------------------------------------------------


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
@pytest.mark.parametrize("mode,url", BLOCKED, ids=BLOCKED_IDS)
def test_zip_refused_url_is_not_stored_and_the_archived_secret_is_dropped(
    isolated_settings, tmp_path, destination, secret, service, stored, mode, url,
):
    restored, notices = _zip_restore(
        tmp_path, _fields(destination, secret, stored, mode),
        update={destination: url, secret: ARCHIVED_SECRET},
    )

    assert restored[destination] == stored
    assert restored[secret] == STORED_SECRET
    assert config.get_settings().model_dump()[destination] == stored
    _assert_refusal_note(notices, service, url)


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
def test_zip_refused_url_with_redacted_secret_keeps_the_stored_secret(
    isolated_settings, tmp_path, destination, secret, service, stored,
):
    url = "http://169.254.169.254"
    restored, notices = _zip_restore(
        tmp_path, _fields(destination, secret, stored, "lan_friendly"), update={destination: url},
    )

    assert restored[destination] == stored
    assert restored[secret] == STORED_SECRET
    _assert_refusal_note(notices, service, url)


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
@pytest.mark.parametrize("mode,url,expected", ALLOWED, ids=ALLOWED_IDS)
def test_zip_allowed_url_is_stored(
    isolated_settings, tmp_path, destination, secret, service, stored, mode, url, expected,
):
    restored, notices = _zip_restore(
        tmp_path, _fields(destination, secret, stored, mode),
        update={destination: url, secret: ARCHIVED_SECRET},
    )

    assert restored[destination] == expected
    assert restored[secret] == ARCHIVED_SECRET
    assert _refusal_notes(notices, service) == []


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
def test_zip_same_instance_round_trip_is_unchanged_without_a_note(
    isolated_settings, tmp_path, destination, secret, service, stored,
):
    fields = _fields(destination, secret, "http://192.168.1.50:8096", "public_only")
    restored, notices = _zip_restore(tmp_path, fields, update={})

    assert restored[destination] == "http://192.168.1.50:8096"
    assert restored[secret] == STORED_SECRET
    assert restored["ssrf_outbound_mode"] == "public_only"
    assert _refusal_notes(notices, service) == []
    assert _mode_notes(notices) == []


# --------------------------------------------------------------------------
# YAML section restore
# --------------------------------------------------------------------------


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
@pytest.mark.parametrize("mode,url", BLOCKED, ids=BLOCKED_IDS)
def test_yaml_refused_url_is_not_stored_and_the_archived_secret_is_dropped(
    isolated_settings, destination, secret, service, stored, mode, url,
):
    fields = _fields(destination, secret, stored, mode)
    _store_live(fields)

    warnings = _yaml_restore_real(
        {**_yaml_export_of(fields), destination: url, secret: ARCHIVED_SECRET}
    )

    for _ in range(2):
        live = config.get_settings()
        assert getattr(live, destination) == stored
        assert getattr(live, secret) == STORED_SECRET
        config.clear_settings_cache()
    _assert_refusal_note(warnings, service, url)


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
@pytest.mark.parametrize("mode,url,expected", ALLOWED, ids=ALLOWED_IDS)
def test_yaml_allowed_url_is_stored(
    isolated_settings, destination, secret, service, stored, mode, url, expected,
):
    fields = _fields(destination, secret, stored, mode)
    _store_live(fields)

    warnings = _yaml_restore_real(
        {**_yaml_export_of(fields), destination: url, secret: ARCHIVED_SECRET}
    )

    live = config.get_settings()
    assert getattr(live, destination) == expected
    assert getattr(live, secret) == ARCHIVED_SECRET
    assert _refusal_notes(warnings, service) == []


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
def test_yaml_same_instance_round_trip_is_unchanged_without_a_note(
    isolated_settings, destination, secret, service, stored,
):
    fields = _fields(destination, secret, "http://192.168.1.50:8096", "public_only")
    _store_live(fields)

    warnings = _yaml_restore_real(_yaml_export_of(fields))

    live = config.get_settings()
    assert getattr(live, destination) == "http://192.168.1.50:8096"
    assert getattr(live, secret) == STORED_SECRET
    assert _refusal_notes(warnings, service) == []
    assert _mode_notes(warnings) == []


# --------------------------------------------------------------------------
# DBAS ECM-settings importer
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
@pytest.mark.parametrize("mode,url", BLOCKED, ids=BLOCKED_IDS)
async def test_dbas_refused_url_is_not_stored_and_the_archived_secret_is_dropped(
    isolated_settings, destination, secret, service, stored, mode, url,
):
    fields = _fields(destination, secret, stored, mode)
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), destination: url, secret: ARCHIVED_SECRET,
         "stats_poll_interval": 37}
    )

    for _ in range(2):
        live = config.get_settings()
        assert getattr(live, destination) == stored
        assert getattr(live, secret) == STORED_SECRET
        assert live.stats_poll_interval == 37  # the rest of the category restores
        config.clear_settings_cache()
    _assert_refusal_note(report.notes, service, url)
    assert not [r for r in report.credential_reentry_details if service in str(r)]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
async def test_dbas_dry_run_says_it_would_not_restore_and_writes_nothing(
    isolated_settings, destination, secret, service, stored,
):
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)
    url = "http://169.254.169.254"

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), destination: url, secret: ARCHIVED_SECRET}, is_dry_run=True,
    )

    live = config.get_settings()
    assert getattr(live, destination) == stored
    assert getattr(live, secret) == STORED_SECRET
    notes = [n for n in report.notes if service in n and "would not be restored" in n]
    assert len(notes) == 1
    assert url not in notes[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
@pytest.mark.parametrize("mode,url,expected", ALLOWED, ids=ALLOWED_IDS)
async def test_dbas_allowed_url_is_stored(
    isolated_settings, destination, secret, service, stored, mode, url, expected,
):
    fields = _fields(destination, secret, stored, mode)
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), destination: url, secret: ARCHIVED_SECRET}
    )

    live = config.get_settings()
    assert getattr(live, destination) == expected
    assert getattr(live, secret) == ARCHIVED_SECRET
    assert _refusal_notes(report.notes, service) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
async def test_dbas_same_instance_round_trip_is_unchanged_without_a_note(
    isolated_settings, destination, secret, service, stored,
):
    fields = _fields(destination, secret, "http://192.168.1.50:8096", "public_only")
    _store_live(fields)

    report = await _dbas_restore_real(_yaml_export_of(fields))

    live = config.get_settings()
    assert getattr(live, destination) == "http://192.168.1.50:8096"
    assert getattr(live, secret) == STORED_SECRET
    assert _refusal_notes(report.notes, service) == []
    assert _mode_notes(report.notes) == []


@pytest.mark.asyncio
async def test_dbas_still_never_writes_the_dispatcharr_url(isolated_settings):
    fields = _fields("url", "password", "http://dispatcharr.stored:9191", "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), "url": "http://169.254.169.254"}
    )

    assert config.get_settings().url == "http://dispatcharr.stored:9191"
    assert _refusal_notes(report.notes, "Dispatcharr") == []


# --------------------------------------------------------------------------
# ssrf_outbound_mode: tighten, never loosen; check under the resulting mode
# --------------------------------------------------------------------------


def _mode_restore(path: str, tmp_path, fields: dict, update: dict):
    """Restore ``update`` through ``path``; returns (live settings, texts)."""
    import asyncio

    if path == "zip":
        _, texts = _zip_restore(tmp_path, fields, update=update)
    else:
        _store_live(fields)
        archived = {**_yaml_export_of(fields), **update}
        if path == "yaml":
            texts = _yaml_restore_real(archived)
        else:
            texts = list(asyncio.run(_dbas_restore_real(archived)).notes)
    config.clear_settings_cache()
    return config.get_settings(), texts


PATHS = ["zip", "yaml", "dbas"]


@pytest.mark.parametrize("path", PATHS)
def test_restore_never_loosens_the_outbound_mode(isolated_settings, tmp_path, path):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "public_only")
    live, texts = _mode_restore(
        path, tmp_path, fields,
        {"ssrf_outbound_mode": "lan_friendly", "emby_base_url": "http://127.0.0.1:8096"},
    )

    assert live.ssrf_outbound_mode == "public_only"
    (note,) = _mode_notes(texts)
    assert "Settings" in note
    # The URL is checked under the mode the restore leaves, not the archived one.
    assert live.emby_base_url == "http://emby.stored:8096"
    assert len(_refusal_notes(texts, "Emby")) == 1


@pytest.mark.parametrize("path", PATHS)
def test_restore_may_tighten_the_outbound_mode_and_checks_under_it(isolated_settings, tmp_path, path):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "lan_friendly")
    live, texts = _mode_restore(
        path, tmp_path, fields,
        {"ssrf_outbound_mode": "public_only", "emby_base_url": "http://192.168.1.50:8096"},
    )

    assert live.ssrf_outbound_mode == "public_only"
    assert _mode_notes(texts) == []
    assert live.emby_base_url == "http://emby.stored:8096"
    assert len(_refusal_notes(texts, "Emby")) == 1


@pytest.mark.parametrize("path,archived_mode", [
    *((path, mode) for path in PATHS for mode in ("wide_open", "")),
    # A ZIP whose settings.json the model refuses is refused whole, before this.
    ("yaml", 7), ("dbas", 7),
])
def test_restore_keeps_the_live_mode_for_an_unknown_archived_mode(
    isolated_settings, tmp_path, path, archived_mode,
):
    # get_ssrf_mode reads an unknown value as lan_friendly, so it would loosen.
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "public_only")
    live, texts = _mode_restore(path, tmp_path, fields, {"ssrf_outbound_mode": archived_mode})

    assert live.ssrf_outbound_mode == "public_only"
    assert len(_mode_notes(texts)) == 1


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("mode", ["lan_friendly", "public_only"])
def test_restore_of_the_same_mode_says_nothing(isolated_settings, tmp_path, path, mode):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", mode)
    live, texts = _mode_restore(path, tmp_path, fields, {"ssrf_outbound_mode": mode})

    assert live.ssrf_outbound_mode == mode
    assert _mode_notes(texts) == []


# --------------------------------------------------------------------------
# DNS behaves as on Save, and logs carry counts only
# --------------------------------------------------------------------------


def test_restore_resolves_through_the_patched_chokepoint_resolver(isolated_settings):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "lan_friendly")
    _store_live(fields)
    _yaml_restore_real({"emby_base_url": "http://rebind.evil.test:8096"})
    assert RESOLVED == ["rebind.evil.test"]
    assert config.get_settings().emby_base_url == "http://emby.stored:8096"


def test_restore_logs_counts_not_names_or_urls(isolated_settings, tmp_path, caplog):
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "public_only")
    _store_live(fields)
    url = "http://user:pw@127.0.0.1:8096"
    with caplog.at_level(logging.INFO):
        _yaml_restore_real(
            {"emby_base_url": url, "plex_base_url": url, "ssrf_outbound_mode": "lan_friendly"}
        )
    lines = [r.getMessage() for r in caplog.records if r.name == backup_mod.logger.name]
    outbound = [line for line in lines if "outbound" in line.lower()]
    assert outbound, lines
    for line in outbound:
        for word in ("Emby", "Plex", "emby_base_url", "plex_base_url", "user:pw", "127.0.0.1"):
            assert word not in line, line
