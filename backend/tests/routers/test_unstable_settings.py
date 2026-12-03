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
    reclassified = []
    prober.reclassify_unstable = lambda: reclassified.append(prober.playback_reconnect_threshold)
    try:
        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=prober):
            response = await async_client.post("/api/settings", json={"url": "", "username": "",
                "playback_reconnect_threshold": 12.5, "playback_start_failure_threshold": 3, "deprioritize_unstable": True,
                "failed_stream_sort_order": ["unstable", "failed", "black_screen", "low_fps", "low_bitrate"]})
            assert response.status_code == 200, response.text
            assert prober.playback_reconnect_threshold == 12.5
            assert prober.playback_start_failure_threshold == 3
            assert reclassified == [12.5]
            assert prober._sort_settings_snapshot()["deprioritize_unstable"] is True
            response = await async_client.post("/api/settings", json={"url": "", "username": ""})
            assert response.status_code == 200, response.text
            assert reclassified == [12.5]
        config.clear_settings_cache()
        with patch("routers.settings._has_discord_alert_method", return_value=False):
            response = await async_client.get("/api/settings")
        assert response.status_code == 200
        body = response.json()
        assert body["playback_reconnect_threshold"] == 12.5
        assert body["playback_start_failure_threshold"] == 3
        assert body["deprioritize_unstable"] is True
        assert body["failed_stream_sort_order"] == ["unstable", "failed", "black_screen", "low_fps", "low_bitrate", "stalled"]
    finally:
        config.clear_settings_cache()


def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path)
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / config.MCP_KEY_FILENAME)
    config.clear_settings_cache()
    config.save_settings(config.DispatcharrSettings())


@pytest.mark.asyncio
async def test_reclassify_failure_does_not_fail_the_save_or_skip_live_updates(
    async_client, tmp_path, monkeypatch, caplog,
):
    """Review round 1, M1: re-classification is best-effort and runs last.

    A database error used to surface as a 500 after the settings were already
    saved, and skipped the remaining live prober updates.
    """
    _isolated_settings(tmp_path, monkeypatch)
    prober = StreamProber(MagicMock())
    seen_at_reclassify = {}

    def broken_reclassify():
        seen_at_reclassify.update(
            probe_timeout=prober.probe_timeout, auto_reorder=prober.auto_reorder_after_probe,
            retry_count=prober.probe_retry_count,
        )
        raise RuntimeError("database is locked; see http://user:secret@db.invalid/")

    prober.reclassify_unstable = broken_reclassify
    try:
        with patch("routers.settings.reset_client"), patch("routers.settings.get_prober", return_value=prober):
            response = await async_client.post("/api/settings", json={
                "url": "", "username": "",
                "playback_reconnect_threshold": 9.0,
                "stream_probe_timeout": 77,
                "auto_reorder_after_probe": True,
                "probe_retry_count": 4,
            })
        assert response.status_code == 200, response.text
        assert prober.playback_reconnect_threshold == 9.0
        assert prober.probe_timeout == 77
        assert prober.auto_reorder_after_probe is True
        assert prober.probe_retry_count == 4
        # It ran after the other in-memory updates.
        assert seen_at_reclassify == {"probe_timeout": 77, "auto_reorder": True, "retry_count": 4}
        assert "Failed to reclassify unstable streams" in caplog.text
        assert "secret" not in caplog.text
    finally:
        config.clear_settings_cache()


def test_best_effort_reclassify_logs_and_returns_none_on_db_error(monkeypatch, caplog):
    import stream_prober

    def broken_session():
        raise RuntimeError("no database behind http://user:secret@db.invalid/")

    monkeypatch.setattr(stream_prober, "get_session", broken_session)
    prober = StreamProber(MagicMock())
    assert prober.reclassify_unstable_best_effort() is None
    assert "Failed to reclassify unstable streams" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_prober_start_reclassifies_with_current_thresholds(monkeypatch):
    """The stored verdict self-repairs whenever a prober starts (startup, service restart)."""
    prober = StreamProber(MagicMock(), playback_reconnect_threshold=7.0)
    seen = []
    prober.reclassify_unstable = lambda: seen.append(prober.playback_reconnect_threshold) or 0
    monkeypatch.setattr("stream_prober.check_ffprobe_available", lambda: False)
    await prober.start()
    assert seen == [7.0]


def test_ensure_prober_creation_reclassifies(monkeypatch):
    import stream_prober

    settings = config.DispatcharrSettings(playback_reconnect_threshold=6.0)
    monkeypatch.setattr(config.DispatcharrSettings, "is_configured", lambda self: True)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr("dispatcharr_client.get_client", lambda: MagicMock())
    monkeypatch.setattr(stream_prober, "_prober", None)
    seen = []
    monkeypatch.setattr(StreamProber, "reclassify_unstable",
                        lambda self: seen.append(self.playback_reconnect_threshold) or 0)

    prober = stream_prober.ensure_prober()

    assert prober is not None
    assert seen == [6.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [0, -1, "NaN", "Infinity", None])
async def test_invalid_threshold_rejected_by_api(async_client, threshold):
    response = await async_client.post("/api/settings", json={"url": "", "username": "", "playback_reconnect_threshold": threshold})
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [0, -1, None])
async def test_invalid_start_failure_threshold_rejected_by_api(async_client, threshold):
    response = await async_client.post("/api/settings", json={"url": "", "username": "", "playback_start_failure_threshold": threshold})
    assert response.status_code == 422
