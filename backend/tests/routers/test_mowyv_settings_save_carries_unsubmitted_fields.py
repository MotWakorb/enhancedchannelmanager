"""A Settings save keeps every setting the form has no input for (bead mowyv, GH #1253).

``POST /api/settings`` rebuilds ``DispatcharrSettings`` from the request. Fields
the request model does not carry used to be preserved one by one, so any field
nobody remembered was silently reset to its default on every Save: the M3U
snapshot, M3U change-log and unique-client-connection retention windows went
back to 90 days, the Channel Pipeline auto-run circuit breaker re-armed, and
the MCP bulk-operation caps and auto-creation snapshot retention reset.

These tests go through real settings persistence and reload. The generic test
derives its field list from the two models, so a setting added later without a
form input is covered the day it is added.
"""
from __future__ import annotations

import typing

import httpx
import pytest

import config


# A value for each no-form field whose type the generator below cannot invent
# a valid non-default for.
_OVERRIDES = {
    "ssrf_outbound_mode": "public_only",
    "custom_normalization_tags": [{"value": "carried", "mode": "suffix"}],
    "event_sync_team_aliases": [{"canonical": "Carried FC", "aliases": ["Carried"]}],
    "stream_warning_excluded_groups": [{"id": 12, "name": "Carried Events"}],
    "stream_warning_exclusions_dropped": [{"id": 9, "name": "Carried Old", "reason": "gone"}],
    "last_m3u_refresh_completed_at": "2026-10-01T00:00:00",
    "last_auto_creation_consumed_refresh_at": "2026-09-30T00:00:00",
    "discord_webhook_url": "https://discord.example/api/webhooks/1/carried",
}

# The MCP key's authority is its own file, which save_settings re-reads; it is
# never taken from the model being saved.
_AUTHORITY_MANAGED = {"mcp_api_key"}


def _no_form_fields() -> list[str]:
    from routers.settings import SettingsRequest

    return [
        name for name in config.DispatcharrSettings.model_fields
        if name not in SettingsRequest.model_fields and name not in _AUTHORITY_MANAGED
    ]


def _non_default(name: str):
    if name in _OVERRIDES:
        return _OVERRIDES[name]
    field = config.DispatcharrSettings.model_fields[name]
    annotation, default = field.annotation, field.default
    if annotation is bool:
        return not default
    if annotation is int:
        return default + 7
    if annotation is str:
        return f"carried-{name}"
    if typing.get_origin(annotation) is list and typing.get_args(annotation) == (str,):
        return ["carried"]
    pytest.fail(
        f"No test value for the settings field {name!r} ({annotation}). Add one to "
        "_OVERRIDES so the carry-over test covers it."
    )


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


async def _save(payload: dict):
    from fastapi import FastAPI
    from routers import settings

    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[settings._resolve_settings_admin] = lambda: True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await client.post("/api/settings", json=payload)
    assert response.status_code == 200, response.text
    config.clear_settings_cache()
    return config.get_settings()


@pytest.mark.asyncio
async def test_retention_windows_survive_a_settings_save(real_settings):
    """The reported case: 14-day retention set in settings.json, then any Save.

    Since bead zbnw7 these three are request fields (the Database Cleanup
    task edits them), so the generic test below no longer lists them; this
    one keeps pinning that a save which omits them keeps the stored values."""
    config.save_settings(config.DispatcharrSettings(
        m3u_snapshot_days=14, m3u_change_log_days=14, unique_client_connection_days=21,
    ))
    config.clear_settings_cache()

    reloaded = await _save({"url": "", "theme": "light"})

    assert reloaded.theme == "light"
    assert reloaded.m3u_snapshot_days == 14
    assert reloaded.m3u_change_log_days == 14
    assert reloaded.unique_client_connection_days == 21


@pytest.mark.asyncio
async def test_every_setting_without_a_form_input_survives_a_settings_save(real_settings):
    fields = _no_form_fields()
    values = {name: _non_default(name) for name in fields}
    stored = config.DispatcharrSettings(**values)
    for name in fields:
        assert getattr(stored, name) != config.DispatcharrSettings.model_fields[name].default, (
            f"test value for {name} equals its default, so this test could not see a reset"
        )
    config.save_settings(stored)
    config.clear_settings_cache()

    reloaded = await _save({"url": "", "theme": "light"})

    reset = {
        name: (getattr(reloaded, name), values[name])
        for name in fields if getattr(reloaded, name) != getattr(stored, name)
    }
    assert reset == {}, f"a Settings save reset fields it has no input for: {reset}"


@pytest.mark.asyncio
async def test_a_submitted_value_still_wins(real_settings):
    """Carrying stored values over must not shadow what the form sends."""
    config.save_settings(config.DispatcharrSettings(theme="dark", stats_poll_interval=30))
    config.clear_settings_cache()

    reloaded = await _save({"url": "", "theme": "light", "stats_poll_interval": 45})

    assert reloaded.theme == "light"
    assert reloaded.stats_poll_interval == 45


@pytest.mark.asyncio
async def test_the_legacy_api_key_is_rewritten_from_the_canonical_field(real_settings):
    """``api_key`` is the retired alias of ``dispatcharr_api_key`` (bd-jmi1c).
    It is the one field not carried over: a save rewrites it from the canonical
    field, exactly as before, so a stale copy on disk does not survive."""
    import json

    from routers import settings as settings_router

    assert settings_router._SETTINGS_NOT_CARRIED_OVER == frozenset({"api_key"})
    config.CONFIG_FILE.write_text(json.dumps({
        "url": "",
        "dispatcharr_api_key": "<synthetic-canonical-value>",
        "api_key": "<synthetic-stale-legacy-value>",
    }))
    config.clear_settings_cache()

    reloaded = await _save({"url": "", "theme": "light"})

    assert reloaded.dispatcharr_api_key == "<synthetic-canonical-value>"
    assert reloaded.api_key == "<synthetic-canonical-value>"
