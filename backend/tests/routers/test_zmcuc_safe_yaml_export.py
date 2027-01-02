"""Every export is written with SafeDumper, so ECM never writes YAML it cannot read back.

Bead ``enhancedchannelmanager-zmcuc``. The DBAS category dump and the legacy
``build_yaml_export`` dump used the full ``yaml.dump``. An Enum, Path, Decimal
or UUID reaching either one was written as a ``!!python/...`` tag that ECM's
own safe loader refuses: the legacy restore then said "Invalid YAML" about a
file ECM had saved as a successful backup. With ``yaml.safe_dump`` the same
value fails the export when it is created, with a fixed message naming the
category, and no file is written.

The field-type audit lives here too: a settings object with every field set to
a non-default value is pushed through the real export builders and restored,
so a future field whose type SafeDumper cannot write fails this file rather
than the operator's scheduled backup.
"""
from __future__ import annotations

import enum
import typing
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pydantic
import pytest
import yaml

from config import DispatcharrSettings
from models import (
    ChannelPipelineRule,
    DummyEPGChannelAssignment,
    DummyEPGProfile,
    FFmpegProfile,
    NormalizationRule,
    NormalizationRuleGroup,
    ScheduledTask,
    Tag,
    TagGroup,
    TaskSchedule,
)
from routers import backup as backup_mod
from routers.backup import (
    REDACTED,
    BackupNotRestorableError,
    build_backup_artifact,
    build_yaml_export,
)
from tests.dbas.test_restore_roundtrip import _mock_engine, _seed_journal_db
from tests.dbas.test_yaml_budget_roundtrip import _client


class _StreamKind(str, enum.Enum):
    LIVE = "live"


# One value of each type the bead names. Each is something a producer could
# plausibly hand the dumper: a str-valued Enum, a filesystem path, a parsed
# money-like number and a parsed identifier.
UNSAFE_VALUES = [
    pytest.param(_StreamKind.LIVE, id="enum"),
    pytest.param(Path("/data/logos/espn.png"), id="path"),
    pytest.param(Decimal("2.5"), id="decimal"),
    pytest.param(uuid.UUID("00000000-0000-4000-8000-000000000001"), id="uuid"),
]


def _unsafe_message(subject: str, value) -> str:
    return (
        "%s contains a %s value that YAML cannot write safely; "
        "ECM would refuse to restore it" % (subject, type(value).__name__)
    )


def _empty_session() -> MagicMock:
    session = MagicMock()
    session.query.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.all.return_value = []
    session.query.return_value.filter_by.return_value.order_by.return_value.all.return_value = []
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    return session


async def _build_artifact(tmp_path, client, settings):
    """Run the real DBAS producer against a mocked Dispatcharr and ECM DB."""
    journal = tmp_path / "journal.db"
    _seed_journal_db(journal)
    (tmp_path / "settings.json").write_text("{}")
    with (
        patch.object(backup_mod, "CONFIG_DIR", tmp_path),
        patch.object(backup_mod, "CONFIG_FILE", tmp_path / "settings.json"),
        patch.object(backup_mod, "JOURNAL_DB_FILE", journal),
        patch.object(backup_mod, "get_engine", return_value=_mock_engine()),
        patch.object(backup_mod, "get_settings", return_value=settings),
        patch.object(backup_mod, "get_session", return_value=_empty_session()),
        patch.object(backup_mod, "get_client", return_value=client),
    ):
        return await build_backup_artifact(dest_dir=tmp_path)


def _client_with_unsafe_account(value):
    client = _client(2)
    client.get_m3u_accounts = AsyncMock(
        return_value=[{"id": 1, "name": "Provider", "max_streams": value}]
    )
    return client


# --- creation fails loudly --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", UNSAFE_VALUES)
async def test_dbas_backup_with_an_unsafe_value_fails_naming_the_category(tmp_path, value):
    with pytest.raises(BackupNotRestorableError) as error:
        await _build_artifact(
            tmp_path, _client_with_unsafe_account(value), DispatcharrSettings()
        )

    assert error.value.category == "m3u_accounts"
    assert error.value.reason == "unrepresentable"
    assert str(error.value) == _unsafe_message("Backup category 'm3u_accounts'", value)
    assert not list(tmp_path.glob("*.zip"))


@pytest.mark.asyncio
async def test_dbas_backup_task_fails_naming_the_unsafe_category(tmp_path):
    from task_scheduler import ScheduleConfig, ScheduleType
    from tasks.dbas_backup import DbasBackupTask

    task = DbasBackupTask(ScheduleConfig(schedule_type=ScheduleType.MANUAL))

    async def build(**_kwargs):
        return await _build_artifact(
            tmp_path, _client_with_unsafe_account(Decimal("2.5")), DispatcharrSettings()
        )

    with (
        patch("tasks.dbas_backup.build_backup_artifact", side_effect=build),
        patch("tasks.dbas_backup.BACKUPS_DIR", tmp_path),
    ):
        result = await task.execute()

    assert result.success is False
    assert _unsafe_message("Backup category 'm3u_accounts'", Decimal("2.5")) in result.message
    assert not list(tmp_path.glob("*.zip"))


def _legacy_sources(value):
    """Patch the legacy export's gathers so one section carries ``value``."""
    return (
        patch("routers.backup._gather_db_tables", return_value={"tag_groups": []}),
        patch(
            "routers.backup._gather_dispatcharr_sections",
            AsyncMock(return_value={"m3u_accounts": [{"id": 1, "max_streams": value}]}),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", UNSAFE_VALUES)
async def test_legacy_export_with_an_unsafe_value_fails_naming_the_section(value):
    db, dispatcharr = _legacy_sources(value)
    with db, dispatcharr, pytest.raises(BackupNotRestorableError) as error:
        await build_yaml_export({"tag_groups", "m3u_accounts"})

    assert error.value.reason == "unrepresentable"
    assert str(error.value) == _unsafe_message("YAML export section 'm3u_accounts'", value)


@pytest.mark.asyncio
async def test_export_route_refuses_an_unsafe_value_with_a_500(async_client, caplog):
    # A 500, not the 413 a size refusal gets: the caller cannot fix this by
    # narrowing the export. main.py masks every 500 detail, so the fixed
    # message naming the section reaches the server log, not the response.
    import logging

    db, dispatcharr = _legacy_sources(Decimal("2.5"))
    with db, dispatcharr, caplog.at_level(logging.WARNING, logger="routers.backup"):
        response = await async_client.get("/api/backup/export?sections=m3u_accounts")

    assert response.status_code == 500
    assert response.json()["detail"] == "Internal server error"
    assert "!!python" not in response.text
    expected = _unsafe_message("YAML export section 'm3u_accounts'", Decimal("2.5"))
    assert expected in [record.getMessage().split("] ", 1)[-1] for record in caplog.records]


@pytest.mark.asyncio
async def test_scheduled_yaml_backup_writes_no_file_for_an_unsafe_value(tmp_path):
    from tasks.yaml_backup import YamlBackupTask

    task = YamlBackupTask()
    task.sections = ["m3u_accounts"]
    db, dispatcharr = _legacy_sources(uuid.UUID(int=7))
    with patch("tasks.yaml_backup.BACKUPS_DIR", tmp_path), db, dispatcharr:
        result = await task.execute()

    assert result.success is False
    assert _unsafe_message("YAML export section 'm3u_accounts'", uuid.UUID(int=7)) in result.message
    assert list(tmp_path.iterdir()) == []


# --- settings are dumped in JSON mode -----------------------------------------


class _TypedSettings(pydantic.BaseModel):
    """A settings model carrying every type a Python-mode dump leaks."""

    logo_dir: Path = Path("/config/logos")
    kind: _StreamKind = _StreamKind.LIVE
    instance_id: uuid.UUID = uuid.UUID(int=9)
    ratio: Decimal = Decimal("1.25")
    seen_at: datetime = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def test_gathered_settings_are_json_native():
    with patch.object(backup_mod, "get_settings", return_value=_TypedSettings()):
        data = backup_mod._gather_settings()

    assert data == {
        "logo_dir": "/config/logos",
        "kind": "live",
        "instance_id": "00000000-0000-0000-0000-000000000009",
        "ratio": "1.25",
        "seen_at": "2026-11-28T12:00:00Z",
    }
    assert {type(v) for v in data.values()} == {str}


# --- the field-type audit -------------------------------------------------------

# Collection-typed fields need a hand-written non-default value of the right
# shape. Scalars and Literals are perturbed generically below.
_COLLECTION_VALUES = {
    "default_channel_profile_ids": [3, 4],
    "linked_m3u_accounts": [[1, 2]],
    "custom_network_prefixes": ["NETPFX"],
    "custom_network_suffixes": ["NETSFX"],
    "stream_sort_priority": ["bitrate", "resolution"],
    "stream_sort_point_rules": [
        {"criterion": "resolution", "operator": "gte", "value": 1080, "points": 5},
        {"criterion": "video_codec", "operator": "eq", "value": "hevc", "points": 2},
        {"criterion": "catchup", "operator": "eq", "value": True, "points": -1},
    ],
    "m3u_account_priorities": {"1": 7},
    "failed_stream_sort_order": ["low_bitrate", "low_fps", "black_screen", "failed"],
    "disabled_builtin_tags": ["country:US"],
    "custom_normalization_tags": [{"value": "LIVE", "mode": "suffix"}],
    "auto_creation_excluded_terms": ["xxx"],
    "auto_creation_excluded_groups": ["Adult"],
    "event_sync_team_aliases": [{"terms": ["Man Utd", "MUFC"], "note": "audit"}],
    "stream_warning_excluded_groups": [{"id": 12, "name": "Synth Events"}],
    "stream_warning_exclusions_dropped": [{"id": 9, "name": "Old Events", "reason": "gone"}],
    # bead vw2e3: a known probe flag other than the default pair.
    "auto_hide_broken_flags": ["low_bitrate"],
    "trusted_media_networks": ["10.0.0.0/8"],
    # Not a collection, but a str the generic "<name>-audit" value cannot fill:
    # every restore writes a timezone it would refuse on save as empty (bead
    # hmdmc), so the round trip needs a real, non-default IANA name.
    "user_timezone": "America/Chicago",
    # Likewise every restore checks an outbound URL as the save does and never
    # loosens the outbound mode (bead 1pqgo): real public addresses, literal so
    # no DNS runs, unique per field, and the stricter mode.
    "url": "http://93.184.216.34:9191",
    "emby_base_url": "http://93.184.216.35:8096",
    "plex_base_url": "http://93.184.216.36:32400",
    "jellyfin_base_url": "http://93.184.216.37:8096",
    "ssrf_outbound_mode": "public_only",
}


def _non_default(name: str, annotation, default):
    if name in _COLLECTION_VALUES:
        return _COLLECTION_VALUES[name]
    if name == "stream_sort_enabled":
        return {key: not enabled for key, enabled in default.items()}
    if annotation is bool:
        return not default
    if annotation is int:
        return default + 1
    if annotation is float:
        return default + 0.5
    if annotation is str:
        # Unique per field, so a value-based redactor cannot match one field's
        # value against another's.
        return "%s-audit" % name
    if typing.get_origin(annotation) is typing.Literal:
        return next(choice for choice in typing.get_args(annotation) if choice != default)
    raise AssertionError("no non-default value for %s (%r)" % (name, annotation))


def _fully_populated_settings() -> DispatcharrSettings:
    defaults = DispatcharrSettings().model_dump(mode="json")
    values = {
        name: _non_default(name, field.annotation, defaults[name])
        for name, field in DispatcharrSettings.model_fields.items()
    }
    return DispatcharrSettings.model_validate(values)


def _leaf_types(value, path="", out=None):
    out = {} if out is None else out
    if isinstance(value, dict):
        for key, child in value.items():
            _leaf_types(key, "%s{key}" % path, out)
            _leaf_types(child, "%s.%s" % (path, key), out)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _leaf_types(child, "%s[%d]" % (path, index), out)
    else:
        out[path] = type(value)
    return out


def test_every_settings_field_is_set_to_a_non_default_value():
    populated = _fully_populated_settings().model_dump(mode="json")
    defaults = DispatcharrSettings().model_dump(mode="json")
    unchanged = sorted(k for k in DispatcharrSettings.model_fields if populated[k] == defaults[k])
    assert unchanged == []
    assert len(populated) == len(DispatcharrSettings.model_fields)


def test_every_settings_leaf_is_a_type_safe_dumper_represents():
    # SafeRepresenter looks up the EXACT type, so a str subclass such as a
    # str-valued Enum is unrepresentable even though it is a str.
    representable = set(yaml.SafeDumper.yaml_representers) - {None}
    populated = _fully_populated_settings()
    for mode in ("python", "json"):
        leaves = _leaf_types(populated.model_dump(mode=mode))
        unsafe = {path: t.__name__ for path, t in leaves.items() if t not in representable}
        assert unsafe == {}, mode


@pytest.mark.asyncio
async def test_fully_populated_settings_round_trip_through_the_legacy_restore():
    populated = _fully_populated_settings()
    with (
        patch.object(backup_mod, "get_settings", return_value=populated),
        patch.object(backup_mod, "_gather_db_tables", return_value={}),
    ):
        text = await build_yaml_export({"settings"})
    exported = backup_mod._parse_yaml_export(text.encode())["settings"]
    redacted = {key for key, value in exported.items() if value == REDACTED}

    # Restore onto a default install: every field except the redacted ones
    # (and the instance-bound MCP key) must come back exactly as exported.
    current = DispatcharrSettings()
    with (
        patch.object(backup_mod, "get_settings", return_value=current),
        patch.object(backup_mod, "save_settings") as save,
        patch.object(backup_mod, "clear_settings_cache"),
    ):
        backup_mod._restore_settings(exported)
    restored = save.call_args[0][0].model_dump(mode="json")

    expected = populated.model_dump(mode="json")
    kept = redacted | {"mcp_api_key"}
    defaults = current.model_dump(mode="json")
    assert {k: restored[k] for k in kept} == {k: defaults[k] for k in kept}
    carried = {k: restored[k] for k in expected if k not in kept}
    assert carried == {k: expected[k] for k in expected if k not in kept}
    # Not vacuous: the redactor covers credentials, not the bulk of the model.
    assert len(carried) >= 100


@pytest.mark.asyncio
async def test_fully_populated_settings_round_trip_through_the_dbas_restore(tmp_path):
    import zipfile

    from dbas.importers.ecm_settings import EXCLUDED_KEYS, import_ecm_settings
    from dbas.restore_artifact import decode_artifact_to_plan
    from dbas.restore_contracts import EntityType, RestoreReport
    from routers.backup import validate_artifact_manifest

    populated = _fully_populated_settings()
    artifact = await _build_artifact(tmp_path, _client(2), populated)
    with zipfile.ZipFile(artifact.zip_path) as zf:
        plan = decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))
    (record,) = plan.category(EntityType.ECM_SETTINGS).entities
    archived = record["values"]
    redacted = {key for key, value in archived.items() if value == REDACTED}

    current = DispatcharrSettings()
    with (
        patch("dbas.importers.ecm_settings.get_settings", return_value=current),
        patch("dbas.importers.ecm_settings.save_settings") as save,
    ):
        await import_ecm_settings(
            archive_settings=archived, selected=True, report=RestoreReport(is_dry_run=False)
        )
    saved = save.call_args[0][0]
    # The importer assigns attributes without validation; re-validate so the
    # comparison is on the model the next load would build.
    restored = DispatcharrSettings.model_validate(saved.__dict__).model_dump(mode="json")

    expected = populated.model_dump(mode="json")
    kept = redacted | EXCLUDED_KEYS
    carried = {k: restored[k] for k in expected if k not in kept}
    assert carried == {k: expected[k] for k in expected if k not in kept}
    assert len(carried) >= 100


# --- the legacy YAML export round-trips ----------------------------------------

_VOLATILE_KEYS = {"id", "group_id", "profile_id", "created_at", "updated_at"}


def _seed_every_legacy_db_section(session) -> None:
    """One fully populated row (and children) for every legacy DB section."""
    session.add(ScheduledTask(
        task_id="stream_probe", task_name="Stream Prober", description="probe",
        enabled=False, schedule_type="interval", interval_seconds=900,
        cron_expression="*/15 * * * *", schedule_time="03:15", timezone="Europe/London",
        config='{"timeout": 45, "batch": [1, 2]}', send_alerts=False,
        alert_on_success=False, alert_on_warning=False, alert_on_error=False,
        alert_on_info=True, send_to_email=False, send_to_discord=False,
        send_to_telegram=True, send_to_webhook=False, show_notifications=False,
    ))
    session.add(TaskSchedule(
        task_id="stream_probe", name="Nightly", enabled=False, schedule_type="weekly",
        interval_seconds=600, schedule_time="04:30", timezone="Europe/London",
        days_of_week="1,3", day_of_month=12, week_parity=1,
        parameters='{"max_concurrent": 3}',
    ))
    group = NormalizationRuleGroup(
        name="Quality", description="strip", enabled=False, priority=4, is_builtin=False,
    )
    session.add(group)
    session.flush()
    session.add(NormalizationRule(
        group_id=group.id, name="Strip HD", description="d", enabled=False, priority=2,
        condition_type="ends_with", condition_value="HD", case_sensitive=True,
        conditions='[{"type": "contains", "value": "UHD"}]', condition_logic="OR",
        action_type="remove", action_value="HD", else_action_type="replace",
        else_action_value="SD", stop_processing=True, is_builtin=False,
    ))
    tags = TagGroup(name="Countries", description="c", is_builtin=False)
    session.add(tags)
    session.flush()
    session.add(Tag(group_id=tags.id, value="US", case_sensitive=True, enabled=False, is_builtin=False))
    session.add(ChannelPipelineRule(
        name="Sports", description="s", enabled=False, priority=3,
        m3u_account_id=5, target_group_id=9,
        conditions='[{"type": "stream_name_contains", "value": "ESPN"}]',
        actions='[{"type": "create_channel", "name_template": "{stream_name}"}]',
        run_on_refresh=True, stop_on_first_match=False, sort_field="stream_name",
        sort_order="desc", probe_on_sort=True, stream_sort_field="quality",
        stream_sort_order="desc", skip_struck_streams=True, orphan_action="disable",
    ))
    session.add(FFmpegProfile(name="Transcode", config='{"codec": "h264", "crf": 21}'))
    profile = DummyEPGProfile(
        name="Events", enabled=False, name_source="stream", stream_index=2,
        title_pattern="(?P<title>.+)", substitution_pairs='[{"find": "a", "replace": "b"}]',
        title_template="{title}", event_timezone="Europe/London", program_duration=90,
        tvg_id_template="ecm-{channel_number}-x", include_date_tag=True,
        channel_group_ids="[4, 5]",
    )
    session.add(profile)
    session.flush()
    session.add(DummyEPGChannelAssignment(
        profile_id=profile.id, channel_id=77, channel_name="ESPN", tvg_id_override="espn.us",
    ))
    session.commit()


def _comparable(database: dict) -> dict:
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    return strip(database)


_LEGACY_DB_SECTIONS = [
    "scheduled_tasks", "task_schedules", "normalization_rule_groups", "tag_groups",
    "auto_creation_rules", "ffmpeg_profiles", "dummy_epg_profiles",
]


@pytest.mark.asyncio
async def test_legacy_yaml_export_round_trips_through_restore(async_client, test_session):
    import json

    _seed_every_legacy_db_section(test_session)
    query = "?sections=%s" % ",".join(_LEGACY_DB_SECTIONS)
    with patch("routers.backup.get_client", return_value=None):
        first = await async_client.get("/api/backup/export" + query)
    assert first.status_code == 200
    original = yaml.safe_load(first.text)["database"]
    assert {k: len(v) for k, v in original.items()} == {k: 1 for k in _LEGACY_DB_SECTIONS}

    restore = await async_client.post(
        "/api/backup/restore-yaml",
        data={"sections": json.dumps(_LEGACY_DB_SECTIONS)},
        files={"file": ("export.yaml", first.content, "text/yaml")},
    )
    assert restore.status_code == 200
    assert restore.json()["sections_failed"] == []

    test_session.expire_all()
    with patch("routers.backup.get_client", return_value=None):
        second = await async_client.get("/api/backup/export" + query)
    assert second.status_code == 200
    assert _comparable(yaml.safe_load(second.text)["database"]) == _comparable(original)


# --- the other YAML export routes ---------------------------------------------


@pytest.mark.asyncio
async def test_tag_export_refuses_a_value_its_import_could_not_read(async_client):
    # The tag import reads with the bounded safe loader, so a python tag in the
    # export could only ever be refused there. The export fails instead.
    from types import SimpleNamespace

    session = MagicMock()
    group = SimpleNamespace(id=1, name="Kinds", description=_StreamKind.LIVE, is_builtin=False)
    session.query.return_value.order_by.return_value.all.return_value = [group]
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    with patch("routers.tags.get_session", return_value=session):
        response = await async_client.get("/api/tags/export")

    assert response.status_code == 500
    assert "!!python" not in response.text


@pytest.mark.asyncio
async def test_dummy_epg_export_failure_detail_never_carries_profile_content(caplog):
    # Called directly, because main.py masks every 500 detail on the HTTP path:
    # this pins what the route itself raises and logs. A RepresenterError's
    # text embeds the value's repr, which used to become the detail.
    import logging

    from fastapi import HTTPException

    from routers.dummy_epg import export_dummy_epg_profiles_yaml

    marker = Decimal("31337.4242")
    profile = MagicMock()
    profile.to_dict.return_value = {"name": "Events", "program_duration": marker}
    session = MagicMock()
    session.query.return_value.order_by.return_value.all.return_value = [profile]
    client = MagicMock()
    client.get_channel_groups = AsyncMock(return_value=[])
    with (
        patch("routers.dummy_epg.get_session", return_value=session),
        patch("routers.dummy_epg.get_client", return_value=client),
        caplog.at_level(logging.WARNING, logger="routers.dummy_epg"),
        pytest.raises(HTTPException) as error,
    ):
        await export_dummy_epg_profiles_yaml()

    assert error.value.status_code == 500
    assert error.value.detail == "Internal server error"
    assert repr(marker) not in error.value.detail
    assert "31337" not in caplog.text
    assert "RepresenterError" in caplog.text
    session.close.assert_called_once()
