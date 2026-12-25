"""A restore runs the save's outbound-URL check on each base URL it would write (bead 1pqgo).

``POST /api/settings`` validates every changed, non-empty outbound base URL
(the Dispatcharr URL and the Emby, Plex and Jellyfin base URLs) through
``routers.settings._sanitize_base_url``: scheme allowlist, scheme and authority
only, then the mode-aware host policy with one DNS lookup, where a host that
does not resolve is not a denial (kgz3k, GH #754). Until this bead none of the
settings restores ran it, and the runtime clients did not re-check then, so a
backup carrying ``emby_base_url=http://169.254.169.254`` and its own key made
the poller call the metadata address. Since bead cl8z5 the Emby, Plex and
Jellyfin clients also re-check every request (see
``tests/security/test_cl8z5_media_client_outbound_pin.py``).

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

import base64
import ipaddress
import logging
import socket

import pytest
import yaml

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


def numeric_host(host):
    """The address getaddrinfo reads a numeric host as (``2852039166``,
    ``0xa9fea9fe``, ``0251.0376.0251.0376``), with no lookup; None for a name."""
    try:
        infos = socket.getaddrinfo(host, None, flags=socket.AI_NUMERICHOST, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        return None
    return [ipaddress.ip_address(info[4][0]) for info in infos]


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """No real DNS: the chokepoint's one resolver, patched (``tests.conftest.patch_ssrf_dns``)."""
    RESOLVED.clear()

    def resolve(host, port):
        RESOLVED.append(host)
        numeric = numeric_host(host)
        if numeric is not None:
            return numeric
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
    # Numeric forms of 169.254.169.254 that getaddrinfo reads without a lookup.
    ("lan_friendly", "http://2852039166"),
    ("lan_friendly", "http://0xa9fea9fe"),
    ("lan_friendly", "http://0251.0376.0251.0376"),
]
BLOCKED_IDS = [
    "metadata", "metadata-path-public", "loopback-public", "private-public",
    "dns-rebind", "dns-private-public", "scheme",
    "decimal-ip", "hex-ip", "octal-ip",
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


def _assert_refusal_note(texts, service: str, url, reason: str = "") -> None:
    (note,) = _refusal_notes(texts, service)
    if reason:
        assert reason in note
    else:
        assert "outbound policy" in note or "scheme" in note
    # The archived URL can carry userinfo; the note names the service, not the URL.
    assert str(url) not in note
    assert ARCHIVED_SECRET not in note and STORED_SECRET not in note
    # Nothing was cleared, so no "enter it again" note for this service.
    assert not [t for t in texts if service in t and "again" in t]


def _mode_notes(texts) -> list[str]:
    return [t for t in texts if "outbound policy mode" in t]


# --------------------------------------------------------------------------
# The runtime client re-checks too (bead cl8z5): the restore is not the last gate.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_emby_client_refuses_a_stored_denied_base_url():
    import respx

    from emby_client import EmbyClient, EmbyClientError

    # Any request that got through would hit respx with no route and fail the test.
    with respx.mock(assert_all_called=False) as mock:
        client = EmbyClient(base_url="http://169.254.169.254", api_key=ARCHIVED_SECRET)
        try:
            with pytest.raises(EmbyClientError, match="refused by the outbound address policy"):
                await client.get_sessions()
        finally:
            await client.close()
    assert len(mock.calls) == 0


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


# --------------------------------------------------------------------------
# Review round (B1, F2, F3)
# --------------------------------------------------------------------------

METADATA = "http://169.254.169.254:80"
BINARY = "!!binary " + base64.b64encode(METADATA.encode()).decode()


def _yaml_settings(fields: dict, overrides: str) -> dict:
    """A YAML settings section as the YAML restore parses it (safe_load)."""
    archived = _yaml_export_of(fields)
    archived.update(yaml.safe_load(overrides))
    return archived


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
def test_yaml_binary_url_is_refused_not_coerced_past_the_check(
    isolated_settings, destination, secret, service, stored,
):
    # B1: pydantic's lax str mode turns bytes into text after the check ran.
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)
    archived = _yaml_settings(
        fields, "%s: %s\n%s: %s\n" % (destination, BINARY, secret, ARCHIVED_SECRET),
    )
    assert isinstance(archived[destination], bytes)

    warnings = _yaml_restore_real(archived)

    for _ in range(2):
        live = config.get_settings()
        assert getattr(live, destination) == stored
        assert getattr(live, secret) == STORED_SECRET
        config.clear_settings_cache()
    _assert_refusal_note(warnings, service, METADATA, reason="not text")


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
@pytest.mark.parametrize("bad", ["12345", "[http://169.254.169.254]", "true"], ids=["int", "list", "bool"])
def test_yaml_non_text_url_is_refused_and_the_rest_restores(
    isolated_settings, destination, secret, service, stored, bad,
):
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)
    archived = _yaml_settings(
        fields, "%s: %s\n%s: %s\nstats_poll_interval: 37\n" % (destination, bad, secret, ARCHIVED_SECRET),
    )
    assert not isinstance(archived[destination], str)

    warnings = _yaml_restore_real(archived)

    live = config.get_settings()
    assert getattr(live, destination) == stored
    assert getattr(live, secret) == STORED_SECRET
    assert live.stats_poll_interval == 37
    _assert_refusal_note(warnings, service, bad, reason="not text")


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
async def test_dbas_binary_url_is_checked_after_the_model_converts_it(
    isolated_settings, destination, secret, service, stored,
):
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real(
        {**_yaml_export_of(fields), destination: METADATA.encode(), secret: ARCHIVED_SECRET}
    )

    live = config.get_settings()
    assert getattr(live, destination) == stored
    assert getattr(live, secret) == STORED_SECRET
    assert len(_refusal_notes(report.notes, service)) == 1


def _api_key_fields(mode: str = "lan_friendly") -> dict:
    fields = _live_fields("url", "dispatcharr_api_key", "http://dispatcharr.stored:9191")
    fields["ssrf_outbound_mode"] = mode
    return fields


ARCHIVED_LEGACY = "archived-" + "legacy-" + "value"


@pytest.mark.parametrize("path", ["zip", "yaml"])
def test_refused_dispatcharr_url_takes_neither_archived_api_key(isolated_settings, tmp_path, path):
    # F2: the url row carries the password and both API key fields.
    update = {
        "url": "http://169.254.169.254",
        "dispatcharr_api_key": ARCHIVED_SECRET,
        "api_key": ARCHIVED_LEGACY,
    }
    if path == "zip":
        restored, texts = _zip_restore(tmp_path, _api_key_fields(), update=update)
        assert restored["api_key"] == STORED_SECRET
        assert restored["dispatcharr_api_key"] == STORED_SECRET
    else:
        _store_live(_api_key_fields())
        texts = _yaml_restore_real({**_yaml_export_of(_api_key_fields()), **update})
    for _ in range(2):
        live = config.get_settings()
        assert live.url == "http://dispatcharr.stored:9191"
        assert live.dispatcharr_api_key == STORED_SECRET
        assert live.api_key in ("", STORED_SECRET)
        assert ARCHIVED_LEGACY not in (live.api_key, live.dispatcharr_api_key)
        config.clear_settings_cache()
    (note,) = _refusal_notes(texts, "Dispatcharr")
    assert "Dispatcharr API key" in note


@pytest.mark.parametrize("destination,secret,service,stored", FIELDS, ids=FIELD_IDS)
def test_yaml_refused_url_with_redacted_secret_keeps_the_stored_secret(
    isolated_settings, destination, secret, service, stored,
):
    # F2: the refusal runs before vbbhy's clear, so the secret is neither cleared nor noted.
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)

    warnings = _yaml_restore_real({**_yaml_export_of(fields), destination: METADATA})

    live = config.get_settings()
    assert getattr(live, destination) == stored
    assert getattr(live, secret) == STORED_SECRET
    _assert_refusal_note(warnings, service, METADATA)


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,secret,service,stored", DBAS_FIELDS, ids=DBAS_FIELD_IDS)
async def test_dbas_refused_url_with_redacted_secret_keeps_the_stored_secret(
    isolated_settings, destination, secret, service, stored,
):
    fields = _fields(destination, secret, stored, "lan_friendly")
    _store_live(fields)

    report = await _dbas_restore_real({**_yaml_export_of(fields), destination: METADATA})

    live = config.get_settings()
    assert getattr(live, destination) == stored
    assert getattr(live, secret) == STORED_SECRET
    _assert_refusal_note(report.notes, service, METADATA)
    # No "changed by this backup" row for the service. Matched on the row's
    # label: since bead 5z0l7 every row also carries field_labels such as
    # "Emby API key", which name the service for the archive's redacted
    # secrets whatever the URL check did.
    assert not [r for r in report.credential_reentry_details if service in r.label]


@pytest.mark.parametrize("path", PATHS)
def test_unknown_live_mode_is_read_as_the_runtime_reads_it(isolated_settings, tmp_path, path):
    # F3: get_ssrf_mode reads "PUBLIC_ONLY" (wrong case) as lan_friendly, so the
    # restore checks under lan_friendly too: a LAN address passes, metadata does not.
    fields = _fields("emby_base_url", "emby_api_key", "http://emby.stored:8096", "PUBLIC_ONLY")
    fields["plex_base_url"] = "http://plex.stored:32400"
    live, texts = _mode_restore(
        path, tmp_path, fields,
        {"emby_base_url": "http://192.168.1.50:8096", "plex_base_url": METADATA},
    )

    assert live.emby_base_url == "http://192.168.1.50:8096"
    assert live.plex_base_url == "http://plex.stored:32400"
    assert _refusal_notes(texts, "Emby") == []
    assert len(_refusal_notes(texts, "Plex")) == 1
    assert _mode_notes(texts) == []
