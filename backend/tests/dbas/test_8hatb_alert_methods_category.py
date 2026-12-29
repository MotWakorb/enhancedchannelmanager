"""DBAS carries ECM's alert methods: backup, migration and restore.

#1027 review finding 3 (the PO marked it as blocking). Since GH #1026 the
shared Discord webhook and Telegram bot are ``alert_methods`` rows, not
settings, and a DBAS artifact carried no such category, so a DBAS restore or a
migration to a new install left every Discord, Telegram, email and ntfy
destination behind.

Real: the artifact category producer (``_gather_redacted_categories`` with the
section registry narrowed to ``alert_methods``), the decoder, the
orchestrator's importer step, the importer, the in-memory test database, and
(for the end-to-end check) the alert dispatcher. Faked: outbound HTTP only.
"""
import io
import json
import zipfile

import pytest
import yaml

import alert_methods
from credential_sentinel import REDACTION_SENTINEL
from dbas import restore_artifact
from dbas import restore_orchestrator
from dbas.importers.alert_methods import import_alert_methods
from dbas.restore_contracts import EntityType, FailureReason, RestoreReport, SkipReason
from models import AlertMethod
from routers import backup as backup_mod
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests.conftest import patch_ssrf_dns

WEBHOOK = "https://discord.com/api/webhooks/" + "7070/" + "dbas" + "category"
BOT_TOKEN = "135792468:" + "AAEdbascategory" + "token01"
CHAT_ID = "-1009988776655"
NTFY_SERVER = "https://ntfy.example.test"
NTFY_TOPIC = "dbas-private-topic"
NTFY_TOKEN = "tk_" + "dbascategory" + "token"
HMAC_KEY = "_ecm_ntfy_destination_hmac_v1"

SECRETS = (WEBHOOK, BOT_TOKEN, CHAT_ID, NTFY_TOPIC, NTFY_TOKEN, "ECM Poster")


def _seed(session):
    rows = [
        AlertMethod(
            name="Errors", method_type="discord", enabled=True,
            config=json.dumps({"webhook_url": WEBHOOK, "username": "ECM Poster"}),
            notify_info=False, notify_success=False, notify_warning=True, notify_error=True,
            alert_sources=json.dumps({"emby": {"enabled": False}}),
        ),
        AlertMethod(
            name="Telegram", method_type="telegram", enabled=True,
            config=json.dumps({"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}),
            notify_info=True, notify_success=True, notify_warning=True, notify_error=True,
        ),
        AlertMethod(
            name="Phone", method_type="ntfy", enabled=True,
            config=json.dumps({
                "server_url": NTFY_SERVER, "topic": NTFY_TOPIC,
                "access_token": NTFY_TOKEN, HMAC_KEY: "abc123",
            }),
        ),
        AlertMethod(
            name="Email", method_type="smtp", enabled=False,
            config=json.dumps({"to_emails": ["ops@example.test"]}),
        ),
    ]
    session.add_all(rows)
    session.commit()


def _snapshot(session):
    session.expire_all()
    return {
        (r.method_type, r.name): {
            "enabled": r.enabled,
            "config": json.loads(r.config),
            "alert_sources": json.loads(r.alert_sources) if r.alert_sources else None,
            "severities": (r.notify_info, r.notify_success, r.notify_warning, r.notify_error),
        }
        for r in session.query(AlertMethod).all()
    }


async def _produce(monkeypatch, include_credentials):
    """The real category producer, limited to the alert_methods section."""
    monkeypatch.setattr(
        backup_mod, "RESTORABLE_SECTIONS",
        {"alert_methods": backup_mod.RESTORABLE_SECTIONS["alert_methods"]},
    )
    payloads, _warnings, _count = await backup_mod._gather_redacted_categories(
        include_credentials=include_credentials,
    )
    return payloads["alert_methods.yaml"]


def _zip_with(member_text):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        if member_text is not None:
            zf.writestr("categories/alert_methods.yaml", member_text)
    buffer.seek(0)
    return zipfile.ZipFile(buffer)


def _decode(member_text):
    return restore_artifact._decode_alert_methods_category(_zip_with(member_text))


def _clear(session):
    session.query(AlertMethod).delete()
    session.commit()


async def _import(rows, *, selected=True, dry_run=False, ntfy_ips=("93.184.216.34",)):
    # The ntfy server URL is checked against the outbound address policy on
    # restore (bead tr6mh); its made-up host resolves to ``ntfy_ips``.
    report = RestoreReport(is_dry_run=dry_run)
    with patch_ssrf_dns(*ntfy_ips):
        await import_alert_methods(archive_rows=rows, selected=selected, report=report, is_dry_run=dry_run)
    return report


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_registry_has_an_artifact_only_alert_methods_section():
    assert backup_mod.RESTORABLE_SECTIONS["alert_methods"]["artifact_only"] is True


@pytest.mark.asyncio
async def test_standard_artifact_carries_rows_but_no_secret_or_identity(async_client, test_session, monkeypatch):
    _seed(test_session)

    text = await _produce(monkeypatch, include_credentials=False)

    for secret in SECRETS:
        assert secret not in text, "a standard artifact carried an alert-method secret or identity"
    assert HMAC_KEY not in text
    rows = {r["name"]: r for r in yaml.safe_load(text)["database"]["alert_methods"]}
    assert set(rows) == {"Errors", "Telegram", "Phone", "Email"}
    assert rows["Errors"]["config"] == {"webhook_url": REDACTION_SENTINEL, "username": REDACTION_SENTINEL}
    assert rows["Telegram"]["config"] == {"bot_token": REDACTION_SENTINEL, "chat_id": REDACTION_SENTINEL}
    assert rows["Phone"]["config"] == {
        "server_url": NTFY_SERVER, "topic": REDACTION_SENTINEL, "access_token": REDACTION_SENTINEL,
    }
    assert rows["Email"]["config"] == {"to_emails": ["ops@example.test"]}
    # The routing the operator configured is carried in full.
    assert rows["Errors"]["alert_sources"] == {"emby": {"enabled": False}}
    assert (rows["Errors"]["notify_info"], rows["Errors"]["notify_warning"]) == (False, True)
    assert rows["Email"]["enabled"] is False


@pytest.mark.asyncio
async def test_journal_scrub_and_category_share_one_redaction_policy(async_client, test_session, monkeypatch):
    """The journal.db copy of these rows and the category must redact the
    same keys: they are one policy (_scrub_alert_method_config)."""
    for method_type, raw in (
        ("discord", {"webhook_url": WEBHOOK, "username": "ECM Poster"}),
        ("ntfy", {"server_url": NTFY_SERVER, "topic": NTFY_TOPIC, "access_token": NTFY_TOKEN, HMAC_KEY: "x"}),
    ):
        cfg = dict(raw)
        backup_mod._scrub_alert_method_config(method_type, cfg)
        assert all(v == REDACTION_SENTINEL for k, v in cfg.items() if k != "server_url")
        assert HMAC_KEY not in cfg


@pytest.mark.asyncio
async def test_credential_carrying_artifact_keeps_values(async_client, test_session, monkeypatch):
    _seed(test_session)

    text = await _produce(monkeypatch, include_credentials=True)

    rows = {r["name"]: r for r in yaml.safe_load(text)["database"]["alert_methods"]}
    assert rows["Errors"]["config"]["webhook_url"] == WEBHOOK
    assert rows["Telegram"]["config"] == {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID}
    assert rows["Phone"]["config"]["topic"] == NTFY_TOPIC
    assert rows["Phone"]["config"]["access_token"] == NTFY_TOKEN


# ---------------------------------------------------------------------------
# Decode
# ---------------------------------------------------------------------------
def test_an_artifact_without_the_member_decodes_to_an_empty_category():
    """Every artifact produced before this category existed."""
    category = _decode(None)
    assert category.entity_type == EntityType.ALERT_METHOD
    assert category.entities == []


def test_both_restore_registries_apply_the_category_and_sync_does_not():
    apply_types = [step.entity_type for step in restore_orchestrator.default_importer_steps()]
    dry_types = [step.entity_type for step in restore_orchestrator.dry_run_importer_steps()]
    assert EntityType.ALERT_METHOD in apply_types
    assert apply_types == dry_types
    # Cross-instance sync writes to a remote Dispatcharr, which has no alert
    # methods: like ECM settings, the category is ECM-local and never synced.
    from tasks.dbas_sync_engine import sync_config_importer_steps

    sync_types = [step.entity_type for step in sync_config_importer_steps()]
    assert EntityType.ALERT_METHOD not in sync_types
    assert EntityType.ECM_SETTINGS not in sync_types


# ---------------------------------------------------------------------------
# Round trips
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_credential_carrying_round_trip_restores_every_row_on_a_new_install(
    async_client, test_session, monkeypatch,
):
    """Migration: encrypted credential-carrying artifact -> empty instance."""
    _seed(test_session)
    before = _snapshot(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=True)).entities
    _clear(test_session)

    report = await _import(entities)

    after = _snapshot(test_session)
    before[("ntfy", "Phone")]["config"].pop(HMAC_KEY)
    after_phone = after[("ntfy", "Phone")]["config"]
    after_phone.pop(HMAC_KEY, None)
    assert after == before
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.created, cat.updated, cat.failed) == (4, 0, 0)
    assert report.credential_reentry_details == []


@pytest.mark.asyncio
async def test_restored_destination_receives_alerts_through_the_real_dispatcher(
    async_client, test_session, monkeypatch, alert_dispatch,
):
    _seed(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=True)).entities
    _clear(test_session)
    monkeypatch.setattr(alert_methods, "_manager", None)

    await _import(entities)
    await alert_dispatch.dispatch(
        title="After restore", message="still routed", notification_type="error",
        alert_category="task_results",
    )

    assert WEBHOOK in alert_dispatch.outbox.urls()


@pytest.mark.asyncio
async def test_standard_round_trip_onto_the_same_instance_keeps_every_secret(
    async_client, test_session, monkeypatch,
):
    _seed(test_session)
    before = _snapshot(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=False)).entities

    report = await _import(entities)

    after = _snapshot(test_session)
    assert after[("discord", "Errors")] == before[("discord", "Errors")]
    assert after[("telegram", "Telegram")] == before[("telegram", "Telegram")]
    # A redacted archive cannot prove an authenticated ntfy destination's
    # identity (the existing fail-closed ntfy rule), so it cannot complete it;
    # the complete local row is then left exactly as it was, not disabled.
    assert after[("ntfy", "Phone")] == before[("ntfy", "Phone")]
    assert report.credential_reentry_details == []
    assert report.category(EntityType.ALERT_METHOD).created == 0


@pytest.mark.asyncio
async def test_standard_artifact_onto_a_new_install_restores_disabled_and_asks_for_secrets(
    async_client, test_session, monkeypatch,
):
    _seed(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=False)).entities
    _clear(test_session)

    report = await _import(entities)

    after = _snapshot(test_session)
    # Destinations that cannot send without their secret come back switched
    # off, with their routing intact, and no placeholder is written anywhere.
    errors = after[("discord", "Errors")]
    assert errors["enabled"] is False
    assert errors["config"] == {}
    assert errors["alert_sources"] == {"emby": {"enabled": False}}
    assert after[("telegram", "Telegram")]["enabled"] is False
    assert after[("ntfy", "Phone")]["enabled"] is False
    assert after[("ntfy", "Phone")]["config"] == {"server_url": NTFY_SERVER}
    assert after[("smtp", "Email")]["config"] == {"to_emails": ["ops@example.test"]}
    assert REDACTION_SENTINEL not in json.dumps(list(after.values()))
    reentry = {d.label: sorted(d.fields) for d in report.credential_reentry_details}
    assert reentry["discord alert method 'Errors'"] == ["username", "webhook_url"]
    assert reentry["telegram alert method 'Telegram'"] == ["bot_token", "chat_id"]
    assert reentry["ntfy alert method 'Phone'"] == ["access_token", "topic"]


@pytest.mark.asyncio
async def test_ntfy_topic_is_not_borrowed_from_a_row_on_another_server(async_client, test_session):
    test_session.add(AlertMethod(
        name="Phone", method_type="ntfy", enabled=True,
        config=json.dumps({"server_url": "https://other.example.test", "topic": "local-topic"}),
    ))
    test_session.commit()

    await _import([{
        "name": "Phone", "method_type": "ntfy", "enabled": True,
        "config": {"server_url": NTFY_SERVER, "topic": REDACTION_SENTINEL},
    }])

    # The local topic is never paired with the archive's server; the local
    # destination, which is complete, is left exactly as it was.
    phone = _snapshot(test_session)[("ntfy", "Phone")]
    assert phone["config"] == {"server_url": "https://other.example.test", "topic": "local-topic"}
    assert phone["enabled"] is True


@pytest.mark.asyncio
async def test_dry_run_counts_and_writes_nothing(async_client, test_session, monkeypatch):
    _seed(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=True)).entities
    _clear(test_session)

    report = await _import(entities, dry_run=True)

    assert _snapshot(test_session) == {}
    assert report.category(EntityType.ALERT_METHOD).would_create == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lan_friendly", "public_only"])
@pytest.mark.parametrize("ntfy_ips", [("169.254.169.254",), ("0.0.0.0",)])
async def test_ntfy_server_on_an_always_denied_address_is_not_restored(
    async_client, test_session, monkeypatch, mode, ntfy_ips,
):
    """Bead tr6mh: the archived ntfy server goes through the outbound policy
    the generic webhook URL does on restore; a refused row is not written. It
    is skipped with a note (bead lbkez), so the rest of the restore stands."""
    from security import ssrf
    from security.ssrf import SSRFMode

    _seed(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=True)).entities
    _clear(test_session)
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode(mode))

    report = await _import(entities, ntfy_ips=ntfy_ips)

    assert ("ntfy", "Phone") not in _snapshot(test_session)
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.created, cat.skipped, cat.failed) == (3, 1, 0)
    [skip] = cat.skip_details
    assert skip.reason == SkipReason.DESTINATION_REFUSED
    [note] = report.notes
    assert "outbound address policy" in note and ntfy_ips[0] not in note


@pytest.mark.asyncio
async def test_ntfy_server_on_the_lan_follows_the_mode_on_restore(
    async_client, test_session, monkeypatch,
):
    from security import ssrf
    from security.ssrf import SSRFMode

    _seed(test_session)
    entities = _decode(await _produce(monkeypatch, include_credentials=True)).entities
    _clear(test_session)

    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.PUBLIC_ONLY)
    report = await _import(entities, ntfy_ips=("192.168.1.20",))
    assert ("ntfy", "Phone") not in _snapshot(test_session)
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.skipped, cat.failed) == (1, 0)

    _clear(test_session)
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)
    report = await _import(entities, ntfy_ips=("192.168.1.20",))
    assert ("ntfy", "Phone") in _snapshot(test_session)
    assert report.category(EntityType.ALERT_METHOD).failed == 0


@pytest.mark.asyncio
async def test_unselected_category_writes_nothing(async_client, test_session):
    report = await _import([{"name": "X", "method_type": "discord", "config": {"webhook_url": WEBHOOK}}],
                           selected=False)
    assert _snapshot(test_session) == {}
    assert report.category(EntityType.ALERT_METHOD).skipped == 1


@pytest.mark.asyncio
async def test_archived_destination_that_fails_validation_is_not_written(async_client, test_session):
    """The Discord host allowlist applies to a restore exactly as to an API write."""
    report = await _import([{
        "name": "Evil", "method_type": "discord", "enabled": True,
        "config": {"webhook_url": "https://evil.example.test/api/webhooks/1/x"},
    }])

    assert _snapshot(test_session) == {}
    cat = report.category(EntityType.ALERT_METHOD)
    assert cat.failed == 1
    assert cat.failure_details[0].reason == FailureReason.VALIDATION_ERROR


@pytest.mark.asyncio
async def test_ecm_settings_does_not_ask_to_re_enter_the_retired_shared_fields(monkeypatch):
    """A standard artifact writes the sentinel for every credential-class
    settings field, the three retired Discord/Telegram fields included. They
    have no field in the UI any more (the destinations travel in the
    alert-methods category), so a re-entry item for them could never be
    cleared (the bead posm1 rule). Other sentinels still are action items."""
    from config import DispatcharrSettings
    from dbas.importers import ecm_settings as ecm_settings_mod

    current = DispatcharrSettings()
    monkeypatch.setattr(ecm_settings_mod, "get_settings", lambda: current)
    monkeypatch.setattr(ecm_settings_mod, "save_settings", lambda s: None)

    report = RestoreReport(is_dry_run=False)
    await ecm_settings_mod.import_ecm_settings(
        archive_settings={
            "discord_webhook_url": REDACTION_SENTINEL,
            "telegram_bot_token": REDACTION_SENTINEL,
            "telegram_chat_id": REDACTION_SENTINEL,
            "smtp_password": REDACTION_SENTINEL,
        },
        selected=True,
        report=report,
        is_dry_run=False,
    )

    assert [d.fields for d in report.credential_reentry_details] == [["smtp_password"]]


@pytest.mark.asyncio
async def test_destinations_the_archive_does_not_name_are_left_alone(async_client, test_session):
    test_session.add(AlertMethod(
        name="Local only", method_type="discord", enabled=True,
        config=json.dumps({"webhook_url": WEBHOOK}),
    ))
    test_session.commit()

    await _import([{"name": "Email", "method_type": "smtp", "config": {"to_emails": ["a@example.test"]}}])

    assert set(_snapshot(test_session)) == {("discord", "Local only"), ("smtp", "Email")}
