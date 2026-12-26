"""A Dispatcharr user's XC password never enters a standard artifact (bead gb50p).

Dispatcharr keeps each user's Xtream Codes login password in
``custom_properties.xc_password`` (``apps/accounts/xc_auth.py`` upstream), in
clear, and ``GET /api/accounts/users/`` returns it to an admin. The artifact
redactor matches credential KEY NAMES exactly
(``credential_sentinel.CREDENTIAL_SECRET_KEYS``), and that set held
``password`` but not ``xc_password``, so the ``dispatcharr_users`` category
carried every user's XC password in clear: in a standard artifact, the one
described to operators as redacted and the one cloud targets receive.

The user row is a recorded ``GET /api/accounts/users/`` response from a
throwaway Dispatcharr 0.35.1 with synthetic data
(``tests/fixtures/dispatcharr_users_recorded.json``). Its ``custom_properties``
also hold a non-secret admin setting that must survive. ``api_key`` is null in
the recording (the user never generated one), so one test sets it.
"""
import asyncio
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from credential_sentinel import CREDENTIAL_SECRET_KEYS, REDACTION_SENTINEL
from dbas import artifact_crypto
from routers import backup as backup_mod
from routers.backup import build_backup_artifact

_RECORDING = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "dispatcharr_users_recorded.json").read_text()
)
(_RECORDED_USER,) = _RECORDING["users"]
# The synthetic XC password the recorded user was created with.
XC_PASSWORD_VALUE = "zzXcPw.gb50p-7741"
USER_API_KEY_VALUE = "zzUserApiKey-gb50p-0000000000000000"
GOOD_PASS = "correct horse battery staple gb50p"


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


def _build(tmp_path, users, **kwargs):
    """Build a real artifact whose Dispatcharr returns ``users``."""
    import sqlite3

    journal = tmp_path / "journal.db"
    sqlite3.connect(str(journal)).close()
    (tmp_path / "settings.json").write_text("{}")

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[])
    client.get_epg_sources = AsyncMock(return_value=[])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.get_channel_profiles = AsyncMock(return_value=[])
    client.get_stream_profiles = AsyncMock(return_value=[])
    client.get_channels = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_streams = AsyncMock(return_value={"count": 0, "next": None, "results": []})
    client.get_users = AsyncMock(return_value=users)
    client.get_user_agents = AsyncMock(return_value=[])
    client.get_dvr_rules = AsyncMock(return_value=[])
    client.get_server_groups = AsyncMock(return_value=[])
    client.get_recordings = AsyncMock(return_value=[])
    client.get_core_settings = AsyncMock(return_value=[])
    client.get_all_logos_paginated = AsyncMock(return_value=[])
    client.fetch_logo_image = AsyncMock(return_value=None)

    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []

    with patch.object(backup_mod, "CONFIG_DIR", tmp_path), \
         patch.object(backup_mod, "CONFIG_FILE", tmp_path / "settings.json"), \
         patch.object(backup_mod, "JOURNAL_DB_FILE", journal), \
         patch.object(backup_mod, "get_engine", return_value=_mock_engine()), \
         patch.object(backup_mod, "get_settings", return_value=_mock_settings()), \
         patch.object(backup_mod, "get_session", return_value=session), \
         patch.object(backup_mod, "get_client", return_value=client):
        return asyncio.get_event_loop().run_until_complete(
            build_backup_artifact(dest_dir=tmp_path, **kwargs)
        )


def _all_member_bytes(zip_path) -> bytes:
    """Every DECOMPRESSED member: DEFLATE hides a value from a raw-byte scan."""
    out = bytearray()
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            out += zf.read(name)
    return bytes(out)


def _users_category(zip_path) -> list:
    with zipfile.ZipFile(zip_path) as zf:
        parsed = yaml.safe_load(zf.read("categories/dispatcharr_users.yaml"))
    return parsed["dispatcharr"]["dispatcharr_users"]


@pytest.fixture(scope="module")
def standard_artifact(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("gb50p"), [dict(_RECORDED_USER)])


def test_the_recording_carries_the_xc_password_in_clear():
    """The premise, from the recorded response: Dispatcharr returns it."""
    assert _RECORDED_USER["custom_properties"]["xc_password"] == XC_PASSWORD_VALUE


def test_xc_password_is_a_credential_key():
    assert "xc_password" in CREDENTIAL_SECRET_KEYS


def test_xc_password_value_is_in_no_member_of_a_standard_artifact(standard_artifact):
    members = _all_member_bytes(standard_artifact.zip_path)
    assert XC_PASSWORD_VALUE.encode() not in members


def test_xc_password_is_the_sentinel_and_the_rest_of_the_user_survives(standard_artifact):
    (user,) = _users_category(standard_artifact.zip_path)
    props = user["custom_properties"]
    assert props["xc_password"] == REDACTION_SENTINEL
    # Not a blanket wipe: the user's other admin settings and its name are kept,
    # because the restore needs them (username is the category's natural key).
    assert props["catchup_enabled"] is True
    assert user["username"] == "zz-viewer"


def test_a_user_api_key_stays_redacted(tmp_path):
    art = _build(tmp_path, [{**_RECORDED_USER, "api_key": USER_API_KEY_VALUE}])
    (user,) = _users_category(art.zip_path)
    assert user["api_key"] == REDACTION_SENTINEL
    assert USER_API_KEY_VALUE.encode() not in _all_member_bytes(art.zip_path)


def test_an_unset_xc_password_stays_unset(tmp_path):
    """``""`` / ``None`` mean "no XC login" and are carried as they are."""
    users = [
        {**_RECORDED_USER, "id": 3, "username": "zz-empty",
         "custom_properties": {"xc_password": ""}},
        {**_RECORDED_USER, "id": 4, "username": "zz-none",
         "custom_properties": {"xc_password": None}},
    ]
    rows = _users_category(_build(tmp_path, users).zip_path)
    assert [row["custom_properties"]["xc_password"] for row in rows] == ["", None]


def test_the_encrypted_migration_artifact_still_carries_the_xc_password(tmp_path):
    """The one artifact allowed to carry credentials keeps this one too."""
    art = _build(
        tmp_path,
        [dict(_RECORDED_USER)],
        passphrase=GOOD_PASS,
        include_credentials=True,
        acknowledge_unrecoverable=True,
    )
    dec = tmp_path / "plain.zip"
    artifact_crypto.decrypt_file(art.zip_path, GOOD_PASS, dec)
    (user,) = _users_category(dec)
    assert user["custom_properties"]["xc_password"] == XC_PASSWORD_VALUE
    with zipfile.ZipFile(dec) as zf:
        assert json.loads(zf.read("manifest.json"))["redacted"] is False


def test_an_encrypted_artifact_without_credentials_is_still_redacted(tmp_path):
    art = _build(
        tmp_path, [dict(_RECORDED_USER)],
        passphrase=GOOD_PASS, acknowledge_unrecoverable=True,
    )
    dec = tmp_path / "plain.zip"
    artifact_crypto.decrypt_file(art.zip_path, GOOD_PASS, dec)
    assert XC_PASSWORD_VALUE.encode() not in _all_member_bytes(dec)
