"""A new SMTP port is a new destination for the password (bead sx6mj).

PO decision (coordinator, 2026-12-24): the port is part of where the SMTP
password goes. In the URL rules the port is part of the destination, and a
different port on the same host can be a different service, so a change of
``smtp_port`` needs ``smtp_password`` in the same request, like a change of
``smtp_host`` (bead ivxuv) or turning encryption off.

* POST /api/settings, full form and partial body: a 400 naming the field.
* test-smtp: the stored password is not used for another port.
* ZIP, YAML and DBAS restores: the stored password is cleared with a note.

A port the request leaves out keeps the stored one (the xb9i7 fill), and a
port missing from a restore's settings reads as the model default (587), so
neither is a change. Changing only the security level among encrypted modes,
with the port unchanged, still keeps the password.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import config
from credential_sentinel import REDACTION_SENTINEL
from tests.routers.test_ivxuv_secret_destination_change import (
    _get,
    _post,
    _save,
    _store,
    real_settings,  # noqa: F401 - fixture
)
from tests.routers.test_vbbhy_restore_secret_destination import (
    _dbas_restore,
    _note_texts,
    _store_live,
    _yaml_export_of,
    _yaml_restore,
    _yaml_restore_real,
    _zip_restore,
    isolated_settings,  # noqa: F401 - fixture
)

# Test-only values, built so no scanner reads them as a credential.
_STORED = "stored-" + "smtp-" + "value"
_NEW = "typed-" + "smtp-" + "value"


def _install(*, port: int = 587, password: str = _STORED, use_tls: bool = True, use_ssl: bool = False):
    return _store(
        smtp_host="smtp.stored.test",
        smtp_port=port,
        smtp_user="relay@example.test",
        smtp_password=password,
        smtp_from_email="ecm@example.test",
        smtp_use_tls=use_tls,
        smtp_use_ssl=use_ssl,
    )


# ---------------------------------------------------------------------------
# POST /api/settings
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("secret_body", ["omitted", "empty"])
async def test_a_new_port_without_the_password_is_refused(real_settings, secret_body):
    _install()
    before = config.CONFIG_FILE.read_bytes()
    body = {"smtp_port": 2525}
    if secret_body == "empty":
        body["smtp_password"] = ""

    refused = await _post(body)

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert "send smtp_password with the new smtp_port" in detail
    assert _STORED not in refused.text
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_a_new_port_with_the_password_is_saved(real_settings):
    _install()

    reloaded = await _save({"smtp_port": 2525, "smtp_password": _NEW})

    assert reloaded.smtp_port == 2525
    assert reloaded.smtp_password == _NEW


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"smtp_port": 587},
    {"smtp_use_tls": False, "smtp_use_ssl": True},  # TLS -> SSL, port unchanged
    {"theme": "light"},                              # port omitted: the stored one
], ids=["same-port", "security-only", "port-omitted"])
async def test_the_stored_port_needs_no_password(real_settings, body):
    _install()

    reloaded = await _save(body)

    assert reloaded.smtp_port == 587
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
async def test_a_new_port_with_no_stored_password_needs_none(real_settings):
    _install(password="")

    reloaded = await _save({"smtp_port": 25})

    assert reloaded.smtp_port == 25


@pytest.mark.asyncio
async def test_a_new_port_while_clearing_the_host_needs_no_password(real_settings):
    _install()

    reloaded = await _save({"smtp_port": 25, "smtp_host": ""})

    assert reloaded.smtp_host == ""
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
async def test_host_port_and_security_together_ask_for_the_password_once(real_settings):
    _install()
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({
        "smtp_host": "smtp.other.test", "smtp_port": 25,
        "smtp_use_tls": False, "smtp_use_ssl": False,
    })

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"].count("send smtp_password") == 1
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_port_and_downgrade_together_ask_for_the_password_once(real_settings):
    _install()

    refused = await _post({"smtp_port": 25, "smtp_use_tls": False, "smtp_use_ssl": False})

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"].count("send smtp_password") == 1


@pytest.mark.asyncio
async def test_full_form_body_with_a_new_port_follows_the_rule(real_settings):
    _install()
    body = await _get()
    body["smtp_port"] = 465
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post(body)
    assert refused.status_code == 400, refused.text
    assert config.CONFIG_FILE.read_bytes() == before

    reloaded = await _save({**body, "smtp_password": _NEW})
    assert reloaded.smtp_port == 465
    assert reloaded.smtp_password == _NEW


# ---------------------------------------------------------------------------
# POST /api/settings/test-smtp
# ---------------------------------------------------------------------------

def _test_body(port: int, password: str = "") -> dict:
    return {
        "smtp_host": "smtp.stored.test",
        "smtp_port": port,
        "smtp_user": "relay@example.test",
        "smtp_password": password,
        "smtp_from_email": "ecm@example.test",
        "smtp_use_tls": True,
        "smtp_use_ssl": False,
        "to_email": "recipient@example.test",
    }


@pytest.mark.asyncio
async def test_smtp_test_on_another_port_does_not_send_the_stored_password(real_settings, async_client):
    _install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server) as smtp:
        response = await _post(_test_body(2525), path="/api/settings/test-smtp")

    result = response.json()
    assert result["success"] is False, response.text
    assert "Enter the SMTP password" in result["message"]
    smtp.assert_not_called()
    server.login.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_test_on_another_port_uses_a_typed_password(real_settings, async_client, smtp_host_resolves):
    _install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(_test_body(2525, _NEW), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _NEW)


@pytest.mark.asyncio
async def test_smtp_test_on_the_stored_port_uses_the_stored_password(
    real_settings, async_client, smtp_host_resolves,
):
    _install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(_test_body(587), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _STORED)


# ---------------------------------------------------------------------------
# Restores
# ---------------------------------------------------------------------------

def _live(port: int = 587) -> dict:
    return {
        "url": "http://dispatcharr.stored:9191",
        "username": "admin",
        "smtp_host": "mail.stored.test",
        "smtp_port": port,
        "smtp_user": "relay@example.test",
        "smtp_password": _STORED,
    }


def _assert_one_port_note(texts) -> str:
    (note,) = _note_texts(texts, "SMTP")
    assert "SMTP port" in note
    assert _STORED not in note
    assert "smtp_password" not in note
    return note


@pytest.mark.parametrize("new_port", [2525, "2525"], ids=["int", "text"])
def test_zip_new_port_with_redacted_password_clears_it(isolated_settings, tmp_path, new_port):
    restored, notices = _zip_restore(tmp_path, _live(), update={"smtp_port": new_port})

    assert restored["smtp_port"] == 2525
    assert restored["smtp_password"] == ""
    _assert_one_port_note(notices)


@pytest.mark.parametrize("same", [587, "587", 587.0], ids=["int", "text", "float"])
def test_zip_same_port_spelled_differently_keeps_the_password(isolated_settings, tmp_path, same):
    restored, notices = _zip_restore(tmp_path, _live(), update={"smtp_port": same})

    assert restored["smtp_password"] == _STORED
    assert notices == []


def test_zip_port_missing_on_both_sides_reads_as_the_default(isolated_settings, tmp_path):
    """A settings file from before smtp_port was saved, and an archive without
    it, both mean 587: no move."""
    restored, notices = _zip_restore(
        tmp_path, _live(), update={}, drop=("smtp_port",),
    )

    assert restored["smtp_password"] == _STORED
    assert notices == []


def test_zip_new_port_with_a_real_password_uses_it(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live(), update={"smtp_port": 2525, "smtp_password": _NEW},
    )

    assert restored["smtp_password"] == _NEW
    assert _note_texts(notices, "SMTP") == []


def test_zip_new_port_and_downgrade_give_one_note(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live(), update={"smtp_port": 25, "smtp_use_tls": False, "smtp_use_ssl": False},
    )

    assert restored["smtp_password"] == ""
    assert len(_note_texts(notices, "SMTP")) == 1


def test_zip_security_change_among_encrypted_modes_keeps_the_password(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live(), update={"smtp_use_tls": False, "smtp_use_ssl": True},
    )

    assert restored["smtp_password"] == _STORED
    assert notices == []


def test_yaml_new_port_with_redacted_password_clears_it():
    fields = _live()
    saved, warnings = _yaml_restore(fields, {**_yaml_export_of(fields), "smtp_port": 2525})

    assert saved.smtp_port == 2525
    assert saved.smtp_password == ""
    _assert_one_port_note(warnings)


def test_yaml_real_save_new_port_leaves_no_stored_password(isolated_settings):
    fields = _live()
    _store_live(fields)

    warnings = _yaml_restore_real({**_yaml_export_of(fields), "smtp_port": 465})

    for _ in range(2):
        live = config.get_settings()
        assert live.smtp_port == 465
        assert live.smtp_password == ""
        config.clear_settings_cache()
    _assert_one_port_note(warnings)


@pytest.mark.asyncio
async def test_dbas_new_port_with_redacted_password_clears_it_with_a_note(monkeypatch):
    fields = _live()
    saved, report = await _dbas_restore(monkeypatch, fields, {**_yaml_export_of(fields), "smtp_port": 2525})

    assert saved["smtp_port"] == 2525
    assert saved["smtp_password"] == ""
    _assert_one_port_note(report.notes)
    rows = [d for d in report.credential_reentry_details if "smtp_password" in d.fields]
    assert len(rows) == 1 and "SMTP" in rows[0].label


@pytest.mark.asyncio
async def test_dbas_same_port_keeps_the_password(monkeypatch):
    fields = _live()
    saved, report = await _dbas_restore(
        monkeypatch, fields,
        {"smtp_port": 587, "smtp_password": REDACTION_SENTINEL, "stats_poll_interval": 37},
    )

    assert saved["smtp_password"] == _STORED
    assert [n for n in report.notes if "again" in n] == []


# ---------------------------------------------------------------------------
# The comparison itself.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("new", "stored", "expected"), [
    ({"smtp_port": 587}, {"smtp_port": 587}, False),
    ({"smtp_port": "587"}, {"smtp_port": 587}, False),
    ({"smtp_port": " 587 "}, {"smtp_port": 587}, False),
    ({"smtp_port": 587.0}, {"smtp_port": 587}, False),
    ({}, {}, False),
    ({}, {"smtp_port": 587}, False),
    ({"smtp_port": 587}, {}, False),
    ({"smtp_port": 465}, {"smtp_port": 587}, True),
    ({}, {"smtp_port": 465}, True),
    ({"smtp_port": "465"}, {"smtp_port": 587}, True),
    # A value the model would refuse, or read as another port, is a move.
    ({"smtp_port": True}, {"smtp_port": 1}, True),
    ({"smtp_port": "smtp"}, {"smtp_port": 587}, True),
    ({"smtp_port": None}, {"smtp_port": 587}, True),
    ({"smtp_port": 587.5}, {"smtp_port": 587}, True),
], ids=str)
def test_smtp_port_changed(new, stored, expected):
    from routers.settings import smtp_port_changed

    assert smtp_port_changed(new, stored) is expected
