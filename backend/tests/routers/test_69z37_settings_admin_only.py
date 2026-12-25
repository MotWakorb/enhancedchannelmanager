"""Every install-wide setting is admin-only for writes (enhancedchannelmanager-69z37).

ECM keeps one settings blob for the whole install: a value a user saves is the
value every user sees, so no ``SettingsRequest`` field is a per-user
preference. The non-admin allow-list is therefore empty, and a non-admin (or
the MCP service principal) changing any field is refused with 403. The
refusal names each refused setting by its label in the Settings UI.

Reads are unchanged and are covered elsewhere.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import settings_field_labels
from routers import settings as settings_mod

FIELDS = list(settings_mod.SettingsRequest.model_fields)
PROTECTED = set(settings_mod._ADMIN_ONLY_PROTECTED_FIELDS)
CHANGED = "69z37-changed-value"

# The thirteen install-wide fields the bead names.
NAMED_IN_BEAD = (
    "trusted_media_networks",
    "backend_log_level",
    "stream_user_agent",
    "push_stream_stats_to_dispatcharr",
    "telemetry_client_errors_enabled",
    "show_stream_urls",
    "hide_m3u_urls",
    "hide_epg_urls",
    "max_concurrent_probes",
    "parallel_probing_enabled",
    "stream_probe_schedule_time",
    "stream_fetch_page_limit",
    "stats_poll_interval",
)


STORED_TAGS = [{"value": "HD", "mode": "suffix"}]


def _stored(field: str):
    if field == "normalization_settings":
        # The echo the Settings UI sends: what GET returns for the two
        # stored attributes below.
        return settings_mod.NormalizationSettings(
            disabledBuiltinTags=["country:US"],
            customTags=[settings_mod.NormalizationTag(value="HD", mode="suffix")],
        )
    return "stored-" + field


def _changed(field: str):
    if field == "normalization_settings":
        return settings_mod.NormalizationSettings(disabledBuiltinTags=["country:UK"])
    return CHANGED


def _current() -> SimpleNamespace:
    attrs = {
        settings_mod._ADMIN_ONLY_SETTINGS_FIELDS.get(f, f): _stored(f)
        for f in FIELDS
        if f != "normalization_settings"
    }
    attrs["disabled_builtin_tags"] = ["country:US"]
    attrs["custom_normalization_tags"] = list(STORED_TAGS)
    return SimpleNamespace(**attrs)


def _request(**changes):
    values = {f: ("" if f in PROTECTED else _stored(f)) for f in FIELDS}
    values.update(changes)
    return settings_mod.SettingsRequest.model_construct(**values)


def _refusal(**changes) -> HTTPException:
    with pytest.raises(HTTPException) as info:
        settings_mod._assert_admin_for_changed_fields(_request(**changes), _current(), False)
    return info.value


def test_the_non_admin_allow_list_is_empty():
    """No settings field affects only the user who saves it, so none stays open."""
    assert settings_mod._NON_ADMIN_SETTINGS_FIELDS == frozenset()


@pytest.mark.parametrize("field", NAMED_IN_BEAD)
def test_each_field_named_in_the_bead_is_refused_to_a_non_admin(field):
    assert _refusal(**{field: CHANGED}).status_code == 403


@pytest.mark.parametrize("field", sorted(set(FIELDS) - PROTECTED))
def test_a_non_admin_may_change_no_settings_field(field):
    assert _refusal(**{field: _changed(field)}).status_code == 403


@pytest.mark.parametrize("field", sorted(PROTECTED))
def test_a_non_admin_may_supply_no_credential(field):
    assert _refusal(**{field: "secret-value"}).status_code == 403


def test_a_changed_custom_normalization_tag_is_refused():
    changed = settings_mod.NormalizationSettings(
        disabledBuiltinTags=["country:US"],
        customTags=[settings_mod.NormalizationTag(value="HD", mode="prefix")],
    )
    detail = _refusal(normalization_settings=changed).detail
    assert "Normalization settings" in detail


def test_an_omitted_normalization_half_is_no_change():
    """As on the write path (xb9i7), an omitted half keeps its stored value."""
    only_tags = settings_mod.NormalizationSettings(
        customTags=[settings_mod.NormalizationTag(value="HD", mode="suffix")],
    )
    settings_mod._assert_admin_for_changed_fields(
        _request(normalization_settings=only_tags), _current(), False
    )
    settings_mod._assert_admin_for_changed_fields(
        _request(normalization_settings=None), _current(), False
    )


def test_a_stored_tag_without_a_mode_matches_its_echo():
    """GET reports a mode-less stored tag as mode "both"; echoing that is no change."""
    current = _current()
    current.custom_normalization_tags = [{"value": "HD"}]
    echo = settings_mod.NormalizationSettings(
        disabledBuiltinTags=["country:US"],
        customTags=[settings_mod.NormalizationTag(value="HD", mode="both")],
    )
    settings_mod._assert_admin_for_changed_fields(
        _request(normalization_settings=echo), current, False
    )


@pytest.mark.parametrize("field", ["theme", "date_format", "frontend_log_level"])
def test_former_display_preferences_are_refused_too(field):
    """Theme and date format are stored install-wide like everything else."""
    assert _refusal(**{field: CHANGED}).status_code == 403


@pytest.mark.parametrize("field", FIELDS)
def test_an_admin_may_change_every_field(field):
    value = _changed(field) if field not in PROTECTED else "secret-value"
    settings_mod._assert_admin_for_changed_fields(_request(**{field: value}), _current(), True)


def test_a_non_admin_echo_of_the_stored_values_still_passes():
    """Nothing changes, so nothing is refused: the gate is about writes."""
    settings_mod._assert_admin_for_changed_fields(_request(), _current(), False)


def test_every_settings_field_has_a_ui_label():
    """The refusal never has to fall back to an internal field id."""
    missing = [f for f in FIELDS if f not in settings_field_labels.SETTINGS_FIELD_LABELS]
    assert not missing, (
        "add a Settings UI label for these SettingsRequest fields to "
        "backend/settings_field_labels.py: %s" % missing
    )


def test_no_label_names_a_field_that_does_not_exist():
    extra = set(settings_field_labels.SETTINGS_FIELD_LABELS) - set(FIELDS)
    assert not extra, sorted(extra)


def test_the_refusal_names_the_refused_settings_by_their_ui_labels():
    detail = _refusal(theme=CHANGED, trusted_media_networks=CHANGED).detail
    assert "Theme" in detail
    assert "Trusted media/proxy networks" in detail
    assert "trusted_media_networks" not in detail
    assert "administrator" in detail
    assert "Nothing was saved" in detail


def test_the_refusal_names_only_the_settings_that_changed():
    detail = _refusal(hide_epg_urls=CHANGED).detail
    assert "Hide EPG URLs" in detail
    assert "Hide M3U URLs" not in detail
    assert "Theme" not in detail


def test_a_refused_credential_is_named_without_its_value():
    detail = _refusal(emby_api_key="leaked-secret-value").detail
    assert "Emby API key" in detail
    assert "leaked-secret-value" not in detail


def test_the_two_dispatcharr_key_fields_are_named_once():
    detail = _refusal(dispatcharr_api_key="k1", api_key="k1").detail
    assert detail.count("Dispatcharr API key") == 1


def test_an_unlabelled_field_falls_back_to_its_id(monkeypatch):
    monkeypatch.delitem(settings_field_labels.SETTINGS_FIELD_LABELS, "theme")
    assert "theme" in _refusal(theme=CHANGED).detail


# ---------------------------------------------------------------------------
# Through the real endpoint and real settings persistence.
# ---------------------------------------------------------------------------

@pytest.fixture
def real_settings(monkeypatch, tmp_path):
    import config

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "mcp" / "api-key")
    (tmp_path / "mcp").mkdir(mode=0o700)
    config.clear_settings_cache()
    yield config
    config.clear_settings_cache()


async def _call(method: str, *, is_admin: bool, payload: dict | None = None):
    import httpx
    from fastapi import FastAPI

    import config

    app = FastAPI()
    app.include_router(settings_mod.router)
    app.dependency_overrides[settings_mod._resolve_settings_admin] = lambda: is_admin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.request(method, "/api/settings", json=payload)
    config.clear_settings_cache()
    return response


# Non-default values for the fields a non-admin could change before 69z37,
# including the ones whose stored shape differs from the request shape.
_CONFIGURED = {
    "theme": "light",
    "date_format": "iso",
    "trusted_media_networks": ["10.0.0.0/8"],
    "backend_log_level": "DEBUG",
    "stream_user_agent": "chrome",
    "show_stream_urls": False,
    "hide_m3u_urls": True,
    "max_concurrent_probes": 3,
    "stream_probe_schedule_time": "04:30",
    "stats_poll_interval": 20,
    "m3u_account_priorities": {"7": 5},
    "linked_m3u_accounts": [[1, 2]],
    "default_channel_profile_ids": [3],
    "stream_sort_strategy": "points",
    "stream_sort_point_rules": [
        {"criterion": "bitrate", "operator": "gte", "value": 4000, "points": 2}
    ],
    "disabled_builtin_tags": ["country:US"],
    "custom_normalization_tags": [{"value": "HD"}],
}


@pytest.mark.asyncio
async def test_a_non_admin_read_then_post_of_a_configured_install_is_not_refused(real_settings):
    """Every field the GET returns compares equal to what is stored, so an
    unedited round trip is never mistaken for a change."""
    config = real_settings
    config.save_settings(config.DispatcharrSettings(**_CONFIGURED))
    config.clear_settings_cache()

    read = await _call("GET", is_admin=False)
    assert read.status_code == 200, read.text
    echoed = await _call("POST", is_admin=False, payload=read.json())

    assert echoed.status_code == 200, echoed.text
    stored = config.get_settings()
    for field, value in _CONFIGURED.items():
        if field == "stream_sort_point_rules":
            continue
        if field == "custom_normalization_tags":
            value = [{"value": "HD", "mode": "both"}]
        assert getattr(stored, field) == value, field


@pytest.mark.asyncio
async def test_a_non_admin_change_through_the_endpoint_is_refused_and_not_written(real_settings):
    config = real_settings
    config.save_settings(config.DispatcharrSettings(**_CONFIGURED))
    config.clear_settings_cache()
    before = config.CONFIG_FILE.read_bytes()

    read = await _call("GET", is_admin=False)
    body = {**read.json(), "stats_poll_interval": 60, "hide_epg_urls": True}
    refused = await _call("POST", is_admin=False, payload=body)

    assert refused.status_code == 403
    assert refused.json()["detail"] == (
        "Only an administrator can change these settings: Hide EPG URLs, "
        "Statistics poll interval (seconds). Nothing was saved. Ask an ECM "
        "administrator to make the change."
    )
    assert config.CONFIG_FILE.read_bytes() == before

    accepted = await _call("POST", is_admin=True, payload=body)
    assert accepted.status_code == 200, accepted.text
    assert config.get_settings().stats_poll_interval == 60
