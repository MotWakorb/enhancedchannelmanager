"""DBAS settings and users restore against Dispatcharr 0.29-0.35 validation
(bead enhancedchannelmanager-wh220).

Each upstream rule is cited where its test is. A refused settings group aborts
the whole restore (the settings category is fatal), so the settings rules fix
the value and say so; a user the destination cannot hold is reported by name
and the rest of the restore carries on (the users category is non-fatal). The
dry run reaches the same verdicts.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from dbas.dispatcharr_validation import (
    adjust_setting,
    credential_charset_ok,
    m3u_hash_key_is_valid,
    needs_destination_value,
    parse_m3u_hash_key,
)
from dbas.importers.settings_agents import import_core_settings
from dbas.importers.users import import_users
from dbas.restore_contracts import (
    EntityType,
    FailureReason,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
)


# ---------------------------------------------------------------------------
# m3u_hash_key — core/serializers.py CoreSettingsSerializer.validate +
# apps/m3u/utils.py parse_m3u_hash_keys(strict=True), v0.35.1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("url", True),
        ("name,url,tvg_id", True),
        (" name , url ,", True),          # blanks and spaces are stripped
        ("name,name", True),              # repeats collapse
        ("", False),                      # at least one field
        (",,", False),
        (None, False),
        (["name"], False),                # must be a string
        ("name,bogus", False),            # strict: an unknown field refuses
        ("Name", False),                  # case-sensitive
        ("m3u_id,group", True),
    ],
)
def test_hash_key_validity_matches_upstream(raw, expected):
    assert m3u_hash_key_is_valid(raw) is expected


def test_hash_key_parse_keeps_order_and_counts_unknowns():
    assert parse_m3u_hash_key("tvg_id, name,x,tvg_id,y") == (["tvg_id", "name"], 2)


def test_a_valid_hash_key_is_normalised_and_unchanged_otherwise():
    value = {"m3u_hash_key": " name, url ", "default_output_format": "mpegts"}
    sent, notes = adjust_setting("stream_settings", value)
    assert sent == {"m3u_hash_key": "name,url", "default_output_format": "mpegts"}
    assert notes == []
    assert value["m3u_hash_key"] == " name, url "  # input not mutated


def test_unknown_hash_key_fields_are_dropped_and_reported_by_count():
    sent, notes = adjust_setting("stream_settings", {"m3u_hash_key": "name,secretish"})
    assert sent["m3u_hash_key"] == "name"
    assert len(notes) == 1 and "1" in notes[0]
    assert "secretish" not in notes[0]  # never the archived token


def test_a_missing_hash_key_keeps_the_destinations():
    value = {"default_output_format": "mpegts"}
    assert needs_destination_value("stream_settings", value) is True
    sent, notes = adjust_setting("stream_settings", value, {"m3u_hash_key": "tvg_id,name"})
    assert sent["m3u_hash_key"] == "tvg_id,name"
    assert "destination" in notes[0]


def test_no_usable_hash_key_anywhere_uses_upstreams_install_default():
    sent, notes = adjust_setting("stream_settings", {"m3u_hash_key": ""}, {"m3u_hash_key": ""})
    assert sent["m3u_hash_key"] == "url"
    assert m3u_hash_key_is_valid(sent["m3u_hash_key"])
    assert notes


# ---------------------------------------------------------------------------
# proxy_settings — core/serializers.py ProxySettingsSerializer, v0.34+
# ---------------------------------------------------------------------------

_VALID_PROXY = {
    "buffering_timeout": 15,
    "buffering_speed": 1.0,
    "redis_chunk_ttl": 60,
    "channel_shutdown_delay": 0,
    "channel_init_grace_period": 60,
}


def test_a_valid_proxy_group_passes_through():
    value = {**_VALID_PROXY, "max_retries": 3, "some_undeclared": "kept"}
    assert needs_destination_value("proxy_settings", value) is False
    sent, notes = adjust_setting("proxy_settings", value)
    assert sent == value
    assert notes == []


@pytest.mark.parametrize(
    "field, archived, expected",
    [
        ("buffering_timeout", 900, 300),
        ("buffering_timeout", -5, 0),
        ("buffering_speed", 0.01, 0.1),
        ("buffering_speed", 50, 10.0),
        ("redis_chunk_ttl", 5, 10),
        ("redis_chunk_ttl", 99999, 3600),
        ("max_retries", 0, 1),
        ("max_retries", 25, 10),
        ("stream_startup_timeout", 0, 1),
        ("stream_retry_timeout", 31, 30),
        ("new_client_behind_seconds", 500, 120),
    ],
)
def test_out_of_range_proxy_values_are_clamped_and_reported(field, archived, expected):
    sent, notes = adjust_setting("proxy_settings", {**_VALID_PROXY, field: archived})
    assert sent[field] == expected
    assert len(notes) == 1 and field in notes[0]


def test_missing_required_proxy_fields_take_the_destinations_then_defaults():
    value = {"buffering_speed": 2.0}
    assert needs_destination_value("proxy_settings", value) is True
    sent, notes = adjust_setting(
        "proxy_settings", value, {"buffering_timeout": 20, "redis_chunk_ttl": 999999}
    )
    assert sent["buffering_speed"] == 2.0
    assert sent["buffering_timeout"] == 20            # destination's
    assert sent["redis_chunk_ttl"] == 60              # destination's is out of range
    assert sent["channel_shutdown_delay"] == 0        # default
    assert sent["channel_init_grace_period"] == 60    # default
    assert len(notes) == 4


def test_non_numeric_proxy_values_are_replaced():
    sent, notes = adjust_setting("proxy_settings", {**_VALID_PROXY, "max_retries": "lots"})
    assert sent["max_retries"] == 3
    assert notes and "max_retries" in notes[0]


def test_integer_proxy_fields_are_sent_as_integers():
    sent, _ = adjust_setting("proxy_settings", {**_VALID_PROXY, "buffering_timeout": "15"})
    assert sent["buffering_timeout"] == 15 and isinstance(sent["buffering_timeout"], int)


def test_other_groups_are_untouched():
    value = {"anything": 1}
    assert adjust_setting("epg_settings", value) == (value, [])
    assert needs_destination_value("epg_settings", value) is False


# ---------------------------------------------------------------------------
# The settings importer: apply and dry run agree
# ---------------------------------------------------------------------------


def _settings_client(destination_rows):
    client = AsyncMock()
    client.get_core_setting_id_map = AsyncMock(
        return_value={row["key"]: row["id"] for row in destination_rows}
    )
    client.get_core_settings = AsyncMock(return_value=destination_rows)
    client.update_core_setting = AsyncMock(return_value={})
    return client


_DEST_ROWS = [
    {"id": 1, "key": "stream_settings", "value": {"m3u_hash_key": "name,url"}},
    {"id": 2, "key": "proxy_settings", "value": dict(_VALID_PROXY)},
]
_ARCHIVE = {
    "stream_settings": {"m3u_hash_key": "", "default_output_format": "mpegts"},
    "proxy_settings": {**_VALID_PROXY, "buffering_timeout": 900},
}


async def _settings_run(is_dry_run):
    report = RestoreReport(is_dry_run=is_dry_run)
    client = _settings_client(_DEST_ROWS)
    await import_core_settings(
        archive_core_settings=_ARCHIVE, client=client, selected=True,
        report=report, ledger=RollbackLedger(restore_id="t"), is_dry_run=is_dry_run,
    )
    return report, client


@pytest.mark.asyncio
async def test_settings_apply_sends_valid_values_and_reports_the_changes():
    report, client = await _settings_run(False)

    cat = report.category(EntityType.SETTINGS)
    assert cat.updated == 2 and cat.failed == 0
    sent = {call.args[0]: call.args[1] for call in client.update_core_setting.await_args_list}
    assert sent[1]["m3u_hash_key"] == "name,url"
    assert m3u_hash_key_is_valid(sent[1]["m3u_hash_key"])
    assert sent[2]["buffering_timeout"] == 300
    assert any("stream_settings" in note for note in report.notes)
    assert any("buffering_timeout" in note for note in report.notes)
    # The archive itself is not mutated.
    assert _ARCHIVE["stream_settings"]["m3u_hash_key"] == ""


@pytest.mark.asyncio
async def test_settings_dry_run_predicts_the_same_notes_and_sends_nothing():
    dry, dry_client = await _settings_run(True)
    applied, _ = await _settings_run(False)

    assert dry.category(EntityType.SETTINGS).would_update == 2
    assert dry.category(EntityType.SETTINGS).failed == 0
    assert dry.notes == applied.notes
    dry_client.update_core_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_destination_values_are_read_only_when_needed():
    report = RestoreReport(is_dry_run=False)
    client = _settings_client(_DEST_ROWS)
    await import_core_settings(
        archive_core_settings={"stream_settings": {"m3u_hash_key": "url"}},
        client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="t"),
    )
    client.get_core_settings.assert_not_awaited()
    assert report.notes == []


@pytest.mark.asyncio
async def test_an_unreadable_destination_still_sends_a_valid_hash_key():
    report = RestoreReport(is_dry_run=False)
    client = _settings_client(_DEST_ROWS)
    client.get_core_settings = AsyncMock(side_effect=RuntimeError("down"))
    await import_core_settings(
        archive_core_settings={"stream_settings": {}},
        client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="t"),
    )
    sent = client.update_core_setting.await_args.args[1]
    assert sent["m3u_hash_key"] == "url"
    assert report.category(EntityType.SETTINGS).failed == 0


# ---------------------------------------------------------------------------
# Users — apps/accounts/serializers.py SAFE_CREDENTIAL_RE, v0.29+
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, ok",
    [
        ("alice", True),
        ("a.b_c-d@e", True),
        ("User9", True),
        ("john doe", False),
        ("josé", False),
        ("a+b", False),
        ("", False),
        (None, False),
        ("***REDACTED***", False),
        ("x\n", False),
    ],
)
def test_credential_charset_matches_upstream(value, ok):
    assert credential_charset_ok(value) is ok


def _users_client(version="0.35.1"):
    client = AsyncMock()
    client.get_current_user = AsyncMock(return_value={"id": 1, "username": "operator"})
    client.get_users = AsyncMock(return_value=[])
    client.get_user_schema_write_fields = AsyncMock(
        return_value={"username", "email", "custom_properties", "user_level",
                      "is_staff", "is_superuser"}
    )
    if isinstance(version, Exception):
        client.get_version = AsyncMock(side_effect=version)
    else:
        client.get_version = AsyncMock(return_value={"version": version})
    counter = {"n": 100}

    async def _create(payload, *, password=None):
        counter["n"] += 1
        return {"id": counter["n"], **payload}

    client.create_user = AsyncMock(side_effect=_create)
    return client


_USERS = [
    {"id": 1, "username": "alice", "custom_properties": {"xc_password": "ok.pass-1"}},
    {"id": 2, "username": "john doe", "custom_properties": {}},
    {"id": 3, "username": "bob", "custom_properties": {"xc_password": "p@ss word!", "navOrder": []}},
]


async def _users_run(client, *, is_dry_run=False):
    report = RestoreReport(is_dry_run=is_dry_run)
    await import_users(
        archive_users=[dict(u) for u in _USERS], client=client, selected=True,
        report=report, ledger=RollbackLedger(restore_id="t"), remap=IdRemapTable(),
        is_dry_run=is_dry_run,
    )
    return report


@pytest.mark.asyncio
async def test_a_refused_username_is_reported_by_name_and_the_rest_restore():
    client = _users_client()
    report = await _users_run(client)

    cat = report.category(EntityType.USER)
    assert cat.created == 2
    assert cat.failed == 1
    detail = cat.failure_details[0]
    assert detail.label == "john doe"
    assert detail.reason == FailureReason.VALIDATION_ERROR
    assert "letters" in detail.message
    created_names = [call.args[0]["username"] for call in client.create_user.await_args_list]
    assert created_names == ["alice", "bob"]


@pytest.mark.asyncio
async def test_a_refused_xc_password_is_dropped_and_named_never_echoed():
    client = _users_client()
    report = await _users_run(client)

    payloads = {call.args[0]["username"]: call.args[0] for call in client.create_user.await_args_list}
    assert payloads["alice"]["custom_properties"] == {"xc_password": "ok.pass-1"}
    assert "xc_password" not in payloads["bob"]["custom_properties"]
    assert payloads["bob"]["custom_properties"]["navOrder"] == []
    # The archive record is not mutated.
    assert _USERS[2]["custom_properties"]["xc_password"] == "p@ss word!"
    notes = " ".join(report.notes)
    assert "'bob'" in notes and "XC password" in notes
    assert "p@ss word!" not in notes
    assert "p@ss word!" not in report.model_dump_json()


@pytest.mark.asyncio
async def test_users_dry_run_predicts_the_same_outcome():
    dry = await _users_run(_users_client(), is_dry_run=True)
    applied = await _users_run(_users_client())

    dry_cat, applied_cat = dry.category(EntityType.USER), applied.category(EntityType.USER)
    assert dry_cat.would_create == applied_cat.created == 2
    assert dry_cat.failed == applied_cat.failed == 1
    assert [d.label for d in dry_cat.failure_details] == ["john doe"]
    assert any("'bob'" in n and "XC password" in n for n in dry.notes)


@pytest.mark.asyncio
async def test_a_pre_029_destination_keeps_the_old_behaviour():
    client = _users_client(version="0.28.2")
    report = await _users_run(client)

    assert report.category(EntityType.USER).created == 3
    assert report.category(EntityType.USER).failed == 0
    payloads = {call.args[0]["username"]: call.args[0] for call in client.create_user.await_args_list}
    assert payloads["bob"]["custom_properties"]["xc_password"] == "p@ss word!"


@pytest.mark.asyncio
async def test_an_undeterminable_version_applies_the_check():
    report = await _users_run(_users_client(version=RuntimeError("no version route")))
    assert report.category(EntityType.USER).failed == 1
