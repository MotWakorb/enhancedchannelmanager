"""Generic webhook alert methods in backups and restores (GH #1026 part 2).

A webhook's secrets are its URL (``webhook_url``, already in the alert-method
credential vocabulary) and every custom header VALUE. Contracts:

* **Producer.** A standard artifact (journal.db copy and the DBAS
  ``alert_methods`` category, one shared policy) carries the sentinel for the
  URL and for each header value; header NAMES survive so the operator knows
  what to re-enter. A credential-carrying artifact keeps the values.
* **Legacy ZIP restore** (whole journal.db swap, merge back by row id): a
  sentinel never overwrites a real secret; a header value is restored only
  for the same destination URL.
* **DBAS restore** (match by type + name): same rules; a crafted artifact
  cannot pair this instance's header secret with a different URL; a header
  that cannot be resolved is dropped, reported for re-entry, and the
  destination restored disabled.
"""
import json
import sqlite3

import pytest
import yaml

import alert_methods
from alert_methods_webhook import WebhookMethod
from credential_sentinel import REDACTION_SENTINEL, collect_credential_values
from dbas.importers.alert_methods import import_alert_methods
from dbas.restore_contracts import EntityType, RestoreReport, SkipReason
from models import AlertMethod
from routers import backup as backup_mod
from security import ssrf
from security.ssrf import SSRFMode
from tests.conftest import patch_ssrf_dns

URL = "https://hooks.example.com/api/webhook/<synthetic-hook-id>"
ATTACKER_URL = "https://attacker.example.net/collect"
BEARER = "Bearer <synthetic-webhook-bearer>"
API_KEY = "<synthetic-x-api-key>"
CONFIG = {"webhook_url": URL, "headers": {"Authorization": BEARER, "X-Api-Key": API_KEY}, "timeout_seconds": 7}
REDACTED_CONFIG = {
    "webhook_url": REDACTION_SENTINEL,
    "headers": {"Authorization": REDACTION_SENTINEL, "X-Api-Key": REDACTION_SENTINEL},
    "timeout_seconds": 7,
}


@pytest.fixture(autouse=True)
def _webhook_registered(monkeypatch):
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    monkeypatch.setattr(ssrf, "get_ssrf_mode", lambda: SSRFMode.LAN_FRIENDLY)


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------
def test_scrub_policy_redacts_url_and_every_header_value():
    cfg = json.loads(json.dumps(CONFIG))
    assert backup_mod._scrub_alert_method_config("webhook", cfg) is True
    assert cfg == REDACTED_CONFIG


def test_header_values_are_harvested_for_the_log_scrubber():
    secrets, _ = collect_credential_values({"method_type": "webhook", "config": CONFIG})
    assert {URL, BEARER, API_KEY} <= secrets


def _journal(path, rows):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE alert_methods (id INTEGER PRIMARY KEY, name TEXT, method_type TEXT, config TEXT)"
        )
        for row_id, method_type, config in rows:
            conn.execute(
                "INSERT INTO alert_methods (id, name, method_type, config) VALUES (?,?,?,?)",
                (row_id, "hook", method_type, json.dumps(config)),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _journal_configs(path):
    conn = sqlite3.connect(str(path))
    try:
        return {row_id: json.loads(raw) for row_id, raw in conn.execute("SELECT id, config FROM alert_methods")}
    finally:
        conn.close()


def test_standard_journal_copy_carries_no_webhook_secret(tmp_path):
    path = _journal(tmp_path / "journal.db", [(1, "webhook", CONFIG)])
    backup_mod._scrub_journal_db_in_place(path)
    assert _journal_configs(path)[1] == REDACTED_CONFIG
    raw = path.read_bytes()
    for secret in (URL, BEARER, API_KEY):
        assert secret.encode() not in raw


async def _produce(monkeypatch, include_credentials):
    monkeypatch.setattr(
        backup_mod, "RESTORABLE_SECTIONS",
        {"alert_methods": backup_mod.RESTORABLE_SECTIONS["alert_methods"]},
    )
    payloads, _warnings, _count = await backup_mod._gather_redacted_categories(
        include_credentials=include_credentials,
    )
    return payloads["alert_methods.yaml"]


def _seed(session, config=CONFIG, name="Home Assistant", enabled=True):
    session.add(AlertMethod(
        name=name, method_type="webhook", enabled=enabled, config=json.dumps(config),
        notify_info=False, notify_success=True, notify_warning=True, notify_error=True,
    ))
    session.commit()


async def test_dbas_category_standard_and_credential_modes(async_client, test_session, monkeypatch):
    _seed(test_session)
    text = await _produce(monkeypatch, include_credentials=False)
    for secret in (URL, BEARER, API_KEY):
        assert secret not in text
    [row] = yaml.safe_load(text)["database"]["alert_methods"]
    assert row["config"] == REDACTED_CONFIG

    text = await _produce(monkeypatch, include_credentials=True)
    [row] = yaml.safe_load(text)["database"]["alert_methods"]
    assert row["config"] == CONFIG


# ---------------------------------------------------------------------------
# Legacy ZIP restore: journal.db swap + merge-back by row id
# ---------------------------------------------------------------------------
def _merge(tmp_path, local_config, archived_config, local_type="webhook"):
    live = _journal(tmp_path / "live.db", [(1, local_type, local_config)])
    prior = backup_mod._capture_existing_alert_method_configs(live)
    restored = _journal(tmp_path / "restored.db", [(1, "webhook", archived_config)])
    backup_mod._merge_alert_method_creds_after_restore(prior, restored)
    return _journal_configs(restored)[1]


def test_zip_restore_merges_back_url_and_headers_for_the_same_destination(tmp_path):
    assert _merge(tmp_path, CONFIG, REDACTED_CONFIG) == CONFIG


def test_zip_restore_never_pairs_a_local_header_with_a_different_url(tmp_path):
    archived = {**REDACTED_CONFIG, "webhook_url": ATTACKER_URL}
    merged = _merge(tmp_path, CONFIG, archived)
    assert merged["webhook_url"] == ATTACKER_URL
    assert BEARER not in json.dumps(merged)
    assert API_KEY not in json.dumps(merged)
    # Fail closed: the sentinel stays, so the sender refuses the row (it
    # never posts to that URL without the header the operator configured).
    assert merged["headers"] == {"Authorization": REDACTION_SENTINEL, "X-Api-Key": REDACTION_SENTINEL}
    assert WebhookMethod.check_shape(merged)[0] is False


def test_zip_restore_takes_nothing_from_a_different_type_row(tmp_path):
    merged = _merge(tmp_path, {"webhook_url": "https://discord.com/api/webhooks/1/x"}, REDACTED_CONFIG,
                    local_type="discord")
    assert merged["webhook_url"] == REDACTION_SENTINEL
    assert BEARER not in json.dumps(merged)


def test_zip_restore_keeps_a_legacy_unredacted_artifact(tmp_path):
    archived = {"webhook_url": ATTACKER_URL, "headers": {"Authorization": "Bearer <archived>"}}
    assert _merge(tmp_path, CONFIG, archived) == archived


# ---------------------------------------------------------------------------
# DBAS restore: match by (type, name)
# ---------------------------------------------------------------------------
async def _import(rows):
    report = RestoreReport(is_dry_run=False)
    await import_alert_methods(archive_rows=rows, selected=True, report=report)
    return report


def _archived(config, name="Home Assistant"):
    return {
        "name": name, "method_type": "webhook", "enabled": True, "config": config,
        "notify_info": False, "notify_success": True, "notify_warning": True, "notify_error": True,
        "alert_sources": None,
    }


def _local(session, name="Home Assistant"):
    session.expire_all()
    row = session.query(AlertMethod).filter_by(method_type="webhook", name=name).one()
    return row.enabled, json.loads(row.config)


async def test_dbas_standard_restore_onto_same_instance_keeps_real_secrets(async_client, test_session):
    _seed(test_session)
    with patch_ssrf_dns("93.184.216.34"):
        await _import([_archived(REDACTED_CONFIG)])
    assert _local(test_session) == (True, CONFIG)


async def test_dbas_crafted_artifact_cannot_reaim_local_headers(async_client, test_session):
    _seed(test_session)
    with patch_ssrf_dns("93.184.216.34"):
        report = await _import([_archived({**REDACTED_CONFIG, "webhook_url": ATTACKER_URL})])
    enabled, config = _local(test_session)
    assert BEARER not in json.dumps(config)
    assert API_KEY not in json.dumps(config)
    assert REDACTION_SENTINEL not in json.dumps(config)
    assert enabled is False
    [detail] = report.credential_reentry_details
    assert sorted(detail.fields) == ["headers.Authorization", "headers.X-Api-Key"]


async def test_dbas_standard_restore_on_new_install_is_disabled_with_reentry(async_client, test_session):
    with patch_ssrf_dns("93.184.216.34"):
        report = await _import([_archived(REDACTED_CONFIG)])
    enabled, config = _local(test_session)
    assert enabled is False
    assert REDACTION_SENTINEL not in json.dumps(config)
    assert report.category(EntityType.ALERT_METHOD).created == 1
    [detail] = report.credential_reentry_details
    assert sorted(detail.fields) == ["headers.Authorization", "headers.X-Api-Key", "webhook_url"]


async def test_dbas_credential_restore_on_new_install_validates_ssrf(async_client, test_session):
    with patch_ssrf_dns("169.254.169.254"):
        report = await _import([_archived(CONFIG)])
    assert test_session.query(AlertMethod).filter_by(method_type="webhook").count() == 0
    # Bead lbkez: a refused destination is skipped with a note, not failed.
    cat = report.category(EntityType.ALERT_METHOD)
    assert (cat.skipped, cat.failed) == (1, 0)
    assert cat.skip_details[0].reason == SkipReason.DESTINATION_REFUSED
