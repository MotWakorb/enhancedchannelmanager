"""The last developer-sounding restore text (bead 9bspb).

Three changes, each pinned here:

(a) Pre-flight refusals and failed destination reads are structured fields
    on the report, ``preflight_refusal_reasons`` and
    ``destination_read_failures``. They used to be notes with a
    ``pre-flight refused: `` / ``destination not read: `` prefix that the
    task summary and the restore summary page found by prefix matching, so
    the wording of a note could not change without breaking three matchers.
    The notes no longer carry them.
(b) ECM-settings skip rows name each setting as the Settings page does, from
    the ``credential_sentinel`` label table, instead of the setting key.
(c) Channel and stream counts read "1 channel" / "2 channels", with the verb
    agreeing, instead of "channel(s)" / "stream(s)".
"""
from __future__ import annotations

import pytest

from credential_sentinel import settings_field_label
from dbas.restore_contracts import (
    ChannelGroupDriftDetail,
    EntityType,
    RestoreReport,
    SkipReason,
)
from tasks.dbas_restore import DbasRestoreTask


# --- (a) structured refusal and read-failure fields -------------------------


def test_preflight_refusal_message_reads_the_structured_reasons():
    report = RestoreReport(is_dry_run=True, preflight_refused=True)
    report.preflight_refusal_reasons = ["the archive has 2 channels named 'News'", "x"]
    report.notes.append("an unrelated note")

    message = DbasRestoreTask.preflight_refusal_message(report, "Restore preview")

    assert message == (
        "Restore preview was not run because pre-flight refused the plan: the archive "
        "has 2 channels named 'News' (and 1 more). Nothing was changed and no counts "
        "are reported."
    )


def test_a_failed_read_is_recorded_as_a_field_not_a_note():
    from dbas.destination_read import mark_destination_unread

    report = RestoreReport(is_dry_run=True)
    mark_destination_unread(report, "the destination returned HTTP 401")
    mark_destination_unread(report, "the destination returned HTTP 429")

    assert report.destination_unreadable == "the destination returned HTTP 401"
    assert report.destination_read_failures == [
        "the destination returned HTTP 401",
        "the destination returned HTTP 429",
    ]
    assert report.notes == []


def test_no_note_carries_either_old_prefix_in_the_producers():
    """The producers no longer write the prefixes anywhere."""
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    for rel in ("dbas/destination_read.py", "dbas/restore_orchestrator.py", "tasks/dbas_restore.py"):
        text = (backend / rel).read_text(encoding="utf-8")
        assert "destination not read: " not in text, rel
        assert '"pre-flight refused: ' not in text and "'pre-flight refused: " not in text, rel


# --- (b) ECM-settings skip rows name the setting -----------------------------


def test_every_setting_has_a_label():
    from config import DispatcharrSettings

    missing = [key for key in DispatcharrSettings.model_fields if settings_field_label(key) == key]
    assert missing == []


@pytest.mark.parametrize("key,label", [
    ("dispatcharr_api_key", "Dispatcharr API key"),
    ("smtp_password", "SMTP password"),
    ("stats_poll_interval", "Stats poll interval (seconds)"),
    ("url", "Dispatcharr URL"),
    ("league_delimiter_heal_applied", "One-time league name separator repair done"),
])
def test_credential_and_other_settings_use_one_table(key, label):
    assert settings_field_label(key) == label


def test_an_unknown_key_keeps_its_name():
    assert settings_field_label("not_a_setting_in_this_version") == "not_a_setting_in_this_version"


@pytest.mark.asyncio
async def test_skip_rows_name_settings_as_the_settings_page_does(monkeypatch):
    from config import DispatcharrSettings
    from dbas.importers import ecm_settings as ecm_settings_mod

    current = DispatcharrSettings(url="http://live:9191", stats_poll_interval=10)
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: None)
    report = RestoreReport(is_dry_run=True)

    await ecm_settings_mod.import_ecm_settings(
        archive_settings={
            "url": "http://other:9191",
            "stats_poll_interval": 10,
            "smtp_password": "***REDACTED***",
            "from_a_future_version": 1,
        },
        selected=True,
        report=report,
        is_dry_run=True,
    )

    rows = {
        (d.reason, d.label)
        for d in report.category(EntityType.ECM_SETTINGS).skip_details
    }
    assert rows == {
        (SkipReason.EXCLUDED_BY_OPERATOR, "Dispatcharr URL"),
        (SkipReason.ALREADY_EXISTS_IDENTICAL, "Stats poll interval (seconds)"),
        (SkipReason.ALREADY_EXISTS_IDENTICAL, "SMTP password"),
        (SkipReason.UNSUPPORTED_IN_THIS_VERSION, "from_a_future_version"),
    }


@pytest.mark.asyncio
async def test_a_category_left_out_names_its_settings_too(monkeypatch):
    from dbas.importers import ecm_settings as ecm_settings_mod

    report = RestoreReport(is_dry_run=True)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings={"theme": "dark"}, selected=False, report=report, is_dry_run=True,
    )

    (row,) = report.category(EntityType.ECM_SETTINGS).skip_details
    assert row.label == "Theme"


# --- (c) plurals --------------------------------------------------------------


def _report(**fields) -> RestoreReport:
    report = RestoreReport(is_dry_run=False)
    for name, value in fields.items():
        setattr(report, name, value)
    return report


@pytest.mark.parametrize("unplayable,holding,expected", [
    (1, 1, "1 channel has NO playable stream"),
    (2, 2, "2 channels have NO playable stream"),
    (1, 3, "1 channel has NO playable stream (of 3 still holding a placeholder stream)"),
    (0, 1, "1 channel still holds a placeholder stream"),
    (0, 2, "2 channels still hold a placeholder stream"),
])
def test_stream_reattach_phrases_agree_with_the_count(unplayable, holding, expected):
    report = _report(
        channels_with_no_playable_stream=unplayable, channels_needing_stream_reattach=holding,
    )
    assert DbasRestoreTask.stream_reattach_phrases(report) == [expected]


def _drift(total, moved):
    details = [
        ChannelGroupDriftDetail(
            name="c%d" % i, current_group="B", archive_group="A", moved=i < moved,
        )
        for i in range(total)
    ]
    return _report(channel_group_drift=total, channel_group_drift_details=details)


@pytest.mark.parametrize("total,moved,preview,expected", [
    (1, 1, False, "1 channel was moved into the group the backup assigns it"),
    (2, 2, False, "2 channels were moved into the group the backup assigns them"),
    (1, 1, True, "1 channel would be moved into the group the backup assigns it"),
    (1, 0, False, "1 channel is in a different group than the backup; left as it is"),
    (2, 0, False, "2 channels are in a different group than the backup; left as they are"),
    (3, 1, False,
     "3 channels are in a different group than the backup (1 moved, the rest left as they are)"),
])
def test_group_drift_phrases_agree_with_the_count(total, moved, preview, expected):
    phrases = DbasRestoreTask._channel_group_drift_phrases(_drift(total, moved), is_preview=preview)
    assert phrases == [expected]


@pytest.mark.parametrize("field,count,preview,expected", [
    ("epg_links_unrestored", 1, False, "1 channel restored without an EPG link"),
    ("epg_links_unrestored", 2, True, "2 channels would be restored without an EPG link"),
    ("epg_links_corrected", 1, False, "1 channel moved to the EPG source it uses on the source"),
    ("epg_links_corrected", 3, False, "3 channels moved to the EPG source they use on the source"),
    ("stream_urls_redacted", 1, False,
     "1 stream restored without a playable URL (it carried the provider's credentials)"),
    ("stream_urls_redacted", 2, True,
     "2 streams would be restored without a playable URL (they carried the provider's "
     "credentials)"),
])
def test_action_item_counts_agree_with_the_count(field, count, preview, expected):
    suffix = DbasRestoreTask._credential_reentry_suffix(_report(**{field: count}), is_preview=preview)
    assert suffix == "; " + expected


@pytest.mark.parametrize("streams,expected", [
    (1, "is in status 'error' with 1 stream."),
    (4, "is in status 'error' with 4 streams."),
])
def test_a_stale_replicated_account_counts_its_streams(streams, expected):
    from dbas.importers.m3u_accounts import stale_account_message

    assert expected in stale_account_message({"name": "Provider One", "stream_count": streams})
