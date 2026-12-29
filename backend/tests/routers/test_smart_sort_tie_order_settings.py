"""Bead ghevq: ``stream_sort_tie_order`` through GET/POST /api/settings.

Persists, reaches the running prober without a restart, survives a client
that omits it, and refuses an unknown value or null.
"""

from unittest.mock import MagicMock, patch

import pytest

import config
from stream_prober import StreamProber


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / config.MCP_KEY_FILENAME)
    config.clear_settings_cache()
    config.save_settings(config.DispatcharrSettings())


@pytest.mark.asyncio
async def test_tie_order_persists_applies_live_and_survives_omission(async_client, tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    prober = StreamProber(MagicMock())
    assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "current_order"
    try:
        with patch("routers.settings._has_discord_alert_method", return_value=False):
            response = await async_client.get("/api/settings")
        assert response.status_code == 200
        assert response.json()["stream_sort_tie_order"] == "current_order"

        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=prober):
            response = await async_client.post("/api/settings", json={
                "url": "", "username": "", "stream_sort_tie_order": "stream_id"})
            assert response.status_code == 200, response.text
            assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "stream_id"
            # A client that does not know the field leaves it as stored.
            response = await async_client.post("/api/settings", json={"url": "", "username": ""})
            assert response.status_code == 200, response.text
            assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "stream_id"
        config.clear_settings_cache()
        assert config.get_settings().stream_sort_tie_order == "stream_id"
        with patch("routers.settings._has_discord_alert_method", return_value=False):
            response = await async_client.get("/api/settings")
        assert response.json()["stream_sort_tie_order"] == "stream_id"

        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=prober):
            response = await async_client.post("/api/settings", json={
                "url": "", "username": "", "stream_sort_tie_order": "current_order"})
        assert response.status_code == 200, response.text
        assert prober._sort_settings_snapshot()["stream_sort_tie_order"] == "current_order"
    finally:
        config.clear_settings_cache()


@pytest.mark.parametrize("bad", ["random", None, 1])
@pytest.mark.asyncio
async def test_unknown_or_null_tie_order_is_refused(async_client, tmp_path, monkeypatch, bad):
    _isolate(tmp_path, monkeypatch)
    try:
        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=None):
            response = await async_client.post("/api/settings", json={
                "url": "", "username": "", "stream_sort_tie_order": bad})
        assert response.status_code == 422, response.text
        config.clear_settings_cache()
        assert config.get_settings().stream_sort_tie_order == "current_order"
    finally:
        config.clear_settings_cache()
