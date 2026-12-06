"""A DBAS restore never writes a timezone ECM would refuse on save (bead hmdmc).

Before this bead the ECM-settings importer wrote ``user_timezone`` straight
from the archive. A name ``POST /api/settings`` refuses (``america/chicago``,
or ``Factory``, which ``zoneinfo`` loads but browsers reject) then showed in
Settings as if it were set, while rule active windows used UTC days.

Now an archived name that fails the accepted-name rule
(:func:`operator_time.is_accepted_timezone_name`) is restored as empty, which
means UTC, and the restore report carries a note naming it. The rest of the
category restores as before: one bad value never fails the restore.

Driven from a real DBAS artifact: an in-memory ZIP with
``categories/settings.yaml`` is decoded by the production decoder and its plan
slice is applied the way the orchestrator's ECM-settings step applies it.
"""
from __future__ import annotations

import io
import zipfile

import pytest
import yaml

from dbas.restore_contracts import EntityType, RestoreReport, SkipReason


def _plan_values(settings: dict) -> dict:
    """Decode a DBAS artifact carrying ``settings`` and return the plan values."""
    from dbas.restore_artifact import decode_artifact_to_plan

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", '{"schema_version": 1}')
        zf.writestr("categories/settings.yaml", yaml.dump({"settings": settings}))
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        plan = decode_artifact_to_plan(zf, manifest={"schema_version": 1})
    (record,) = plan.category(EntityType.ECM_SETTINGS).entities
    return record["values"]


async def _restore(monkeypatch, archived: dict, *, current_timezone: str, is_dry_run=False):
    from config import DispatcharrSettings
    from dbas.importers import ecm_settings as ecm_settings_mod

    saved: dict = {}
    current = DispatcharrSettings(
        url="http://live:9191", user_timezone=current_timezone, stats_poll_interval=10
    )
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(
        ecm_settings_mod, "save_settings", lambda s: saved.update(s.model_dump())
    )
    report = RestoreReport(is_dry_run=is_dry_run)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings=_plan_values(archived),
        selected=True,
        report=report,
        is_dry_run=is_dry_run,
    )
    return saved, report


def _timezone_notes(report: RestoreReport) -> list[str]:
    return [note for note in report.notes if "timezone" in note.lower()]


# ``america/chicago``: zoneinfo refuses it on a case-sensitive filesystem and
# the accepted-name rule refuses it everywhere. ``Factory``: zoneinfo loads it
# (it ships in the container's tz database and in most hosts'), browsers do
# not, so only the accepted-name rule can stop it.
INVALID = ["america/chicago", "Factory", "Not/AZone"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", INVALID)
async def test_invalid_archived_timezone_restores_as_utc_with_a_note(monkeypatch, bad):
    saved, report = await _restore(
        monkeypatch,
        {"user_timezone": bad, "stats_poll_interval": 37},
        current_timezone="Europe/London",
    )

    assert saved["user_timezone"] == ""
    # The rest of the category still restores.
    assert saved["stats_poll_interval"] == 37
    cat = report.category(EntityType.ECM_SETTINGS)
    assert cat.updated == 2
    assert cat.failed == 0
    (note,) = _timezone_notes(report)
    assert repr(bad) in note
    assert "UTC" in note
    assert "Settings" in note


@pytest.mark.asyncio
async def test_invalid_archived_timezone_onto_utc_is_a_skip_with_a_note(monkeypatch):
    saved, report = await _restore(
        monkeypatch,
        {"user_timezone": "america/chicago", "stats_poll_interval": 37},
        current_timezone="",
    )

    assert saved["user_timezone"] == ""
    cat = report.category(EntityType.ECM_SETTINGS)
    assert cat.updated == 1  # stats_poll_interval only
    assert any(
        d.label == "user_timezone" and d.reason == SkipReason.ALREADY_EXISTS_IDENTICAL
        for d in cat.skip_details
    )
    assert len(_timezone_notes(report)) == 1


@pytest.mark.asyncio
async def test_dry_run_reports_the_same_note_and_writes_nothing(monkeypatch):
    saved, report = await _restore(
        monkeypatch,
        {"user_timezone": "Factory"},
        current_timezone="Europe/London",
        is_dry_run=True,
    )

    assert saved == {}
    cat = report.category(EntityType.ECM_SETTINGS)
    assert cat.would_update == 1
    assert len(_timezone_notes(report)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("good", ["America/Chicago", ""])
async def test_accepted_archived_timezone_restores_unchanged_without_a_note(
    monkeypatch, good
):
    saved, report = await _restore(
        monkeypatch,
        {"user_timezone": good, "stats_poll_interval": 37},
        current_timezone="Europe/London",
    )

    assert saved["user_timezone"] == good
    assert _timezone_notes(report) == []


@pytest.mark.asyncio
async def test_unselected_category_writes_nothing_and_says_nothing(monkeypatch):
    from config import DispatcharrSettings
    from dbas.importers import ecm_settings as ecm_settings_mod

    monkeypatch.setattr(
        ecm_settings_mod, "get_settings", lambda: DispatcharrSettings(user_timezone="UTC")
    )
    report = RestoreReport(is_dry_run=False)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings=_plan_values({"user_timezone": "america/chicago"}),
        selected=False,
        report=report,
    )
    assert _timezone_notes(report) == []
