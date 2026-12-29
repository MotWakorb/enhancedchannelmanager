"""Changes to admin-only settings are journaled, credentials only as "changed" (enhancedchannelmanager-b423d).

Before this bead only ``allow_multi_provider_auto_sync`` wrote a journal
entry; an admin repointing the Dispatcharr URL, an SMTP host or a media-server
base URL left no trace. Now each save that changes an admin-only setting
writes one ``settings`` entry naming the fields with their before and after
values. A credential or identity field (decided by ``credential_sentinel``'s
tables) appears only as ``"changed"``. The secrets below are built from
patterned parts (docs/pytest_conventions.md) and must never reach the journal
or the log.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import config
from routers import settings as settings_mod
from tests.routers.test_settings import _mock_settings

SMTP_SECRET = "Smtp" + "Pw9" * 5
EMBY_SECRET = "emby" + "K3y" * 6
API_SECRET = "disp" + "Tok7" * 5
NEW_USER = "ops" + "Admin" * 2
NEW_PASSWORD = "Disp" + "Pw4" * 5


def _values(current: dict, **changes):
    before = config.DispatcharrSettings(**current)
    after = config.DispatcharrSettings(**{**current, **changes})
    return settings_mod._admin_settings_journal_values(before, after)


BASE = {"url": "http://dispatcharr:8000", "username": "admin", "password": "x" * 8,
        "smtp_host": "mail.example.com", "smtp_password": "old-" + "p" * 8}


def test_nothing_changed_means_no_entry():
    assert _values(BASE) is None


def test_a_non_secret_change_records_before_and_after():
    before, after = _values(BASE, smtp_host="smtp.example.org", smtp_port=2525)
    assert before == {"smtp_host": "mail.example.com", "smtp_port": config.DispatcharrSettings().smtp_port}
    assert after == {"smtp_host": "smtp.example.org", "smtp_port": 2525}


@pytest.mark.parametrize("field, value", [
    ("smtp_password", SMTP_SECRET),
    ("emby_api_key", EMBY_SECRET),
    ("dispatcharr_api_key", API_SECRET),
    ("password", NEW_PASSWORD),
    ("username", NEW_USER),
    ("smtp_user", NEW_USER),
    ("plex_token", EMBY_SECRET),
    ("jellyfin_api_key", EMBY_SECRET),
])
def test_a_credential_is_recorded_only_as_changed(field, value):
    before, after = _values(BASE, **{field: value})
    assert before == {field: "changed"} and after == {field: "changed"}
    assert value not in json.dumps([before, after])


def test_the_legacy_api_key_mirror_is_not_listed_twice():
    before, after = _values(BASE, dispatcharr_api_key=API_SECRET, api_key=API_SECRET)
    assert set(after) == {"dispatcharr_api_key"}


def test_the_separately_journaled_toggle_is_left_to_its_own_entry():
    assert _values(BASE, allow_multi_provider_auto_sync=True) is None


def test_every_protected_field_is_masked():
    for field in settings_mod._ADMIN_ONLY_PROTECTED_FIELDS:
        assert settings_mod._is_masked_in_journal(field), field


@pytest.mark.asyncio
async def test_a_save_journals_admin_changes_without_any_secret(async_client, caplog):
    current = _mock_settings(smtp_host="mail.example.com", emby_base_url="", emby_api_key="")
    with patch("routers.settings.get_settings", return_value=current), \
         patch("routers.settings.save_settings"), \
         patch("routers.settings.clear_settings_cache"), \
         patch("routers.settings.reset_client"), \
         patch("routers.settings.get_prober", return_value=None), \
         patch("routers.settings.get_cache", return_value=MagicMock()), \
         patch("routers.settings.journal.log_entry") as mock_journal, \
         caplog.at_level("DEBUG"):
        response = await async_client.post("/api/settings", json={
            "url": "http://dispatcharr:8000",
            "username": "admin",
            "smtp_host": "smtp.example.org",
            "smtp_password": SMTP_SECRET,
            "emby_api_key": EMBY_SECRET,
        })

    assert response.status_code == 200, response.json()
    mock_journal.assert_called_once()
    kwargs = mock_journal.call_args.kwargs
    assert kwargs["category"] == "settings"
    assert kwargs["entity_name"] == "settings"
    assert kwargs["after_value"]["smtp_host"] == "smtp.example.org"
    assert kwargs["before_value"]["smtp_host"] == "mail.example.com"
    assert kwargs["after_value"]["smtp_password"] == "changed"
    assert kwargs["after_value"]["emby_api_key"] == "changed"
    recorded = json.dumps(kwargs, default=str)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (SMTP_SECRET, EMBY_SECRET):
        assert secret not in recorded
        assert secret not in logged
