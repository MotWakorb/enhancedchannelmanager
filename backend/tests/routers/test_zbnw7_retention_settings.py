"""M3U snapshot, M3U change-log and client-connection retention windows (bead zbnw7).

The Database Cleanup task prunes ``m3u_snapshots``, ``m3u_change_logs`` and
``unique_client_connections`` by age, reading the windows from the global
settings. Before this bead they had no UI: an operator could only edit
settings.json. These tests pin:

* the defaults (M3U snapshots 30 days, GH #1254 measured ~650 KB a row; the
  other two stay 90);
* the bounds, 1-3650 days, rejected with 422 on the settings endpoint and
  clamped (never invalidating the whole settings file) when read from disk;
* a round trip of all three through ``POST /api/settings`` and
  ``GET /api/settings`` with real persistence;
* that changing them is an admin action, like the other install-wide knobs.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

import config

RETENTION_FIELDS = (
    "m3u_snapshot_days",
    "m3u_change_log_days",
    "unique_client_connection_days",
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


async def _request(method: str, payload: dict | None = None, *, admin: bool = True):
    from fastapi import FastAPI
    from routers import settings

    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[settings._resolve_settings_admin] = lambda: admin
    with patch("routers.settings._has_enabled_alert_method", return_value=False):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            if method == "GET":
                return await client.get("/api/settings")
            return await client.post("/api/settings", json=payload)


def test_m3u_snapshot_default_is_30_days_and_the_others_stay_90():
    defaults = config.DispatcharrSettings()
    assert defaults.m3u_snapshot_days == 30
    assert defaults.m3u_change_log_days == 90
    assert defaults.unique_client_connection_days == 90


@pytest.mark.parametrize("field", RETENTION_FIELDS)
@pytest.mark.parametrize(
    "stored, loaded",
    [(0, 1), (-5, 1), (1, 1), (3650, 3650), (3651, 3650), (10**9, 3650)],
)
def test_a_stored_value_outside_the_bounds_is_clamped(field, stored, loaded):
    """A hand-edited settings.json must not wipe a table (0 or a negative
    puts the cutoff at or after now) or make the whole file invalid."""
    assert getattr(config.DispatcharrSettings(**{field: stored}), field) == loaded


@pytest.mark.parametrize("field", RETENTION_FIELDS)
@pytest.mark.parametrize("stored", ["abc", None, 2.5, True])
def test_an_unreadable_stored_value_falls_back_to_the_default(field, stored):
    default = config.DispatcharrSettings.model_fields[field].default
    assert getattr(config.DispatcharrSettings(**{field: stored}), field) == default


def test_an_out_of_range_value_on_disk_keeps_the_rest_of_the_settings(real_settings):
    config.CONFIG_FILE.write_text(json.dumps({
        "url": "", "theme": "light", "m3u_snapshot_days": 0,
    }))
    config.clear_settings_cache()

    loaded = config.get_settings()

    assert loaded.theme == "light"
    assert loaded.m3u_snapshot_days == 1


@pytest.mark.asyncio
async def test_the_three_windows_round_trip_through_the_settings_endpoint(real_settings):
    config.save_settings(config.DispatcharrSettings())
    config.clear_settings_cache()

    response = await _request("POST", {
        "url": "",
        "m3u_snapshot_days": 14,
        "m3u_change_log_days": 60,
        "unique_client_connection_days": 365,
    })
    assert response.status_code == 200, response.text

    config.clear_settings_cache()
    reloaded = config.get_settings()
    assert reloaded.m3u_snapshot_days == 14
    assert reloaded.m3u_change_log_days == 60
    assert reloaded.unique_client_connection_days == 365
    on_disk = json.loads(config.CONFIG_FILE.read_text())
    assert on_disk["m3u_snapshot_days"] == 14

    got = await _request("GET")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["m3u_snapshot_days"] == 14
    assert body["m3u_change_log_days"] == 60
    assert body["unique_client_connection_days"] == 365


@pytest.mark.asyncio
async def test_a_save_that_omits_them_keeps_the_stored_values(real_settings):
    config.save_settings(config.DispatcharrSettings(
        m3u_snapshot_days=7, m3u_change_log_days=8, unique_client_connection_days=9,
    ))
    config.clear_settings_cache()

    response = await _request("POST", {"url": "", "theme": "light"})
    assert response.status_code == 200, response.text

    config.clear_settings_cache()
    reloaded = config.get_settings()
    assert (reloaded.m3u_snapshot_days, reloaded.m3u_change_log_days,
            reloaded.unique_client_connection_days) == (7, 8, 9)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", RETENTION_FIELDS)
@pytest.mark.parametrize("value", [0, -1, 3651, 2.5, "ten", "30", True])
async def test_the_endpoint_rejects_a_value_outside_1_to_3650(real_settings, field, value):
    config.save_settings(config.DispatcharrSettings(**{field: 45}))
    config.clear_settings_cache()

    response = await _request("POST", {"url": "", field: value})

    assert response.status_code == 422, response.text
    config.clear_settings_cache()
    assert getattr(config.get_settings(), field) == 45


@pytest.mark.asyncio
@pytest.mark.parametrize("field", RETENTION_FIELDS)
async def test_changing_a_window_is_an_admin_action(real_settings, field):
    config.save_settings(config.DispatcharrSettings(**{field: 45}))
    config.clear_settings_cache()

    refused = await _request("POST", {"url": "", field: 46}, admin=False)
    assert refused.status_code == 403, refused.text

    # Echoing the stored value back (the UI posts the whole settings blob)
    # is not a change, so a non-admin can still save their own preferences.
    unchanged = await _request("POST", {"url": "", "theme": "light", field: 45}, admin=False)
    assert unchanged.status_code == 200, unchanged.text
