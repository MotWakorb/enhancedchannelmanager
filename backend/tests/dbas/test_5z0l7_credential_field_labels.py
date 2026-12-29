"""A restore's credential re-entry rows name each field as the operator knows it (bead 5z0l7).

``CredentialReentryDetail.fields`` holds setting and config field NAMES
(``dispatcharr_api_key``, ``smtp_password``). The restore summary printed them
as they are. Each row now also carries ``field_labels``, the names the Settings
and Alert Methods pages use ("Dispatcharr API key", "SMTP password"), from one
table in ``credential_sentinel``. The settings secret-destination table in
``routers.settings`` reads its labels from that table too.
"""
import json

import pytest

from credential_sentinel import (
    ALERT_METHOD_CREDENTIAL_KEYS,
    REDACTION_SENTINEL,
    SETTINGS_CREDENTIAL_FIELDS,
    credential_field_label,
)
from dbas.importers.alert_methods import _method_classes, import_alert_methods
from dbas.restore_contracts import EntityType, RestoreReport
from models import AlertMethod
from tests.conftest import patch_ssrf_dns

SETTINGS_LABELS = {
    "password": "Dispatcharr password",
    "dispatcharr_api_key": "Dispatcharr API key",
    "api_key": "Dispatcharr API key",
    "smtp_password": "SMTP password",
    "smtp_user": "SMTP username",
    "mcp_api_key": "MCP API key",
    "emby_api_key": "Emby API key",
    "jellyfin_api_key": "Jellyfin API key",
    "plex_token": "Plex token",
    "discord_webhook_url": "Discord webhook URL",
    "telegram_bot_token": "Telegram bot token",
    "telegram_chat_id": "Telegram chat ID",
}


@pytest.mark.parametrize("field,label", sorted(SETTINGS_LABELS.items()))
def test_each_ecm_setting_secret_has_its_settings_page_name(field, label):
    assert credential_field_label(EntityType.ECM_SETTINGS, field) == label


def test_every_credential_class_setting_has_a_label():
    """Every field a standard backup redacts out of ECM's settings."""
    for field in SETTINGS_CREDENTIAL_FIELDS:
        assert credential_field_label(EntityType.ECM_SETTINGS, field) != field


def _alert_fields(method_type):
    """Every config field an alert-method re-entry row can name for one type."""
    method_class = _method_classes()[method_type]
    return set(ALERT_METHOD_CREDENTIAL_KEYS) | {"username", "chat_id", "topic"} | set(
        method_class.required_config_fields
    )


@pytest.mark.parametrize("method_type", ["discord", "telegram", "smtp", "ntfy", "webhook"])
def test_every_alert_method_field_a_restore_can_name_has_a_label(method_type):
    for field in _alert_fields(method_type):
        label = credential_field_label(EntityType.ALERT_METHOD, field, method_type=method_type)
        assert label != field
        assert "_" not in label


@pytest.mark.parametrize(
    "method_type,field,label",
    [
        ("telegram", "bot_token", "Bot token"),
        ("telegram", "chat_id", "Chat ID"),
        ("discord", "webhook_url", "Webhook URL"),
        ("discord", "username", "Post as"),
        ("ntfy", "topic", "Topic"),
        ("ntfy", "access_token", "Access token"),
        ("ntfy", "server_url", "Server URL"),
        ("smtp", "to_emails", "Recipients"),
        ("webhook", "headers.Authorization", "Authorization header"),
        ("webhook", "headers.X-Api-Key", "X-Api-Key header"),
    ],
)
def test_alert_method_fields_read_as_the_alert_method_form_does(method_type, field, label):
    assert credential_field_label(EntityType.ALERT_METHOD, field, method_type=method_type) == label


@pytest.mark.parametrize(
    "entity_type,field,label",
    [
        (EntityType.M3U_ACCOUNT, "password", "Password"),
        (EntityType.M3U_ACCOUNT, "username", "Username"),
        (EntityType.EPG_SOURCE, "url", "URL"),
        (EntityType.EPG_SOURCE, "api_key", "API key"),
    ],
)
def test_dispatcharr_entity_fields_read_as_dispatcharr_names_them(entity_type, field, label):
    assert credential_field_label(entity_type, field) == label


def test_an_unknown_field_keeps_its_name():
    assert credential_field_label(EntityType.M3U_ACCOUNT, "profiles[0].x_token") == "profiles[0].x_token"


def test_the_report_row_carries_the_labels_once_each():
    report = RestoreReport(is_dry_run=False)
    report.record_credential_reentry(
        EntityType.ECM_SETTINGS, "ECM settings", ["dispatcharr_api_key", "api_key", "smtp_password"],
    )
    [detail] = report.credential_reentry_details
    assert detail.fields == ["dispatcharr_api_key", "api_key", "smtp_password"]
    assert detail.field_labels == ["Dispatcharr API key", "SMTP password"]
    assert json.loads(report.model_dump_json())["credential_reentry_details"][0]["field_labels"] == [
        "Dispatcharr API key", "SMTP password",
    ]


def test_the_settings_secret_destination_table_uses_the_same_labels():
    from routers import settings as settings_mod

    for _destination, secret, secret_label, _destination_label in settings_mod._SECRET_DESTINATIONS:
        assert secret_label == credential_field_label(EntityType.ECM_SETTINGS, secret)
    for _destination, groups, _label in settings_mod._RESTORE_SECRET_DESTINATIONS:
        for secret_label, fields in groups:
            for field in fields:
                assert secret_label == credential_field_label(EntityType.ECM_SETTINGS, field)


@pytest.mark.asyncio
async def test_an_ecm_settings_restore_labels_the_redacted_secrets(monkeypatch):
    from config import DispatcharrSettings
    from dbas.importers import ecm_settings as ecm_settings_mod

    current = DispatcharrSettings()
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: None)

    report = RestoreReport(is_dry_run=False)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings={
            "smtp_password": REDACTION_SENTINEL,
            "smtp_user": REDACTION_SENTINEL,
            "plex_token": REDACTION_SENTINEL,
        },
        selected=True,
        report=report,
        is_dry_run=False,
    )

    [detail] = report.credential_reentry_details
    assert detail.fields == ["plex_token", "smtp_password", "smtp_user"]
    assert detail.field_labels == ["Plex token", "SMTP password", "SMTP username"]


@pytest.mark.asyncio
async def test_an_alert_method_restore_labels_the_redacted_secrets(async_client, test_session):
    report = RestoreReport(is_dry_run=False)
    with patch_ssrf_dns("93.184.216.34"):
        await import_alert_methods(
            archive_rows=[{
                "name": "Phone bot", "method_type": "telegram", "enabled": True,
                "config": {"bot_token": REDACTION_SENTINEL, "chat_id": REDACTION_SENTINEL},
            }],
            selected=True,
            report=report,
        )
    assert test_session.query(AlertMethod).filter_by(name="Phone bot").count() == 1
    [detail] = report.credential_reentry_details
    assert detail.fields == ["bot_token", "chat_id"]
    assert detail.field_labels == ["Bot token", "Chat ID"]
