"""The M3U change digest delivered to generic webhooks (bead enhancedchannelmanager-0m06f.7.2).

The digest settings gain ``send_to_webhook`` (off by default, so existing
digest settings deliver exactly as before). When on, every enabled generic
webhook alert method whose own filters take an Info alert in the M3U
refreshes category (the rule the Discord digest already uses) receives one
``ecm.alert.v1`` document with ``category: m3u_digest``, a summary title and
message, and the digest content as bounded, credential-scrubbed metadata.

Real: ``M3UDigestTask.execute`` over the in-memory database, ``WebhookMethod``
and the production ``SSRFPinnedTransport`` (the 8hatb send path, so the SSRF
check, the no-redirect rule and the delivery deadline apply). Faked: DNS and
the socket (an ``httpx.MockTransport`` under the pinned transport).
"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import alert_methods
import alert_methods_webhook
import database
from alert_methods_webhook import WebhookMethod
from models import M3UChangeLog, M3UDigestSettings
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests.conftest import patch_ssrf_dns

HOOK_A = "https://a.example.com/hook"
HOOK_B = "https://b.example.com/hook"
SECRET = "hunter2-" + "s3cr3t"
CREDENTIAL_URL = f"http://ops:{SECRET}@provider.example/get.php?username=ops&password={SECRET}"


@pytest.fixture
def receiver(alert_dispatch, monkeypatch):  # noqa: F811 -- pytest fixture injection
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    state = {"status": 204, "received": []}

    def _handler(request):
        state["received"].append((request.headers["host"], json.loads(request.content)))
        return httpx.Response(state["status"])

    monkeypatch.setattr(
        alert_methods_webhook, "_transport",
        lambda: SSRFPinnedTransport(inner=httpx.MockTransport(_handler), mode=SSRFMode.LAN_FRIENDLY),
    )
    with patch_ssrf_dns("93.184.216.34"):
        yield alert_dispatch, state


def _settings(session, **overrides):
    values = dict(
        enabled=True, frequency="daily", include_group_changes=True,
        include_stream_changes=True, show_detailed_list=True, min_changes_threshold=1,
        send_to_webhook=True,
    )
    values.update(overrides)
    row = M3UDigestSettings(**values)
    session.add(row)
    session.commit()
    return row


def _change(session, account_id, change_type="streams_added", group_name="News", count=1,
            names=None, minutes_ago=5):
    row = M3UChangeLog(
        m3u_account_id=account_id, change_type=change_type, group_name=group_name,
        count=count, enabled=True,
        change_time=datetime.utcnow() - timedelta(minutes=minutes_ago),
    )
    row.set_stream_names(names or [])
    session.add(row)
    session.commit()
    return row


async def _run(**kwargs):
    from tasks.m3u_digest import M3UDigestTask

    return await M3UDigestTask().execute(**kwargs)


def _bodies(state, host=None):
    return [body for got_host, body in state["received"] if host is None or got_host == host]


# --- the payload -------------------------------------------------------------

async def test_digest_reaches_a_webhook_as_one_m3u_digest_document(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)
    _change(test_session, 7, "group_added", "Sports", 12, minutes_ago=10)
    _change(test_session, 9, "streams_removed", "News", 3, names=["BBC One", "ITV"], minutes_ago=5)

    result = await _run()

    [body] = _bodies(state)
    assert body["schema_version"] == "ecm.alert.v1"
    assert (body["category"], body["severity"]) == ("m3u_digest", "info")
    assert (body["source"], body["entity_id"]) == (None, None)
    assert body["title"] == "M3U Digest: 2 changes across 2 accounts"
    meta = body["metadata"]
    assert meta["is_test"] is False
    assert meta["change_count"] == 2
    assert meta["totals"] == {
        "groups_added": 1, "groups_removed": 0, "streams_added": 0, "streams_removed": 3,
    }
    assert [a["account_id"] for a in meta["accounts"]] == [7, 9]
    # Newest first, as the digest loads them.
    assert [(c["account_id"], c["change_type"], c["group_name"], c["count"]) for c in meta["changes"]] == [
        (9, "streams_removed", "News", 3), (7, "group_added", "Sports", 12),
    ]
    assert meta["changes"][0]["stream_names"] == ["BBC One", "ITV"]
    assert meta["changes_omitted"] == 0
    assert result.success is True
    assert result.details["webhook_success"] is True
    assert "webhook" in result.message


async def test_single_account_digest_carries_the_account_id_as_entity_id(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)
    _change(test_session, 7)

    await _run()

    [body] = _bodies(state)
    assert (body["source"], body["entity_id"]) == (None, "7")
    assert body["title"] == "M3U Digest: 1 change detected"


async def test_summary_only_setting_leaves_the_change_list_out(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session, show_detailed_list=False)
    _change(test_session, 7, names=["A"])
    _change(test_session, 7, names=["B"])

    await _run()

    [body] = _bodies(state)
    assert body["metadata"]["detailed"] is False
    assert body["metadata"]["changes"] == []
    assert body["metadata"]["changes_omitted"] == 2
    assert body["metadata"]["totals"]["streams_added"] == 2


async def test_credentials_in_provider_names_never_leave_ecm(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)
    # A long credential-bearing name is cut to the length cap; the cut must
    # not leave a half credential the scrubber no longer recognises.
    _change(test_session, 7, group_name=CREDENTIAL_URL, names=[CREDENTIAL_URL + "/" + "x" * 300])

    await _run()

    [body] = _bodies(state)
    assert SECRET not in json.dumps(body)
    assert "hunter2" not in json.dumps(body)


async def test_digest_metadata_is_bounded(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)
    for i in range(150):
        _change(test_session, 7, group_name=f"G{i}", count=30,
                names=[f"Stream {n} " + "y" * 300 for n in range(30)], minutes_ago=i + 1)

    await _run()

    [body] = _bodies(state)
    meta = body["metadata"]
    assert meta["change_count"] == 150
    assert len(meta["changes"]) == 100
    assert meta["changes_omitted"] == 50
    assert {len(c["stream_names"]) for c in meta["changes"]} == {5}
    assert {c["stream_names_omitted"] for c in meta["changes"]} == {25}
    assert max(len(n) for c in meta["changes"] for n in c["stream_names"]) <= 100
    assert len(json.dumps(body)) < 150_000


async def test_force_with_no_changes_sends_a_test_digest(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)

    result = await _run(force=True)

    [body] = _bodies(state)
    assert body["category"] == "m3u_digest"
    assert body["title"] == "M3U Digest Test"
    assert body["metadata"]["is_test"] is True
    assert body["metadata"]["change_count"] == 0
    assert result.success is True


@pytest.mark.docs_content
def test_the_guide_example_is_what_the_builder_produces():
    """The operator guide's m3u_digest example is real builder output."""
    import re

    from alert_methods import AlertMessage
    from alert_methods_webhook import build_payload
    from tasks.m3u_digest import (
        DIGEST_ALERT_CATEGORY, DIGEST_ALERT_SEVERITY, WEBHOOK_DIGEST_CATEGORY, build_webhook_digest,
    )

    def change(account, kind, group, count, names, when):
        row = M3UChangeLog(
            m3u_account_id=account, change_type=kind, group_name=group, count=count,
            enabled=True, change_time=datetime(2026, 12, 2, *when),
        )
        row.set_stream_names(names)
        return row

    digest = build_webhook_digest([
        change(7, "streams_added", "UK Sports", 3,
               ["Sky Sports Main Event", "Sky Sports F1", "TNT Sports 1"], (8, 41, 7)),
        change(7, "group_removed", "Test Channels", 2, [], (8, 40, 55)),
        change(9, "group_added", "US News", 12, [], (7, 15, 0)),
    ], datetime(2026, 12, 1, 8, 0, 0))
    built = build_payload(
        AlertMessage(title=digest.title, message=digest.message,
                     notification_type=DIGEST_ALERT_SEVERITY, alert_category=DIGEST_ALERT_CATEGORY),
        event_id="5d0c2a8e-6f1b-4f3e-9b8a-2c4d6e8f0a1b", timestamp=datetime(2026, 12, 2, 9, 0, 3),
        version="0.18.2-0141", category=WEBHOOK_DIGEST_CATEGORY,
        subject=(None, digest.entity_id), metadata=digest.metadata,
    )

    guide = Path(database.__file__).resolve().parents[1] / "docs/user_guide/notifications/generic-webhook.md"
    examples = [json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", guide.read_text(), re.S)]
    [example] = [e for e in examples if e.get("category") == "m3u_digest"]
    assert example == built


# --- routing -----------------------------------------------------------------

async def test_each_webhook_applies_its_own_filters_like_the_discord_digest(receiver, test_session):
    dispatch, state = receiver
    hook = "https://h{}.example.com/hook".format
    dispatch.add_method("webhook", {"webhook_url": hook(1)}, name="All")
    dispatch.add_method("webhook", {"webhook_url": hook(2)}, name="Info off", notify_info=False)
    dispatch.add_method("webhook", {"webhook_url": hook(3)}, name="No M3U",
                        alert_sources=json.dumps({"m3u_refresh": {"enabled": False}}))
    dispatch.add_method("webhook", {"webhook_url": hook(4)}, name="Disabled", enabled=False)
    dispatch.add_method("webhook", {"webhook_url": hook(5)}, name="Only 9", alert_sources=json.dumps(
        {"m3u_refresh": {"filter_mode": "only_selected", "account_ids": [9]}}))
    dispatch.add_method("webhook", {"webhook_url": hook(6)}, name="Only 7", alert_sources=json.dumps(
        {"m3u_refresh": {"filter_mode": "only_selected", "account_ids": [7]}}))
    _settings(test_session)
    _change(test_session, 7)

    result = await _run()

    assert sorted(host for host, _ in state["received"]) == ["h1.example.com", "h6.example.com"]
    first, second = (body["event_id"] for _, body in state["received"])
    assert first != second
    assert result.success is True


async def test_existing_digest_settings_send_nothing_to_webhooks(receiver, test_session):
    from tasks import m3u_digest

    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    row = M3UDigestSettings(enabled=True, frequency="daily", min_changes_threshold=1)
    row.set_email_recipients(["ops@example.com"])
    test_session.add(row)
    test_session.commit()
    assert row.send_to_webhook is False
    _change(test_session, 7)

    with patch.object(m3u_digest.M3UDigestTask, "_send_digest_email", AsyncMock(return_value=True)):
        result = await _run()

    assert state["received"] == []
    assert result.success is True
    assert result.details["webhook_enabled"] is False


async def test_no_destination_at_all_names_webhooks_in_the_reason(receiver, test_session):
    _settings(test_session, send_to_webhook=False)
    _change(test_session, 7)

    result = await _run()

    assert result.success is False
    assert "webhook" in result.message


# --- failures go through the 8hatb send path ----------------------------------

async def test_a_failed_webhook_delivery_fails_a_webhook_only_digest(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    state["status"] = 500
    _settings(test_session)
    _change(test_session, 7)

    result = await _run()

    assert len(state["received"]) == 1
    assert result.success is False
    assert result.message == "Failed to send M3U digest via webhook"


async def test_a_redirect_is_a_failed_delivery(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    state["status"] = 302
    _settings(test_session)
    _change(test_session, 7)

    result = await _run()

    assert len(state["received"]) == 1
    assert result.success is False


async def test_a_webhook_resolving_to_a_refused_address_is_never_contacted(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A})
    _settings(test_session)
    _change(test_session, 7)

    with patch_ssrf_dns("169.254.169.254"):
        result = await _run()

    assert state["received"] == []
    assert result.success is False


async def test_no_accepting_webhook_is_a_failed_webhook_delivery(receiver, test_session):
    dispatch, state = receiver
    dispatch.add_method("webhook", {"webhook_url": HOOK_A}, notify_info=False)
    _settings(test_session)
    _change(test_session, 7)

    result = await _run()

    assert state["received"] == []
    assert result.success is False


# --- settings API, settings flag and migration --------------------------------

async def test_settings_route_round_trips_send_to_webhook(async_client):
    with patch("routers.m3u_digest.journal"):
        put = await async_client.put("/api/m3u/digest/settings", json={"send_to_webhook": True})
    assert put.status_code == 200
    assert put.json()["send_to_webhook"] is True
    got = await async_client.get("/api/m3u/digest/settings")
    assert got.json()["send_to_webhook"] is True


async def test_test_digest_route_accepts_a_webhook_only_configuration(async_client, test_session):
    _settings(test_session)
    from task_scheduler import TaskResult

    done = TaskResult(success=True, message="Test sent successfully via webhook",
                      started_at=datetime.utcnow(), completed_at=datetime.utcnow())
    with patch("tasks.m3u_digest.M3UDigestTask.execute", AsyncMock(return_value=done)):
        response = await async_client.post("/api/m3u/digest/test")
    assert response.status_code == 200
    assert response.json()["success"] is True


async def test_general_settings_report_whether_a_webhook_destination_exists(async_client, test_session):
    from models import AlertMethod

    before = (await async_client.get("/api/settings")).json()
    test_session.add(AlertMethod(
        name="Hook", method_type="webhook", enabled=True, config=json.dumps({"webhook_url": HOOK_A}),
    ))
    test_session.commit()
    after = (await async_client.get("/api/settings")).json()
    assert (before["webhook_configured"], after["webhook_configured"]) == (False, True)


def test_migration_leaves_existing_digest_settings_off_for_webhooks(tmp_path):
    url = f"sqlite:///{tmp_path / 'digest.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0059")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO m3u_digest_settings (enabled, frequency, include_group_changes, "
            "include_stream_changes, show_detailed_list, min_changes_threshold, send_to_discord, "
            "created_at, updated_at) VALUES (1, 'daily', 1, 1, 1, 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    command.upgrade(config, "0060")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT send_to_webhook FROM m3u_digest_settings")).scalar_one() == 0

    command.upgrade(config, "head")
    assert database._schema_matches_head(engine) is True
    command.downgrade(config, "0059")
    columns = {c["name"] for c in inspect(engine).get_columns("m3u_digest_settings")}
    assert "send_to_webhook" not in columns
    engine.dispose()
