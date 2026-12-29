"""Turning SMTP encryption off is a new destination for the password (bead sx6mj).

The SMTP security mode is two booleans: ``smtp_use_ssl`` (implicit TLS,
``SMTP_SSL``) and ``smtp_use_tls`` (STARTTLS). Every sender treats the
connection as encrypted when either is on, SSL winning when both are; with
both off the login goes out in the clear. The Settings page shows this as one
select: TLS (STARTTLS), SSL, None.

Bead ivxuv made a new ``smtp_host`` need the password again. Before this bead
the security mode was not part of that rule, so a body that kept the host but
set Security to None kept the stored password and the next send (or the
``test-smtp`` call itself) handed it to the same host as plaintext AUTH. An
admin session, a stolen one, or a crafted backup could read it off the wire.

The rule pinned here, the secret-destination rule of ivxuv/vbbhy:

* a downgrade (TLS or SSL to None) without ``smtp_password`` in the same
  request is a 400 naming the field, and nothing is written;
* with the password, it saves;
* an upgrade, or any change between TLS and SSL, keeps the password;
* no stored password, or an empty host, has nothing to protect;
* ``test-smtp`` refuses to use the stored password for a downgraded test;
* each restore (ZIP, YAML, DBAS) clears the stored password with a note
  instead of keeping it for an unencrypted connection.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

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
    _dbas_restore_real,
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

# The Settings select's three modes as the two stored booleans.
_MODES = {
    "tls": {"smtp_use_tls": True, "smtp_use_ssl": False},
    "ssl": {"smtp_use_tls": False, "smtp_use_ssl": True},
    "none": {"smtp_use_tls": False, "smtp_use_ssl": False},
}
_ENCRYPTED = ["tls", "ssl"]
# Every move between modes that does not end unencrypted, plus none -> none.
_KEEPS = [("tls", "ssl"), ("ssl", "tls"), ("none", "tls"), ("none", "ssl"), ("none", "none"),
          ("tls", "tls"), ("ssl", "ssl")]


def _install(mode: str, *, password: str = _STORED, host: str = "smtp.stored.test"):
    return _store(
        smtp_host=host,
        smtp_port=587,
        smtp_user="relay@example.test",
        smtp_password=password,
        smtp_from_email="ecm@example.test",
        **_MODES[mode],
    )


def _assert_refusal_names_the_field(detail: str) -> None:
    assert "send smtp_password" in detail
    assert "SMTP security" in detail
    assert _STORED not in detail


# ---------------------------------------------------------------------------
# POST /api/settings
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("secret_body", ["omitted", "empty"])
@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
async def test_downgrade_without_the_password_is_refused(real_settings, stored_mode, secret_body):
    _install(stored_mode)
    before = config.CONFIG_FILE.read_bytes()
    body = dict(_MODES["none"])
    if secret_body == "empty":
        body["smtp_password"] = ""
    rebuild = AsyncMock()

    with patch("routers.settings._rebuild_background_services_after_settings_change", rebuild):
        refused = await _post(body)

    assert refused.status_code == 400, refused.text
    _assert_refusal_names_the_field(refused.json()["detail"])
    assert config.CONFIG_FILE.read_bytes() == before, "a refused save wrote settings"
    rebuild.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
async def test_downgrade_with_the_password_is_saved(real_settings, stored_mode):
    _install(stored_mode)

    reloaded = await _save({**_MODES["none"], "smtp_password": _NEW})

    assert reloaded.smtp_use_tls is False and reloaded.smtp_use_ssl is False
    assert reloaded.smtp_password == _NEW


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored_mode", "new_mode"), _KEEPS, ids=["-".join(p) for p in _KEEPS])
async def test_upgrade_or_same_level_keeps_the_password(real_settings, stored_mode, new_mode):
    _install(stored_mode)

    reloaded = await _save(dict(_MODES[new_mode]))

    assert reloaded.smtp_use_tls is _MODES[new_mode]["smtp_use_tls"]
    assert reloaded.smtp_use_ssl is _MODES[new_mode]["smtp_use_ssl"]
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
async def test_partial_body_turning_off_the_only_flag_on_is_a_downgrade(real_settings, stored_mode):
    """The xb9i7 partial save fills an omitted field from storage, so sending
    just the one flag that was on is enough to turn encryption off."""
    _install(stored_mode)
    flag = "smtp_use_ssl" if stored_mode == "ssl" else "smtp_use_tls"
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({flag: False})

    assert refused.status_code == 400, refused.text
    _assert_refusal_names_the_field(refused.json()["detail"])
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_partial_body_turning_off_one_flag_while_the_other_stays_on_is_kept(real_settings):
    """Both flags stored on is SSL (every sender takes SSL first). Turning
    STARTTLS off leaves SSL on, so the connection is still encrypted."""
    _store(
        smtp_host="smtp.stored.test", smtp_password=_STORED,
        smtp_use_tls=True, smtp_use_ssl=True,
    )

    reloaded = await _save({"smtp_use_tls": False})

    assert reloaded.smtp_use_ssl is True
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
async def test_downgrade_with_no_stored_password_needs_none(real_settings):
    """An unauthenticated relay on port 25 must stay configurable."""
    _install("tls", password="")

    reloaded = await _save(dict(_MODES["none"]))

    assert reloaded.smtp_use_tls is False
    assert reloaded.smtp_password == ""


@pytest.mark.asyncio
async def test_downgrade_while_clearing_the_host_needs_no_password(real_settings):
    """An empty host sends the password nowhere (the ivxuv rule)."""
    _install("tls")

    reloaded = await _save({**_MODES["none"], "smtp_host": ""})

    assert reloaded.smtp_host == ""
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
async def test_host_change_and_downgrade_together_ask_for_the_password_once(real_settings):
    _install("tls")
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({**_MODES["none"], "smtp_host": "smtp.other.test"})

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert detail.count("send smtp_password") == 1, detail
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_full_form_body_with_security_none_follows_the_rule(real_settings):
    """The Settings UI's Save sends the whole form, the password only when typed."""
    _install("tls")
    body = await _get()
    body.update(_MODES["none"])
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post(body)
    assert refused.status_code == 400, refused.text
    assert config.CONFIG_FILE.read_bytes() == before

    reloaded = await _save({**body, "smtp_password": _NEW})
    assert reloaded.smtp_use_tls is False
    assert reloaded.smtp_password == _NEW


@pytest.mark.asyncio
async def test_full_form_read_then_post_keeps_an_unencrypted_setup(real_settings):
    """A setup that was already None (chosen with the password) is no downgrade."""
    _install("none")
    body = await _get()
    body["theme"] = "light"

    reloaded = await _save(body)

    assert reloaded.theme == "light"
    assert reloaded.smtp_password == _STORED


@pytest.mark.asyncio
async def test_refusal_and_log_carry_no_password(real_settings, caplog):
    _install("ssl")
    caplog.set_level("DEBUG")

    refused = await _post(dict(_MODES["none"]))

    assert refused.status_code == 400
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret(s) required for a changed destination" in logged, (
        "the refusal's warning was not captured, so the check below proves nothing"
    )
    assert _STORED not in logged
    assert _STORED not in refused.text


# ---------------------------------------------------------------------------
# POST /api/settings/test-smtp
# ---------------------------------------------------------------------------

def _test_body(mode: str, password: str = "") -> dict:
    return {
        "smtp_host": "smtp.stored.test",
        # The stored port: a new port needs the password on its own
        # (test_sx6mj_smtp_port_change.py).
        "smtp_port": 587,
        "smtp_user": "relay@example.test",
        "smtp_password": password,
        "smtp_from_email": "ecm@example.test",
        "to_email": "recipient@example.test",
        **_MODES[mode],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
async def test_smtp_test_downgraded_does_not_send_the_stored_password(
    real_settings, async_client, stored_mode,
):
    _install(stored_mode)
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server) as smtp, \
         patch("smtplib.SMTP_SSL", return_value=server) as smtp_ssl:
        response = await _post(_test_body("none"), path="/api/settings/test-smtp")

    result = response.json()
    assert result["success"] is False, response.text
    assert "Enter the SMTP password" in result["message"]
    smtp.assert_not_called()
    smtp_ssl.assert_not_called()
    server.login.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_test_downgraded_uses_a_typed_password(real_settings, async_client, smtp_host_resolves):
    _install("tls")
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(_test_body("none", _NEW), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.starttls.assert_not_called()
    server.login.assert_called_once_with("relay@example.test", _NEW)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored_mode", "new_mode"), [("tls", "ssl"), ("none", "tls"), ("none", "none")])
async def test_smtp_test_upgrade_or_same_level_uses_the_stored_password(
    real_settings, async_client, stored_mode, new_mode, smtp_host_resolves,
):
    _install(stored_mode)
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server), patch("smtplib.SMTP_SSL", return_value=server):
        response = await _post(_test_body(new_mode), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _STORED)


# ---------------------------------------------------------------------------
# Restores: clear the kept password with a note, never refuse.
# ---------------------------------------------------------------------------

def _live(mode: str) -> dict:
    return {
        "url": "http://dispatcharr.stored:9191",
        "username": "admin",
        "smtp_host": "mail.stored.test",
        "smtp_user": "relay@example.test",
        "smtp_password": _STORED,
        **_MODES[mode],
    }


def _assert_one_clean_note(texts) -> str:
    (note,) = _note_texts(texts, "SMTP")
    assert "encrypt" in note
    assert _STORED not in note
    assert "smtp_password" not in note
    assert "Settings" in note
    return note


@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
def test_zip_downgrade_with_redacted_password_clears_it_with_a_notice(
    isolated_settings, tmp_path, stored_mode,
):
    restored, notices = _zip_restore(tmp_path, _live(stored_mode), update=dict(_MODES["none"]))

    assert restored["smtp_use_tls"] is False and restored["smtp_use_ssl"] is False
    assert restored["smtp_password"] == ""
    _assert_one_clean_note(notices)


@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
def test_zip_downgrade_with_the_password_left_out_clears_it(isolated_settings, tmp_path, stored_mode):
    restored, notices = _zip_restore(
        tmp_path, _live(stored_mode), update=dict(_MODES["none"]), drop=("smtp_password",),
    )

    assert restored["smtp_password"] == ""
    _assert_one_clean_note(notices)


@pytest.mark.parametrize("spelled", ["false", "0", "no", 0])
def test_zip_downgrade_spelled_as_the_model_coerces_it_is_still_a_downgrade(
    isolated_settings, tmp_path, spelled,
):
    """The ZIP merge compares raw JSON before the model coerces it, so a
    string or number the model reads as False must count as off."""
    restored, notices = _zip_restore(
        tmp_path, _live("tls"), update={"smtp_use_tls": spelled, "smtp_use_ssl": spelled},
    )

    assert restored["smtp_use_tls"] is False
    assert restored["smtp_password"] == ""
    _assert_one_clean_note(notices)


def test_zip_downgrade_with_a_real_password_uses_it(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live("tls"), update={**_MODES["none"], "smtp_password": _NEW},
    )

    assert restored["smtp_password"] == _NEW
    assert _note_texts(notices, "SMTP") == []


@pytest.mark.parametrize(("stored_mode", "new_mode"), _KEEPS, ids=["-".join(p) for p in _KEEPS])
def test_zip_upgrade_or_same_level_keeps_the_password(isolated_settings, tmp_path, stored_mode, new_mode):
    restored, notices = _zip_restore(tmp_path, _live(stored_mode), update=dict(_MODES[new_mode]))

    assert restored["smtp_password"] == _STORED
    assert notices == []


def test_zip_host_move_and_downgrade_give_one_note(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live("tls"), update={**_MODES["none"], "smtp_host": "mail.other.test"},
    )

    assert restored["smtp_password"] == ""
    assert len(_note_texts(notices, "SMTP")) == 1


def test_zip_downgrade_with_the_host_cleared_keeps_the_password(isolated_settings, tmp_path):
    restored, notices = _zip_restore(
        tmp_path, _live("tls"), update={**_MODES["none"], "smtp_host": ""},
    )

    assert restored["smtp_password"] == _STORED
    assert notices == []


@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
def test_yaml_downgrade_with_redacted_password_clears_it_with_a_warning(stored_mode):
    fields = _live(stored_mode)
    archived = {**_yaml_export_of(fields), **_MODES["none"]}

    saved, warnings = _yaml_restore(fields, archived)

    assert saved.smtp_use_tls is False and saved.smtp_use_ssl is False
    assert saved.smtp_password == ""
    _assert_one_clean_note(warnings)
    assert not any("field: smtp_password (kept existing value)" in w for w in warnings)


@pytest.mark.parametrize(("stored_mode", "new_mode"), _KEEPS, ids=["-".join(p) for p in _KEEPS])
def test_yaml_upgrade_or_same_level_keeps_the_password(stored_mode, new_mode):
    fields = _live(stored_mode)
    archived = {**_yaml_export_of(fields), **_MODES[new_mode]}

    saved, warnings = _yaml_restore(fields, archived)

    assert saved.smtp_password == _STORED
    assert [w for w in warnings if "again" in w] == []


def test_yaml_real_save_downgrade_leaves_no_stored_password(isolated_settings):
    fields = _live("ssl")
    _store_live(fields)

    warnings = _yaml_restore_real({**_yaml_export_of(fields), **_MODES["none"]})

    for _ in range(2):  # as the restore left the cache, then reloaded from disk
        live = config.get_settings()
        assert live.smtp_use_ssl is False and live.smtp_use_tls is False
        assert live.smtp_password == ""
        config.clear_settings_cache()
    _assert_one_clean_note(warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_mode", _ENCRYPTED)
async def test_dbas_downgrade_with_redacted_password_clears_it_with_a_note(monkeypatch, stored_mode):
    fields = _live(stored_mode)
    archived = {**_yaml_export_of(fields), **_MODES["none"]}

    saved, report = await _dbas_restore(monkeypatch, fields, archived)

    assert saved["smtp_use_tls"] is False and saved["smtp_use_ssl"] is False
    assert saved["smtp_password"] == ""
    _assert_one_clean_note(report.notes)
    rows = [d for d in report.credential_reentry_details if "smtp_password" in d.fields]
    assert len(rows) == 1
    assert "SMTP" in rows[0].label


@pytest.mark.asyncio
async def test_dbas_dry_run_downgrade_says_it_would_clear_and_writes_nothing(monkeypatch):
    fields = _live("tls")
    saved, report = await _dbas_restore(
        monkeypatch, fields, {**_MODES["none"], "smtp_password": REDACTION_SENTINEL}, is_dry_run=True,
    )

    assert saved == {}
    note = _assert_one_clean_note(report.notes)
    assert "would" in note


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored_mode", "new_mode"), _KEEPS, ids=["-".join(p) for p in _KEEPS])
async def test_dbas_upgrade_or_same_level_keeps_the_password(monkeypatch, stored_mode, new_mode):
    fields = _live(stored_mode)
    archived = {**_yaml_export_of(fields), **_MODES[new_mode], "stats_poll_interval": 37}

    saved, report = await _dbas_restore(monkeypatch, fields, archived)

    assert saved["smtp_password"] == _STORED
    assert [n for n in report.notes if "again" in n] == []


@pytest.mark.asyncio
async def test_dbas_real_save_downgrade_leaves_no_stored_password(isolated_settings):
    fields = _live("tls")
    _store_live(fields)

    report = await _dbas_restore_real({**_yaml_export_of(fields), **_MODES["none"]})

    for _ in range(2):
        live = config.get_settings()
        assert live.smtp_use_tls is False
        assert live.smtp_password == ""
        config.clear_settings_cache()
    _assert_one_clean_note(report.notes)


# ---------------------------------------------------------------------------
# The comparison itself.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("new", "stored", "expected"), [
    (_MODES["none"], _MODES["tls"], True),
    (_MODES["none"], _MODES["ssl"], True),
    (_MODES["none"], {"smtp_use_tls": True, "smtp_use_ssl": True}, True),
    (_MODES["tls"], _MODES["ssl"], False),
    (_MODES["ssl"], _MODES["tls"], False),
    (_MODES["tls"], _MODES["none"], False),
    (_MODES["none"], _MODES["none"], False),
    # Missing keys read as the model defaults (STARTTLS on).
    ({}, {}, False),
    (_MODES["none"], {}, True),
    ({"smtp_use_tls": "off", "smtp_use_ssl": "FALSE"}, _MODES["tls"], True),
    ({"smtp_use_tls": "yes"}, _MODES["tls"], False),
    # A value the model would refuse is not read as encryption.
    ({"smtp_use_tls": "maybe", "smtp_use_ssl": None}, _MODES["tls"], True),
], ids=str)
def test_smtp_security_downgraded(new, stored, expected):
    from routers.settings import smtp_security_downgraded

    assert smtp_security_downgraded(new, stored) is expected
