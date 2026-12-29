"""A settings save applies only the fields the request sends (bead xb9i7).

``POST /api/settings`` used to fill every form field the body left out with the
request model's default and save that. The UI always sends the whole form, so
it never noticed, but the MCP server and any other API client that sends only
what it means to change reset everything else: an ``api_key`` install was read
as switching to password auth, a non-admin saving its theme was refused for
"changing" the SMTP port back to 587, and an omitted log level set the live
logger back to INFO.

Bead mowyv (GH #1253) already carried over fields the form has no input for.
These tests pin the other half: a form field the body omits keeps its stored
value, and nothing that reacts to a change (the admin gate, the auth checks,
the cache and server-data purge, the live prober and logger updates, the
journal) sees an omitted field as one.

They go through real settings persistence and reload, like the mowyv suite.
"""
from __future__ import annotations

import typing
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import config


@pytest.fixture
def real_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "mcp" / "api-key")
    (tmp_path / "mcp").mkdir(mode=0o700)
    config.clear_settings_cache()
    yield
    config.clear_settings_cache()


def _store(**values) -> config.DispatcharrSettings:
    stored = config.DispatcharrSettings(**values)
    config.save_settings(stored)
    config.clear_settings_cache()
    return config.get_settings()


async def _post(payload: dict, *, is_admin: bool = True) -> httpx.Response:
    from fastapi import FastAPI
    from routers import settings

    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[settings._resolve_settings_admin] = lambda: is_admin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post("/api/settings", json=payload)
    config.clear_settings_cache()
    return response


async def _save(payload: dict, *, is_admin: bool = True) -> config.DispatcharrSettings:
    response = await _post(payload, is_admin=is_admin)
    assert response.status_code == 200, response.text
    return config.get_settings()


# ---------------------------------------------------------------------------
# Every form field, derived from the request model.
# ---------------------------------------------------------------------------

# Request fields that keep their own omit handling and are NOT filled from the
# stored settings: each already reads an omitted or null value as "keep the
# stored value" (the secrets also read "" that way; the smart sort pair refuses
# null). Pinned by hand rather than derived with the code's rule, so a field
# added later, or a change to the rule, fails here and gets a deliberate look.
_NOT_FILLED_WHEN_OMITTED = frozenset({
    "password",
    "dispatcharr_api_key",
    "api_key",
    "smtp_password",
    "emby_api_key",
    "plex_token",
    "jellyfin_api_key",
    "public_base_url",
    "trusted_media_networks",
    "backend_log_file_max_bytes",
    "backend_log_file_backup_count",
    "use_resdet_for_resolution",
    "stream_sort_strategy",
    "stream_sort_point_rules",
    "normalization_settings",
    "m3u_snapshot_days",
    "m3u_change_log_days",
    "unique_client_connection_days",
})


def _form_fields_without_their_own_omit_handling() -> list[str]:
    """Every request field except the pinned ``_NOT_FILLED_WHEN_OMITTED``: the
    fields that used to fall back to their default when omitted, which are the
    ones this bead is about."""
    from routers.settings import SettingsRequest

    return [
        name for name in SettingsRequest.model_fields
        if name not in _NOT_FILLED_WHEN_OMITTED
    ]


# Values the generic generator cannot invent, or that must pass validation.
_STORED_OVERRIDES = {
    "url": "http://dispatcharr.test:9191",
    "auth_method": "api_key",
    "user_timezone": "America/Chicago",
    "backend_log_level": "DEBUG",
    "frontend_log_level": "DEBUG",
    "stream_probe_schedule_time": "04:30",
    "dedup_threshold": 0.9,
    "stream_sort_priority": [
        "catchup", "custom_streams", "audio_channels", "m3u_priority",
        "video_codec", "framerate", "bitrate", "resolution",
    ],
    "failed_stream_sort_order": [
        "stalled", "unstable", "low_bitrate", "low_fps", "black_screen", "failed",
    ],
    "stream_sort_tie_order": "stream_id",
    "stream_user_agent": "vlc",
    "stream_sort_enabled": {"resolution": False, "bitrate": True},
    "m3u_account_priorities": {"5": 3},
    "linked_m3u_accounts": [[1, 2]],
    "default_channel_profile_ids": [4],
    "emby_base_url": "http://emby.test:8096",
    "plex_base_url": "http://plex.test:32400",
    "jellyfin_base_url": "http://jellyfin.test:8096",
}


def _non_default(name: str):
    if name in _STORED_OVERRIDES:
        return _STORED_OVERRIDES[name]
    field = config.DispatcharrSettings.model_fields[name]
    annotation, default = field.annotation, field.default
    if annotation is bool:
        return not default
    if annotation is int:
        return default + 7
    if annotation is float:
        return default + 0.5
    if annotation is str:
        return f"stored-{name}"
    if typing.get_origin(annotation) is list and typing.get_args(annotation) == (str,):
        return ["stored"]
    pytest.fail(
        f"No stored test value for the form field {name!r} ({annotation}). Add "
        "one to _STORED_OVERRIDES so the partial-save test covers it."
    )


def test_the_filled_fields_are_exactly_the_request_fields_minus_the_pinned_list():
    """Checked against the hand-pinned ``_NOT_FILLED_WHEN_OMITTED``, not the
    code's own rule, and against the stored model the fill reads by name."""
    from routers.settings import SettingsRequest, _FORM_FIELDS_FILLED_WHEN_OMITTED

    assert _NOT_FILLED_WHEN_OMITTED <= set(SettingsRequest.model_fields)
    assert set(_FORM_FIELDS_FILLED_WHEN_OMITTED) == (
        set(SettingsRequest.model_fields) - _NOT_FILLED_WHEN_OMITTED
    )
    assert "url" in _FORM_FIELDS_FILLED_WHEN_OMITTED
    assert "auth_method" in _FORM_FIELDS_FILLED_WHEN_OMITTED
    missing = sorted(_FORM_FIELDS_FILLED_WHEN_OMITTED - set(config.DispatcharrSettings.model_fields))
    assert missing == []


def _store_every_form_field_off_default() -> tuple[config.DispatcharrSettings, list[str]]:
    fields = _form_fields_without_their_own_omit_handling()
    values = {name: _non_default(name) for name in fields}
    # api_key auth needs a stored key, or the save is (rightly) refused.
    stored = _store(dispatcharr_api_key="<synthetic-stored-key>", **values)
    for name in fields:
        assert getattr(stored, name) != config.DispatcharrSettings.model_fields[name].default, (
            f"stored value for {name} equals its default, so this test could not see a reset"
        )
    return stored, fields


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"date_format": "iso"}], ids=["empty", "one-field"])
async def test_every_omitted_form_field_keeps_its_stored_value(real_settings, body):
    stored, fields = _store_every_form_field_off_default()

    reloaded = await _save(body)

    reset = {
        name: (getattr(reloaded, name), getattr(stored, name))
        for name in fields
        if name not in body and getattr(reloaded, name) != getattr(stored, name)
    }
    assert reset == {}, f"a partial save reset fields it did not send: {reset}"
    assert reloaded.dispatcharr_api_key == "<synthetic-stored-key>"
    if body:
        assert reloaded.date_format == "iso"


@pytest.mark.asyncio
async def test_an_explicitly_sent_field_changes(real_settings):
    _store(theme="dark", stats_poll_interval=30, smtp_port=2525)

    reloaded = await _save({"theme": "light", "stats_poll_interval": 45})

    assert reloaded.theme == "light"
    assert reloaded.stats_poll_interval == 45
    assert reloaded.smtp_port == 2525


@pytest.mark.asyncio
async def test_a_sent_value_equal_to_the_default_is_applied(real_settings):
    """Sending the default is a change, not an omission."""
    _store(theme="light", smtp_port=2525)

    reloaded = await _save({"theme": "dark", "smtp_port": 587})

    assert reloaded.theme == "dark"
    assert reloaded.smtp_port == 587


@pytest.mark.asyncio
async def test_an_omitted_url_keeps_the_stored_server(real_settings):
    """``url`` used to be required, so a client could not save anything without
    restating the Dispatcharr address."""
    _store(url="http://dispatcharr.test:9191", username="admin", password="<synthetic>")

    reloaded = await _save({"theme": "light"})

    assert reloaded.url == "http://dispatcharr.test:9191"
    assert reloaded.username == "admin"
    assert reloaded.password == "<synthetic>"
    assert reloaded.theme == "light"


# ---------------------------------------------------------------------------
# Explicit null keeps its existing meaning.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["theme", "smtp_port", "url", "stream_sort_tie_order"])
async def test_explicit_null_on_a_valued_form_field_is_still_refused(real_settings, name):
    _store(theme="light")

    response = await _post({name: None})

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["stream_sort_strategy", "stream_sort_point_rules"])
async def test_explicit_null_smart_sort_is_still_refused(real_settings, name):
    response = await _post({name: None})

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_explicit_null_on_a_preserve_on_omit_field_still_keeps_the_stored_value(real_settings):
    _store(
        public_base_url="https://ecm.example.com",
        trusted_media_networks=["10.0.0.0/8"],
        m3u_snapshot_days=14,
        use_resdet_for_resolution=True,
        smtp_password="<synthetic-smtp>",
        emby_api_key="<synthetic-emby>",
        disabled_builtin_tags=["country:US"],
    )

    reloaded = await _save({
        "public_base_url": None,
        "trusted_media_networks": None,
        "m3u_snapshot_days": None,
        "use_resdet_for_resolution": None,
        "smtp_password": None,
        "emby_api_key": None,
        "normalization_settings": None,
    })

    assert reloaded.public_base_url == "https://ecm.example.com"
    assert reloaded.trusted_media_networks == ["10.0.0.0/8"]
    assert reloaded.m3u_snapshot_days == 14
    assert reloaded.use_resdet_for_resolution is True
    assert reloaded.smtp_password == "<synthetic-smtp>"
    assert reloaded.emby_api_key == "<synthetic-emby>"
    assert reloaded.disabled_builtin_tags == ["country:US"]


# ---------------------------------------------------------------------------
# Secrets: the empty / omitted "unchanged" convention still holds.
# ---------------------------------------------------------------------------

_SECRETS = {
    "password": "<synthetic-password>",
    "dispatcharr_api_key": "<synthetic-dispatcharr>",
    "smtp_password": "<synthetic-smtp>",
    "emby_api_key": "<synthetic-emby>",
    "plex_token": "<synthetic-plex>",
    "jellyfin_api_key": "<synthetic-jellyfin>",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {name: "" for name in _SECRETS}], ids=["omitted", "empty"])
async def test_secrets_omitted_or_empty_are_unchanged(real_settings, body):
    _store(url="http://dispatcharr.test:9191", username="admin", **_SECRETS)

    reloaded = await _save({**body, "theme": "light"})

    for name, value in _SECRETS.items():
        assert getattr(reloaded, name) == value, name


@pytest.mark.asyncio
async def test_a_sent_secret_is_applied(real_settings):
    _store(**_SECRETS)

    reloaded = await _save({"smtp_password": "<synthetic-new-smtp>"})

    assert reloaded.smtp_password == "<synthetic-new-smtp>"
    assert reloaded.emby_api_key == _SECRETS["emby_api_key"]


# ---------------------------------------------------------------------------
# Cross-field checks with a partial body.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_api_key_install_partial_save_is_not_read_as_switching_to_password(real_settings):
    """The omitted ``auth_method`` used to default to ``password``: a mode
    change, which demands a password the client never meant to send."""
    _store(
        url="http://dispatcharr.test:9191",
        auth_method="api_key",
        dispatcharr_api_key="<synthetic-key>",
    )

    reloaded = await _save({"theme": "light"})

    assert reloaded.auth_method == "api_key"
    assert reloaded.dispatcharr_api_key == "<synthetic-key>"
    assert reloaded.theme == "light"


@pytest.mark.asyncio
async def test_changing_only_the_username_still_requires_the_password(real_settings):
    _store(url="http://dispatcharr.test:9191", username="admin", password="<synthetic>")

    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({"username": "other"})
    assert refused.status_code == 400, refused.text
    assert "Password is required" in refused.json()["detail"]
    assert config.CONFIG_FILE.read_bytes() == before, "a refused save wrote settings"

    accepted = await _save({"username": "other", "password": "<synthetic-new>"})
    assert accepted.username == "other"
    assert accepted.url == "http://dispatcharr.test:9191"


def _api_key_install():
    return _store(
        url="http://dispatcharr.test:9191",
        auth_method="api_key",
        dispatcharr_api_key="<synthetic-stored-key>",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"url": "http://other.test:9191"},
    {"url": "http://other.test:9191", "auth_method": "api_key"},
    {"url": "http://other.test:9191", "dispatcharr_api_key": ""},
], ids=["url-only", "url-and-mode", "url-and-empty-key"])
async def test_api_key_install_changing_the_url_requires_the_key(real_settings, body):
    """The stored key must not follow a URL change to a new host unasked, the
    same way password mode asks for the password again (security review F1)."""
    _api_key_install()
    before = config.CONFIG_FILE.read_bytes()
    rebuild = AsyncMock()

    with patch(
        "routers.settings._rebuild_background_services_after_settings_change", rebuild,
    ):
        refused = await _post(body)

    assert refused.status_code == 400, refused.text
    assert "dispatcharr_api_key" in refused.json()["detail"]
    assert config.CONFIG_FILE.read_bytes() == before, "a refused save wrote settings"
    rebuild.assert_not_called()


@pytest.mark.asyncio
async def test_api_key_install_changing_the_url_with_the_key_is_saved(real_settings):
    _api_key_install()

    with patch("routers.settings.get_cache", return_value=MagicMock()), \
         patch("routers.settings.get_session", return_value=MagicMock()), \
         patch(
             "routers.settings._rebuild_background_services_after_settings_change",
             AsyncMock(),
         ):
        reloaded = await _save({
            "url": "http://other.test:9191",
            "dispatcharr_api_key": "<synthetic-new-key>",
        })

    assert reloaded.url == "http://other.test:9191"
    assert reloaded.dispatcharr_api_key == "<synthetic-new-key>"
    assert reloaded.auth_method == "api_key"


@pytest.mark.asyncio
async def test_a_changed_url_keeps_m3u_history_and_flags_the_markers(real_settings, test_session):
    """Bead rcp3k: a URL change used to delete every M3U snapshot, change row
    and baseline marker, so every provider's next refresh logged its whole
    listing as added. They are kept, and each marker is flagged so the
    account's next capture checks it is the same account (eq3sx's concern,
    a different server reusing the id, is handled there)."""
    from datetime import datetime
    from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot

    _api_key_install()
    test_session.add(M3UAccountBaseline(
        m3u_account_id=3, first_captured_at=datetime.utcnow(), account_name="Alpha TV",
    ))
    test_session.add(M3USnapshot(m3u_account_id=3, snapshot_time=datetime.utcnow(), total_streams=1))
    test_session.add(M3UChangeLog(
        m3u_account_id=3, change_time=datetime.utcnow(),
        change_type="group_added", group_name="Sports", count=1,
    ))
    test_session.commit()

    with patch("routers.settings.get_session", return_value=test_session), \
         patch(
             "routers.settings._rebuild_background_services_after_settings_change",
             AsyncMock(),
         ):
        await _save({
            "url": "http://other.test:9191",
            "dispatcharr_api_key": "<synthetic-new-key>",
        })

    test_session.expire_all()
    [marker] = test_session.query(M3UAccountBaseline).all()
    assert marker.server_changed_at is not None
    assert test_session.query(M3USnapshot).count() == 1
    assert test_session.query(M3UChangeLog).count() == 1


@pytest.mark.asyncio
async def test_api_key_install_resending_the_same_url_needs_no_key(real_settings):
    """The MCP priority tool and the UI's own read-change-write saves send the
    stored URL back unchanged; that is not a URL change."""
    _api_key_install()

    reloaded = await _save({"url": "http://dispatcharr.test:9191", "theme": "light"})

    assert reloaded.theme == "light"
    assert reloaded.dispatcharr_api_key == "<synthetic-stored-key>"


@pytest.mark.asyncio
async def test_an_omitted_url_purges_no_server_data(real_settings):
    """An omitted ``url`` must never read as a change to "" and wipe the eight
    server-tied tables (security review F3a)."""
    _store(url="http://dispatcharr.test:9191", username="admin", password="<synthetic>")
    cache = MagicMock()
    session = MagicMock()

    with patch("routers.settings.get_cache", return_value=cache), \
         patch("routers.settings.get_session", session):
        response = await _post({"theme": "light"})

    assert response.status_code == 200, response.text
    assert response.json()["server_changed"] is False
    cache.clear.assert_not_called()
    session.assert_not_called()
    config.clear_settings_cache()
    assert config.get_settings().url == "http://dispatcharr.test:9191"


@pytest.mark.asyncio
async def test_switching_to_api_key_alone_still_requires_a_key(real_settings):
    _store(url="http://dispatcharr.test:9191", username="admin", password="<synthetic>")

    refused = await _post({"auth_method": "api_key"})

    assert refused.status_code == 400, refused.text
    assert "API key is required" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_a_partial_save_does_not_revalidate_an_omitted_timezone(real_settings):
    """An omitted ``user_timezone`` used to read as a change to "" (UTC)."""
    _store(user_timezone="America/Chicago")

    reloaded = await _save({"theme": "light"})

    assert reloaded.user_timezone == "America/Chicago"


# ---------------------------------------------------------------------------
# The admin gate.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_non_admin_partial_save_is_not_refused_for_fields_it_omitted(real_settings):
    """A non-admin (or the MCP key) partial save was refused 403 because the
    omitted admin-only fields read as changes back to defaults.

    Since bead 69z37 a non-admin may change no field, so the partial save
    here changes nothing, and a partial save that does change one field is
    refused naming that field alone, never the fields it omitted."""
    _store(
        url="http://dispatcharr.test:9191",
        username="admin",
        password="<synthetic>",
        smtp_port=2525,
        smtp_host="mail.example.com",
        emby_enabled=True,
        max_auto_created_channels_per_run=50,
        user_timezone="America/Chicago",
    )

    refused = await _post(
        {"url": "http://dispatcharr.test:9191", "username": "admin", "theme": "light"},
        is_admin=False,
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == (
        "Only an administrator can change this setting: Theme. "
        "Nothing was saved. Ask an ECM administrator to make the change."
    )

    reloaded = await _save(
        {"url": "http://dispatcharr.test:9191", "username": "admin"},
        is_admin=False,
    )

    assert reloaded.theme == "dark"
    assert reloaded.smtp_port == 2525
    assert reloaded.smtp_host == "mail.example.com"
    assert reloaded.emby_enabled is True
    assert reloaded.max_auto_created_channels_per_run == 50


@pytest.mark.asyncio
async def test_non_admin_partial_save_that_changes_an_admin_field_is_still_refused(real_settings):
    _store(smtp_port=2525)

    response = await _post({"smtp_port": 25}, is_admin=False)

    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# Side effects fire only for a sent, changed field.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_omitted_fields_fire_no_side_effects(real_settings):
    _store(
        url="http://dispatcharr.test:9191",
        username="admin",
        password="<synthetic>",
        backend_log_level="DEBUG",
        allow_multi_provider_auto_sync=True,
        parallel_probing_enabled=False,
        max_concurrent_probes=3,
        stream_sort_enabled={"resolution": False},
        black_screen_detection_enabled=True,
        low_fps_threshold=10,
        low_bitrate_threshold=2.0,
        playback_reconnect_threshold=6.0,
        stream_probe_timeout=60,
        deprioritize_failed_streams=False,
    )
    prober = MagicMock()
    cache = MagicMock()
    rebuild = AsyncMock()

    with patch("routers.settings.get_prober", return_value=prober), \
         patch("routers.settings.get_cache", return_value=cache), \
         patch("routers.settings.set_log_level") as set_log_level, \
         patch("routers.settings.journal.log_entry") as log_entry, \
         patch(
             "routers.settings._rebuild_background_services_after_settings_change",
             rebuild,
         ):
        response = await _post({"url": "http://dispatcharr.test:9191", "username": "admin", "theme": "light"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["server_changed"] is False
    assert body["restart_required"] is False
    cache.clear.assert_not_called()
    rebuild.assert_not_called()
    set_log_level.assert_not_called()
    log_entry.assert_not_called()
    prober.update_probing_settings.assert_not_called()
    prober.update_sort_settings.assert_not_called()
    prober.reclassify_unstable_best_effort.assert_not_called()


@pytest.mark.asyncio
async def test_a_sent_changed_field_still_fires_its_side_effect(real_settings):
    _store(backend_log_level="INFO")

    with patch("routers.settings.get_prober", return_value=None), \
         patch("routers.settings.set_log_level") as set_log_level:
        response = await _post({"backend_log_level": "DEBUG"})

    assert response.status_code == 200, response.text
    set_log_level.assert_called_once_with("DEBUG")


# ---------------------------------------------------------------------------
# Nested object: normalization_settings.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_partial_normalization_settings_keeps_the_omitted_half(real_settings):
    _store(
        disabled_builtin_tags=["country:US"],
        custom_normalization_tags=[{"value": "HD", "mode": "suffix"}],
    )

    reloaded = await _save({"normalization_settings": {"customTags": [{"value": "UHD", "mode": "both"}]}})

    assert reloaded.disabled_builtin_tags == ["country:US"]
    assert reloaded.custom_normalization_tags == [{"value": "UHD", "mode": "both"}]

    reloaded = await _save({"normalization_settings": {"disabledBuiltinTags": []}})

    assert reloaded.disabled_builtin_tags == []
    assert reloaded.custom_normalization_tags == [{"value": "UHD", "mode": "both"}]


# ---------------------------------------------------------------------------
# The full-form UI body behaves exactly as before.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_full_form_round_trip_changes_nothing(real_settings, async_client):
    """The UI and MCP pattern: GET the settings, POST the whole blob back."""
    stored, _ = _store_every_form_field_off_default()
    before = stored.model_dump()

    got = await async_client.get("/api/settings")
    assert got.status_code == 200, got.text
    current = got.json()
    reloaded = await _save(current)

    after = reloaded.model_dump()
    drift = {k: (after[k], before[k]) for k in before if after[k] != before[k]}
    assert drift == {}


@pytest.mark.asyncio
async def test_full_form_body_applies_every_field(real_settings, async_client):
    """A full body with every form field set off its default lands as sent.
    (``async_client`` only for its database: the new ``url`` purges the old
    server's data.)"""
    fields = _form_fields_without_their_own_omit_handling()
    body = {name: _non_default(name) for name in fields}
    body["dispatcharr_api_key"] = "<synthetic-sent-key>"

    reloaded = await _save(body)

    wrong = {
        name: (getattr(reloaded, name), body[name])
        for name in fields if getattr(reloaded, name) != body[name]
    }
    assert wrong == {}
    assert reloaded.dispatcharr_api_key == "<synthetic-sent-key>"
