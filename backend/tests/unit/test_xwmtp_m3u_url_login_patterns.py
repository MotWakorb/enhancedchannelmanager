"""A plain M3U account's login in its server URL is its known login too (bead xwmtp).

vo5br takes an M3U account's own ``username`` and ``password`` out of its
profiles' search and replace patterns in a standard backup. A plain (non-XC)
account usually has neither field: its login rides in the playlist URL
(``get.php?username=…&password=…``, ``?u=…&p=…``, userinfo, or an Xtream Codes
path pair). Those values stayed in the patterns as typed.

The login is read from ``server_url`` by the rule an admin's read masks it
with (5ke10: :func:`obfuscate.redact_url_credentials` with the ``u``/``p``
pair), and fills the username or password slot when the account's own field is
empty. The same placeholders and the same 4-character floor apply. A known URL
value that has no slot (a second secret such as a ``token``, or a URL value
that differs from the account's own field) cannot be put back from a
placeholder, so a pattern that holds one is withheld whole.

The restore fills placeholders from the backup's own login, now including the
``server_url`` it carries, and never sends a placeholder.

Layers: pure helper (extraction, redaction, inverse), backup artifact build
(real gatherer and redactor, mocked Dispatcharr client), and the three
restore consumers (DBAS importer, profile plan, legacy YAML restore). Every
credential is synthetic.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote, quote_plus, urlencode

import pytest
import yaml

import m3u_pattern_credentials as mpc
from credential_sentinel import REDACTION_SENTINEL
from dbas.importers.m3u_accounts import import_m3u_accounts
from dbas.m3u_account_profiles import (
    IDENTITY_REPLACE_PATTERN,
    IDENTITY_SEARCH_PATTERN,
    plan_account_profiles,
)
from dbas.restore_contracts import IdRemapTable, RestoreReport, RollbackLedger
from routers import backup as backup_mod
from routers.backup import build_backup_artifact, build_yaml_export
from services.m3u_account_read import shown_server_url

# Synthetic. Regex metacharacters and URL-reserved characters on purpose.
URL_USER = "zzxwmtp-user"
URL_PASSWORD = "zz.xwmtp+Pw$(3)"
HOST = "http://provider.example.test:8080"
SERVER_URL = "%s/get.php?%s" % (HOST, urlencode(
    {"username": URL_USER, "password": URL_PASSWORD, "type": "m3u_plus"}))
ALT = "zz-alt-xwmtp-login"
# A stream-URL pattern holding the login as the playlist's query does.
SEARCH = r"^(.*)username=%s&password=%s(.*)$" % (
    re.escape(URL_USER), re.escape(quote_plus(URL_PASSWORD)))
REPLACE = "$1username=%s&password=%s$2" % (ALT, ALT)
RAW_SEARCH = "/%s/%s/" % (URL_USER, URL_PASSWORD)


def _login_forms():
    forms = set()
    for value in (URL_USER, URL_PASSWORD):
        for text in (value, quote(value, safe=""), quote_plus(value)):
            forms.add(text)
            forms.add(re.escape(text))
    return forms


# --- reading the login out of server_url --------------------------------------


@pytest.mark.parametrize(("url", "expected"), [
    pytest.param(SERVER_URL, ((URL_USER,), (URL_PASSWORD,)), id="named-query"),
    pytest.param("%s/pl.m3u?u=%s&p=%s" % (HOST, URL_USER, quote(URL_PASSWORD, safe="")),
                 ((URL_USER,), (URL_PASSWORD,)), id="short-pair"),
    pytest.param("http://%s:%s@provider.example.test/pl.m3u" % (
        URL_USER, quote(URL_PASSWORD, safe="")),
        ((URL_USER,), (URL_PASSWORD,)), id="userinfo"),
    pytest.param("http://%s:%s%%40provider.example.test/pl.m3u" % (URL_USER, "zzxwmtp-enc"),
                 ((URL_USER,), ("zzxwmtp-enc",)), id="encoded-userinfo-delimiter"),
    pytest.param("%s/live/%s/%s/1234.ts" % (HOST, URL_USER, quote(URL_PASSWORD, safe="")),
                 ((URL_USER,), (URL_PASSWORD,)), id="xc-path-pair"),
    pytest.param("%s/pl.m3u?pwd=zzxwmtp-pwd&token=zzxwmtp-token" % HOST,
                 ((), ("zzxwmtp-pwd", "zzxwmtp-token")), id="secrets-only"),
    pytest.param("%s/get.php?type=m3u_plus&output=ts" % HOST, ((), ()), id="no-login"),
    pytest.param(REDACTION_SENTINEL, ((), ()), id="sentinel"),
    pytest.param(None, ((), ()), id="none"),
    pytest.param("", ((), ()), id="empty"),
])
def test_server_url_login_reads_what_an_admin_read_masks(url, expected):
    assert mpc.server_url_login(url) == expected


def test_every_value_read_is_one_the_admin_read_does_not_show():
    """The extraction is the mask's own rule: nothing it returns is shown."""
    for url in (
        SERVER_URL,
        "%s/pl.m3u?u=%s&p=%s" % (HOST, URL_USER, URL_PASSWORD),
        "%s/live/%s/%s/1234.ts" % (HOST, URL_USER, URL_PASSWORD),
    ):
        users, secrets = mpc.server_url_login(url)
        shown = shown_server_url(url)
        for value in users + secrets:
            assert value not in shown
            assert quote_plus(value) not in shown


# --- the backup side ----------------------------------------------------------


def _std_account(**overrides):
    account = {
        "id": 3, "name": "Plain provider", "account_type": "STD",
        "server_url": SERVER_URL, "username": None, "password": None,
        "profiles": [
            {"id": 30, "name": "Plain provider Default", "is_default": True,
             "search_pattern": IDENTITY_SEARCH_PATTERN,
             "replace_pattern": IDENTITY_REPLACE_PATTERN},
            {"id": 31, "name": "Second login", "is_default": False,
             "search_pattern": SEARCH, "replace_pattern": REPLACE},
            {"id": 32, "name": "Raw login", "is_default": False,
             "search_pattern": RAW_SEARCH, "replace_pattern": "/zz-other/zz-other-pw/"},
        ],
    }
    account.update(overrides)
    return account


def test_the_url_login_in_a_pattern_becomes_the_same_placeholders():
    redacted = mpc.redact_account_profile_patterns(_std_account())
    _, second, third = redacted["profiles"]
    text = json.dumps([second, third])
    for form in _login_forms():
        assert form not in text
    assert mpc.USERNAME_PLACEHOLDER in third["search_pattern"]
    assert mpc.PASSWORD_PLACEHOLDER in third["search_pattern"]
    assert mpc.pattern_has_placeholder(second["search_pattern"])
    # The alternate login is not the account's: the accepted residual.
    assert second["replace_pattern"] == REPLACE


def test_the_url_login_restores_to_the_exact_original_text():
    redacted = mpc.redact_account_profile_patterns(_std_account())
    username, password = mpc.account_login(None, None, SERVER_URL)
    _, second, third = redacted["profiles"]
    assert mpc.restore_pattern_credentials(second["search_pattern"], username, password) == SEARCH
    assert mpc.restore_pattern_credentials(third["search_pattern"], username, password) == RAW_SEARCH


def test_a_url_value_shorter_than_the_floor_is_left_alone():
    url = "%s/pl.m3u?u=abc&p=xyz" % HOST
    account = _std_account(server_url=url, profiles=[
        {"id": 1, "name": "Short", "search_pattern": "u=abc&p=xyz", "replace_pattern": "$1"},
    ])
    assert mpc.redact_account_profile_patterns(account)["profiles"][0]["search_pattern"] == (
        "u=abc&p=xyz")


def test_the_accounts_own_fields_win_over_the_url():
    """An XC account's own username/password keep their slots, as in vo5br."""
    assert mpc.account_login("zz-field-user", "zz-field-pw", SERVER_URL) == (
        "zz-field-user", "zz-field-pw")
    assert mpc.account_login(None, "zz-field-pw", SERVER_URL) == (URL_USER, "zz-field-pw")
    assert mpc.account_login(REDACTION_SENTINEL, "", SERVER_URL) == (URL_USER, URL_PASSWORD)


def test_a_url_value_that_differs_from_the_accounts_field_withholds_the_pattern():
    """It has no placeholder of its own, so the pattern cannot ship in clear."""
    account = _std_account(username="zz-field-user", password="zz-field-pw", profiles=[
        {"id": 1, "name": "Url login", "search_pattern": RAW_SEARCH, "replace_pattern": "$1"},
        {"id": 2, "name": "Field login", "search_pattern": "/zz-field-user/zz-field-pw/",
         "replace_pattern": "$1"},
    ])
    url_login, field_login = mpc.redact_account_profile_patterns(account)["profiles"]
    assert url_login["search_pattern"] == mpc.PATTERN_WITHHELD
    assert url_login["replace_pattern"] == "$1"
    assert field_login["search_pattern"] == "/%s/%s/" % (
        mpc.USERNAME_PLACEHOLDER, mpc.PASSWORD_PLACEHOLDER)


def test_a_second_url_secret_in_a_pattern_withholds_it():
    url = "%s/pl.m3u?password=zzxwmtp-pwd&token=zzxwmtp-token" % HOST
    account = _std_account(server_url=url, profiles=[
        {"id": 1, "name": "Token", "search_pattern": "^(.*)$",
         "replace_pattern": "$1&token=zzxwmtp-token"},
        {"id": 2, "name": "Password", "search_pattern": "password=zzxwmtp-pwd",
         "replace_pattern": "password=zz-other"},
    ])
    token, password = mpc.redact_account_profile_patterns(account)["profiles"]
    assert token["replace_pattern"] == mpc.PATTERN_WITHHELD
    assert token["search_pattern"] == "^(.*)$"
    assert password["search_pattern"] == "password=%s" % mpc.PASSWORD_PLACEHOLDER


def test_a_url_without_a_login_changes_nothing():
    account = _std_account(server_url="%s/get.php?type=m3u_plus" % HOST)
    assert mpc.redact_account_profile_patterns(account) == account


def test_redaction_logs_nothing(caplog):
    caplog.set_level(logging.DEBUG)
    mpc.redact_account_profile_patterns(_std_account())
    mpc.account_login(None, None, SERVER_URL)
    for record in caplog.records:
        message = record.getMessage()
        for form in _login_forms():
            assert form not in message


# --- the standard artifact ------------------------------------------------------


def _client(accounts):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=accounts)
    for name in ("get_epg_sources", "get_channel_groups", "get_channel_profiles",
                 "get_stream_profiles", "get_users", "get_user_agents", "get_dvr_rules",
                 "get_server_groups", "get_recordings", "get_core_settings",
                 "get_all_logos_paginated"):
        setattr(client, name, AsyncMock(return_value=[]))
    client.get_channels = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_streams = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.fetch_logo_image = AsyncMock(return_value=None)
    return client


def _run(tmp_path, accounts, coro_fn):
    journal = tmp_path / "journal.db"
    sqlite3.connect(str(journal)).close()
    (tmp_path / "settings.json").write_text("{}")
    settings = MagicMock()
    settings.model_dump.return_value = {"url": "http://dispatcharr:9191"}
    engine = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = (0, 0, 0)
    engine.connect.return_value.__enter__ = MagicMock(return_value=conn)
    engine.connect.return_value.__exit__ = MagicMock(return_value=False)
    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    patches = [
        patch.object(backup_mod, "CONFIG_DIR", tmp_path),
        patch.object(backup_mod, "CONFIG_FILE", tmp_path / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=engine),
        patch.object(backup_mod, "get_settings", return_value=settings),
        patch.object(backup_mod, "get_session", return_value=session),
        patch.object(backup_mod, "get_client", return_value=_client(accounts)),
    ]
    for p in patches:
        p.start()
    try:
        return asyncio.new_event_loop().run_until_complete(coro_fn())
    finally:
        for p in reversed(patches):
            p.stop()


def test_no_spelling_of_the_url_login_is_in_any_member_of_a_standard_artifact(tmp_path):
    artifact = _run(tmp_path, [_std_account()],
                    lambda: build_backup_artifact(dest_dir=tmp_path))
    members = bytearray()
    with zipfile.ZipFile(artifact.zip_path) as zf:
        for name in zf.namelist():
            members += zf.read(name)
        (account,) = yaml.safe_load(
            zf.read("categories/m3u_accounts.yaml"))["dispatcharr"]["m3u_accounts"]
    for form in _login_forms():
        assert form.encode() not in members
    assert account["server_url"] == REDACTION_SENTINEL
    assert mpc.pattern_has_placeholder(account["profiles"][1]["search_pattern"])


def test_the_legacy_yaml_export_carries_no_url_login_either(tmp_path):
    text = _run(tmp_path, [_std_account()], lambda: build_yaml_export({"m3u_accounts"}))
    for form in _login_forms():
        assert form not in text


# --- the restore side -----------------------------------------------------------


def _archived(*, carries_url: bool):
    """The account as a standard artifact carries it, or with its URL re-entered."""
    archived = backup_mod._redact_credentials_deep(
        mpc.redact_account_profile_patterns(_std_account()))
    if carries_url:
        archived = {**archived, "server_url": SERVER_URL}
    return archived


def _importer_client():
    client = AsyncMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.get_channel_groups = AsyncMock(return_value=[])
    created = {"n": 900}

    async def _create(payload):
        created["n"] += 1
        return {"id": created["n"], **copy.deepcopy(payload)}

    client.create_m3u_account = AsyncMock(side_effect=_create)
    return client


def _import(archived):
    client = _importer_client()
    asyncio.new_event_loop().run_until_complete(import_m3u_accounts(
        archive_accounts=[archived], client=client, selected=True,
        report=RestoreReport(is_dry_run=False), ledger=RollbackLedger(restore_id="xwmtp"),
        remap=IdRemapTable(),
    ))
    (payload,) = [call.args[0] for call in client.create_m3u_account.call_args_list]
    return payload


def test_the_dbas_restore_without_the_url_never_sends_a_placeholder():
    payload = _import(_archived(carries_url=False))
    assert not mpc.pattern_has_placeholder(json.dumps(payload))
    _, second, third = payload["profiles"]
    assert "search_pattern" not in second and "search_pattern" not in third


def test_the_dbas_restore_fills_placeholders_from_the_backups_own_url():
    payload = _import(_archived(carries_url=True))
    _, second, third = payload["profiles"]
    assert second["search_pattern"] == SEARCH
    assert third["search_pattern"] == RAW_SEARCH


@pytest.mark.parametrize("carries_url", [True, False], ids=["url-carried", "url-stripped"])
def test_the_profile_plan_fills_from_the_url_or_withholds(carries_url):
    archived = mpc.redact_account_profile_patterns(_std_account())["profiles"][1]
    login = {"server_url": SERVER_URL if carries_url else None,
             "username": None, "password": None}
    (alt,) = [entry for entry in plan_account_profiles(
        account_name="Plain provider",
        archive_profiles=[_std_account()["profiles"][0], archived],
        backup_login=login,
        destination_profiles=[{**_std_account()["profiles"][0], "id": 50}],
        destination_login=None,
    ) if not entry.is_default]
    if carries_url:
        assert alt.action == "create"
        assert alt.body["search_pattern"] == SEARCH
    else:
        assert alt.action == "none"
        assert alt.withheld == "login_unavailable"
        assert not mpc.pattern_has_placeholder(json.dumps(alt.body))


@pytest.mark.parametrize("carries_url", [True, False], ids=["url-carried", "url-stripped"])
def test_the_legacy_yaml_restore_never_sends_a_placeholder(carries_url):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.create_m3u_account = AsyncMock(return_value={"id": 5})
    with patch.object(backup_mod, "get_client", return_value=client):
        asyncio.new_event_loop().run_until_complete(
            backup_mod._restore_m3u_accounts([_archived(carries_url=carries_url)])
        )
    (payload,) = [call.args[0] for call in client.create_m3u_account.call_args_list]
    assert not mpc.pattern_has_placeholder(json.dumps(payload))
    if carries_url:
        assert payload["profiles"][1]["search_pattern"] == SEARCH
