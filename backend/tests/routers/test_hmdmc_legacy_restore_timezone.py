"""The legacy restores never write a timezone ECM would refuse on save (bead hmdmc).

Two restore paths besides DBAS carry ECM's ``settings.json``: the legacy ZIP
backup (``_restore_from_zip``) and the YAML import (``_restore_settings``).
Both wrote ``user_timezone`` straight from the archive. Like the DBAS importer,
they now restore a name that fails the accepted-name rule
(:func:`operator_time.is_accepted_timezone_name`) as empty, which means UTC,
and tell the operator through the path's own channel: the ZIP restore's
``notices``, the YAML restore's ``warnings``.

The ZIP archive is produced by the real standard-backup producer and restored
with the real ``_restore_from_zip`` (the #1027 harness in
``test_8hatb_pre_change_zip_restore_alert_methods``).
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from config import DispatcharrSettings
from routers import backup as backup_mod
from tests.routers.test_8hatb_pre_change_zip_restore_alert_methods import (
    _restore,
    _rewrite_archive,
    _standard_archive,
)


def _zip_restore(tmp_path, archived_timezone):
    archive = _rewrite_archive(
        _standard_archive(tmp_path),
        settings_update={"user_timezone": archived_timezone, "stats_poll_interval": 37},
    )
    _, notices = _restore(tmp_path, archive, live_rows=[])
    restored = json.loads((tmp_path / "live" / "settings.json").read_text())
    return restored, notices


def _timezone_texts(texts):
    return [t for t in texts if "timezone" in t.lower()]


@pytest.mark.parametrize("bad", ["america/chicago", "Factory"])
def test_zip_restore_writes_an_invalid_timezone_as_utc_and_says_so(tmp_path, bad):
    restored, notices = _zip_restore(tmp_path, bad)

    assert restored["user_timezone"] == ""
    assert restored["stats_poll_interval"] == 37  # the rest still restores
    (notice,) = _timezone_texts(notices)
    assert repr(bad) in notice
    assert "UTC" in notice


def test_zip_restore_keeps_an_accepted_timezone_without_a_notice(tmp_path):
    restored, notices = _zip_restore(tmp_path, "America/Chicago")

    assert restored["user_timezone"] == "America/Chicago"
    assert _timezone_texts(notices) == []


def _yaml_restore(current_timezone, archived):
    current = DispatcharrSettings(user_timezone=current_timezone)
    with (
        patch.object(backup_mod, "get_settings", return_value=current),
        patch.object(backup_mod, "save_settings") as save,
        patch.object(backup_mod, "clear_settings_cache"),
        patch("notification_migration.migrate_after_settings_restore"),
    ):
        result = backup_mod._restore_settings(archived)
    return save.call_args[0][0], result["warnings"]


@pytest.mark.parametrize("bad", ["america/chicago", "Factory", 5])
def test_yaml_restore_writes_an_invalid_timezone_as_utc_and_warns(bad):
    saved, warnings = _yaml_restore(
        "Europe/London", {"user_timezone": bad, "stats_poll_interval": 37}
    )

    assert saved.user_timezone == ""
    assert saved.stats_poll_interval == 37
    (warning,) = _timezone_texts(warnings)
    assert repr(bad) in warning


@pytest.mark.parametrize("good", ["America/Chicago", ""])
def test_yaml_restore_keeps_an_accepted_timezone_without_a_warning(good):
    saved, warnings = _yaml_restore("Europe/London", {"user_timezone": good})

    assert saved.user_timezone == good
    assert _timezone_texts(warnings) == []


def test_yaml_restore_without_the_key_leaves_the_live_value_alone():
    saved, warnings = _yaml_restore("Not/AZone", {"stats_poll_interval": 37})

    # Not this restore's value to judge: it came from the live install.
    assert saved.user_timezone == "Not/AZone"
    assert _timezone_texts(warnings) == []
