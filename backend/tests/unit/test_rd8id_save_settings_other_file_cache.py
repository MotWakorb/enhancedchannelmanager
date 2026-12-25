"""Saving settings to another file leaves the live settings cache alone (bead rd8id).

Before: ``config.save_settings(settings, settings_file=other)`` wrote ``other``
and then replaced ``config._cached_settings`` with what it wrote, so every later
``get_settings()`` in the process returned the other file's settings
(credentials included) while ``settings.json`` on disk still held the live
ones. Now the cache is replaced only when the target is the live
``CONFIG_FILE`` or is omitted.

Layer: ``config`` module, real file writes in a private directory.
"""
import json

import pytest

import config


@pytest.fixture
def live(monkeypatch, tmp_path):
    """Point config at a private directory holding a live settings.json."""
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", settings_file)
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "api-key")
    monkeypatch.setattr(config, "_cached_settings", None)
    monkeypatch.setattr(config, "_cached_mcp_authority_signature", None)
    (tmp_path / "api-key").write_text("\n")
    (tmp_path / "api-key").chmod(0o600)
    config.save_settings(config.DispatcharrSettings(
        url="http://live.example:9191", username="live-user", user_timezone="Europe/Paris",
    ))
    yield settings_file
    config.clear_settings_cache()


def _other_settings():
    return config.DispatcharrSettings(
        url="http://other.example:9191", username="other-user", user_timezone="Asia/Tokyo",
    )


def test_saving_to_another_file_keeps_the_live_cache(live, tmp_path):
    assert config.get_settings().username == "live-user"
    other = tmp_path / "elsewhere" / "settings.json"

    config.save_settings(_other_settings(), settings_file=other)

    assert json.loads(other.read_text())["username"] == "other-user"
    current = config.get_settings()
    assert (current.username, current.url, current.user_timezone) == (
        "live-user", "http://live.example:9191", "Europe/Paris",
    )


def test_saving_to_another_file_with_an_empty_cache_loads_the_live_file(live, tmp_path):
    config.clear_settings_cache()

    config.save_settings(_other_settings(), settings_file=tmp_path / "other.json")

    assert config._cached_settings is None
    assert config.get_settings().username == "live-user"


def test_saving_to_the_live_file_by_name_replaces_the_cache(live):
    """The restore path passes ``settings_file=CONFIG_FILE`` explicitly."""
    config.save_settings(_other_settings(), settings_file=config.CONFIG_FILE)
    assert config._cached_settings is not None
    assert config._cached_settings.username == "other-user"


def test_another_spelling_of_the_live_file_replaces_the_cache(live, tmp_path):
    (tmp_path / "sub").mkdir()
    config.save_settings(_other_settings(), settings_file=tmp_path / "sub" / ".." / "settings.json")
    assert config._cached_settings is not None
    assert config._cached_settings.username == "other-user"
    assert json.loads(live.read_text())["username"] == "other-user"


def test_saving_without_a_file_replaces_the_cache(live):
    config.save_settings(_other_settings())
    assert config._cached_settings.username == "other-user"
