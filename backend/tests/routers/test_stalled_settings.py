"""GH-1056: the deprioritize_stalled setting persists, applies live, and survives omission."""

from unittest.mock import MagicMock, patch

import pytest

import config
from stream_prober import StreamProber


@pytest.mark.asyncio
async def test_settings_persist_live_apply_and_preserve_on_omit(async_client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / config.MCP_KEY_FILENAME)
    config.clear_settings_cache()
    config.save_settings(config.DispatcharrSettings())
    prober = StreamProber(MagicMock())
    # Off by default (M1): the stall rule is throughput-based.
    assert config.DispatcharrSettings().deprioritize_stalled is False
    assert prober._sort_settings_snapshot()["deprioritize_stalled"] is False
    try:
        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=prober):
            response = await async_client.post("/api/settings", json={
                "url": "", "username": "", "deprioritize_stalled": True})
            assert response.status_code == 200, response.text
            assert prober._sort_settings_snapshot()["deprioritize_stalled"] is True
            # A client that does not know the field leaves it as stored.
            response = await async_client.post("/api/settings", json={"url": "", "username": ""})
            assert response.status_code == 200, response.text
            assert prober._sort_settings_snapshot()["deprioritize_stalled"] is True
        config.clear_settings_cache()
        with patch("routers.settings._has_discord_alert_method", return_value=False):
            response = await async_client.get("/api/settings")
        assert response.status_code == 200
        body = response.json()
        assert body["deprioritize_stalled"] is True
        assert body["failed_stream_sort_order"][-1] == "stalled"
    finally:
        config.clear_settings_cache()
