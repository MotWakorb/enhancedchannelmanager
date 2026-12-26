"""A standard backup carries no M3U account's own login inside its profile patterns (bead vo5br).

Dispatcharr returns each M3U account with its profiles nested, and a profile's
``search_pattern`` / ``replace_pattern`` can hold the account's own username
and password as text (upstream ``apps/m3u/credentials.py`` applies them to
``{server}/live/{username}/{password}/1234.ts``). The artifact redactor matched
credential key NAMES, so those patterns reached the standard artifact and the
legacy YAML export in clear.

The account here is the recorded Dispatcharr 0.27.2 account
(``tests/fixtures/bd_igqcy``) with a synthetic login and a second profile
added. Every credential is synthetic.

What no restore path may do: send a placeholder to Dispatcharr. Dispatcharr
marks ``profiles`` read-only on the account serializer, so neither restore
writes profiles today, but the create payload still carries them, and that
payload is cleaned too.
"""
import asyncio
import copy
import json
import re
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

import m3u_pattern_credentials as mpc
from credential_sentinel import REDACTION_SENTINEL
from dbas import artifact_crypto
from dbas.importers.m3u_accounts import import_m3u_accounts
from dbas.restore_contracts import IdRemapTable, RestoreReport, RollbackLedger
from routers import backup as backup_mod
from routers.backup import build_backup_artifact, build_yaml_export

_FIXTURE = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "bd_igqcy" / "dispatcharr_v0272_m3u_account.json").read_text()
)
# Synthetic. Regex metacharacters and URL-reserved characters on purpose.
M3U_USER = "zzm3u-vo5br-user"
M3U_PASSWORD = "zz.vo5br+Pw$(7)"
ALT_LOGIN = "zz-alternate-vo5br/zz-alt-secret-vo5br"
GOOD_PASS = "correct horse battery staple vo5br"
SEARCH = r"^(.*)/live/%s/%s/(.*)$" % (re.escape(M3U_USER), re.escape(M3U_PASSWORD))
REPLACE = "$1/live/%s/$2" % ALT_LOGIN
# The same login typed raw, in a stream-URL pattern.
RAW_SEARCH = "/%s/%s/" % (M3U_USER, M3U_PASSWORD)


def _account():
    account = copy.deepcopy(_FIXTURE)
    account.update(
        {"account_type": "XC", "username": M3U_USER, "password": M3U_PASSWORD,
         "server_url": "http://provider.example.test:8080"}
    )
    default = account["profiles"][0]
    second = {**default, "id": 13, "name": "Second login", "is_default": False,
              "search_pattern": SEARCH, "replace_pattern": REPLACE}
    third = {**default, "id": 14, "name": "Raw login", "is_default": False,
             "search_pattern": RAW_SEARCH, "replace_pattern": "/zz-other/zz-other-pw/"}
    account["profiles"] = [default, second, third]
    return account


def _mock_settings():
    s = MagicMock()
    s.model_dump.return_value = {"url": "http://dispatcharr:9191", "theme": "dark"}
    return s


def _mock_engine():
    eng = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = (0, 0, 0)
    eng.connect.return_value.__enter__ = MagicMock(return_value=conn)
    eng.connect.return_value.__exit__ = MagicMock(return_value=False)
    return eng


def _client(accounts):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=accounts)
    client.get_epg_sources = AsyncMock(return_value=[])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.get_channel_profiles = AsyncMock(return_value=[])
    client.get_stream_profiles = AsyncMock(return_value=[])
    client.get_channels = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_streams = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_users = AsyncMock(return_value=[])
    client.get_user_agents = AsyncMock(return_value=[])
    client.get_dvr_rules = AsyncMock(return_value=[])
    client.get_server_groups = AsyncMock(return_value=[])
    client.get_recordings = AsyncMock(return_value=[])
    client.get_core_settings = AsyncMock(return_value=[])
    client.get_all_logos_paginated = AsyncMock(return_value=[])
    client.fetch_logo_image = AsyncMock(return_value=None)
    return client


def _patched(tmp_path, accounts):
    journal = tmp_path / "journal.db"
    sqlite3.connect(str(journal)).close()
    (tmp_path / "settings.json").write_text("{}")
    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    return [
        patch.object(backup_mod, "CONFIG_DIR", tmp_path),
        patch.object(backup_mod, "CONFIG_FILE", tmp_path / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=_mock_engine()),
        patch.object(backup_mod, "get_settings", return_value=_mock_settings()),
        patch.object(backup_mod, "get_session", return_value=session),
        patch.object(backup_mod, "get_client", return_value=_client(accounts)),
    ]


def _run(tmp_path, accounts, coro_fn):
    patches = _patched(tmp_path, accounts)
    for p in patches:
        p.start()
    try:
        return asyncio.new_event_loop().run_until_complete(coro_fn())
    finally:
        for p in reversed(patches):
            p.stop()


def _build(tmp_path, accounts, **kwargs):
    return _run(tmp_path, accounts, lambda: build_backup_artifact(dest_dir=tmp_path, **kwargs))


def _all_member_bytes(zip_path) -> bytes:
    out = bytearray()
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            out += zf.read(name)
    return bytes(out)


def _accounts_category(zip_path) -> list:
    with zipfile.ZipFile(zip_path) as zf:
        parsed = yaml.safe_load(zf.read("categories/m3u_accounts.yaml"))
    return parsed["dispatcharr"]["m3u_accounts"]


def _login_forms():
    forms = {M3U_USER, M3U_PASSWORD, re.escape(M3U_USER), re.escape(M3U_PASSWORD)}
    return {form.encode() for form in forms}


@pytest.fixture(scope="module")
def standard_artifact(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("vo5br"), [_account()])


def test_the_premise_the_raw_account_holds_its_login_in_its_patterns():
    _, second, third = _account()["profiles"]
    assert re.escape(M3U_PASSWORD) in second["search_pattern"]
    assert M3U_PASSWORD in third["search_pattern"]


def test_no_spelling_of_the_login_is_in_any_member_of_a_standard_artifact(standard_artifact):
    members = _all_member_bytes(standard_artifact.zip_path)
    for form in _login_forms():
        assert form not in members


def test_the_patterns_carry_placeholders_and_the_unknown_login_stays(standard_artifact):
    (account,) = _accounts_category(standard_artifact.zip_path)
    default, second, third = account["profiles"]
    assert default["search_pattern"] == "^(.*)$"
    assert default["replace_pattern"] == "$1"
    assert mpc.pattern_has_placeholder(second["search_pattern"])
    assert mpc.pattern_has_placeholder(third["search_pattern"])
    # The alternate login is not the account's own: the accepted residual.
    assert second["replace_pattern"] == REPLACE
    assert account["username"] == REDACTION_SENTINEL
    assert account["password"] == REDACTION_SENTINEL


def test_the_backup_patterns_restore_to_the_exact_original_text(standard_artifact):
    (account,) = _accounts_category(standard_artifact.zip_path)
    _, second, third = account["profiles"]
    assert mpc.restore_pattern_credentials(
        second["search_pattern"], M3U_USER, M3U_PASSWORD) == SEARCH
    assert mpc.restore_pattern_credentials(
        third["search_pattern"], M3U_USER, M3U_PASSWORD) == RAW_SEARCH


def test_the_encrypted_artifact_with_credentials_is_unchanged(tmp_path):
    art = _build(
        tmp_path, [_account()],
        passphrase=GOOD_PASS, include_credentials=True, acknowledge_unrecoverable=True,
    )
    dec = tmp_path / "plain.zip"
    artifact_crypto.decrypt_file(art.zip_path, GOOD_PASS, dec)
    (account,) = _accounts_category(dec)
    _, second, third = account["profiles"]
    assert second["search_pattern"] == SEARCH
    assert third["search_pattern"] == RAW_SEARCH
    assert account["password"] == M3U_PASSWORD


def test_an_encrypted_artifact_without_credentials_is_redacted(tmp_path):
    art = _build(tmp_path, [_account()], passphrase=GOOD_PASS, acknowledge_unrecoverable=True)
    dec = tmp_path / "plain.zip"
    artifact_crypto.decrypt_file(art.zip_path, GOOD_PASS, dec)
    members = _all_member_bytes(dec)
    for form in _login_forms():
        assert form not in members


def test_the_legacy_yaml_export_carries_no_login_either(tmp_path):
    text = _run(tmp_path, [_account()], lambda: build_yaml_export({"m3u_accounts"}))
    for form in _login_forms():
        assert form.decode() not in text
    (account,) = yaml.safe_load(text)["dispatcharr"]["m3u_accounts"]
    assert mpc.pattern_has_placeholder(account["profiles"][1]["search_pattern"])


def test_a_degraded_m3u_section_still_exports(tmp_path):
    client = _client([])
    client.get_m3u_accounts = AsyncMock(side_effect=RuntimeError("upstream down"))
    patches = _patched(tmp_path, [])
    patches[-1] = patch.object(backup_mod, "get_client", return_value=client)
    for p in patches:
        p.start()
    try:
        text = asyncio.new_event_loop().run_until_complete(build_yaml_export({"m3u_accounts"}))
    finally:
        for p in reversed(patches):
            p.stop()
    assert "_warning" in yaml.safe_load(text)["dispatcharr"]["m3u_accounts"]


# --- restore: no placeholder reaches Dispatcharr ----------------------------


def _archived_standard_account():
    """The account as a standard artifact carries it."""
    return backup_mod._redact_credentials_deep(mpc.redact_account_profile_patterns(_account()))


def _importer_client():
    client = AsyncMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.get_channel_groups = AsyncMock(return_value=[])
    created = {"n": 900}

    async def _create(payload):
        created["n"] += 1
        return {"id": created["n"], **payload}

    client.create_m3u_account = AsyncMock(side_effect=_create)
    return client


def _sent_payloads(client):
    return [call.args[0] for call in client.create_m3u_account.call_args_list]


def _holds_placeholder(obj) -> bool:
    return mpc.pattern_has_placeholder(json.dumps(obj))


@pytest.mark.parametrize("is_dry_run", [False, True])
def test_the_dbas_restore_never_sends_a_placeholder(is_dry_run):
    client = _importer_client()
    report = RestoreReport(is_dry_run=is_dry_run)
    asyncio.new_event_loop().run_until_complete(import_m3u_accounts(
        archive_accounts=[_archived_standard_account()], client=client, selected=True,
        report=report, ledger=RollbackLedger(restore_id="vo5br"), remap=IdRemapTable(),
        is_dry_run=is_dry_run,
    ))
    sent = _sent_payloads(client)
    if is_dry_run:
        assert sent == []
        return
    (payload,) = sent
    assert not _holds_placeholder(payload)
    default, second, third = payload["profiles"]
    assert default["search_pattern"] == "^(.*)$"
    assert "search_pattern" not in second and "search_pattern" not in third
    # The report names no profile index or id: no placeholder-bearing field
    # became a re-entry row.
    rendered = json.dumps(report.model_dump(mode="json"))
    assert "profiles[" not in rendered
    assert not mpc.pattern_has_placeholder(rendered)


def test_the_dbas_restore_puts_carried_credentials_back():
    """A payload that carries the login (hand-built: the encrypted artifact has
    no placeholders) gets the exact original pattern."""
    archived = mpc.redact_account_profile_patterns(_account())
    client = _importer_client()
    asyncio.new_event_loop().run_until_complete(import_m3u_accounts(
        archive_accounts=[archived], client=client, selected=True,
        report=RestoreReport(is_dry_run=False), ledger=RollbackLedger(restore_id="vo5br"),
        remap=IdRemapTable(),
    ))
    (payload,) = _sent_payloads(client)
    assert payload["profiles"][1]["search_pattern"] == SEARCH
    assert payload["profiles"][2]["search_pattern"] == RAW_SEARCH


def test_an_older_backup_restores_its_patterns_as_before():
    """No placeholders: the payload's patterns are what the artifact held."""
    old = backup_mod._redact_credentials_deep(_account())
    client = _importer_client()
    asyncio.new_event_loop().run_until_complete(import_m3u_accounts(
        archive_accounts=[old], client=client, selected=True,
        report=RestoreReport(is_dry_run=False), ledger=RollbackLedger(restore_id="vo5br"),
        remap=IdRemapTable(),
    ))
    (payload,) = _sent_payloads(client)
    assert payload["profiles"][1]["search_pattern"] == SEARCH


def test_the_legacy_yaml_restore_never_sends_a_placeholder():
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.create_m3u_account = AsyncMock(return_value={"id": 5})
    with patch.object(backup_mod, "get_client", return_value=client):
        result = asyncio.new_event_loop().run_until_complete(
            backup_mod._restore_m3u_accounts([_archived_standard_account()])
        )
    (payload,) = [call.args[0] for call in client.create_m3u_account.call_args_list]
    assert not _holds_placeholder(payload)
    assert not mpc.pattern_has_placeholder(json.dumps(result))
