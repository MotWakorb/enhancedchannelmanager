"""Generic webhook through the real dispatcher (GH #1026 part 2, bead 8hatb).

Real: ``create_notification_internal`` / ``_dispatch_to_alert_channels`` /
the direct ``alert_methods.send_alert`` path EPG, M3U and the prober use, the
``AlertMethodManager`` (severity toggle, ``alert_sources`` category filter,
digest buffer), ``WebhookMethod`` and the production ``SSRFPinnedTransport``.
Faked: DNS (pinned) and the socket (an ``httpx.MockTransport`` under the
pinned transport).
"""
import json

import httpx
import pytest

import alert_methods
import alert_methods_webhook
from alert_methods_webhook import WebhookMethod
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests.conftest import patch_ssrf_dns

ERRORS_URL = "https://errors.example.com/hook"
ALL_URL = "https://all.example.com/hook"


@pytest.fixture
def webhooks(alert_dispatch, monkeypatch):  # noqa: F811 -- pytest fixture injection
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    received = []

    def _handler(request):
        received.append((request.headers["host"], json.loads(request.content)))
        return httpx.Response(204)

    monkeypatch.setattr(
        alert_methods_webhook, "_transport",
        lambda: SSRFPinnedTransport(inner=httpx.MockTransport(_handler), mode=SSRFMode.LAN_FRIENDLY),
    )
    with patch_ssrf_dns("93.184.216.34"):
        yield alert_dispatch, received


def _to(received, host):
    return [body for got_host, body in received if got_host == host]


async def test_each_destination_applies_its_own_severity_and_category_filters(webhooks):
    dispatch, received = webhooks
    dispatch.add_method(
        "webhook", {"webhook_url": ERRORS_URL}, name="errors",
        notify_info=False, notify_success=False, notify_warning=False, notify_error=True,
    )
    dispatch.add_method(
        "webhook", {"webhook_url": ALL_URL}, name="all-but-epg",
        alert_sources=json.dumps({"epg_refresh": {"enabled": False}}),
    )

    results = await dispatch.dispatch(
        title="EPG failed", message="Guide A 502", notification_type="error",
        alert_category="epg_refresh", entity_id=4,
    )
    assert results["webhook"] is True
    assert [b["category"] for b in _to(received, "errors.example.com")] == ["epg_refresh"]
    assert _to(received, "all.example.com") == []

    received.clear()
    await dispatch.dispatch(
        title="Task done", message="ok", notification_type="info", alert_category="task_results",
    )
    assert _to(received, "errors.example.com") == []
    [body] = _to(received, "all.example.com")
    assert (body["schema_version"], body["severity"], body["category"], body["title"]) == (
        "ecm.alert.v1", "info", "task_results", "Task done",
    )


async def test_task_with_every_legacy_channel_off_still_reaches_webhooks(webhooks):
    # The email / Discord / Telegram switches do not silence a webhook; only
    # its own send_to_webhook toggle does (0m06f.7.1), and a missing key is on.
    dispatch, received = webhooks
    dispatch.add_method("webhook", {"webhook_url": ALL_URL})
    await dispatch.dispatch(
        title="Task", message="m", notification_type="warning", alert_category="task_results",
        channel_settings={"send_to_email": False, "send_to_discord": False, "send_to_telegram": False},
    )
    assert len(_to(received, "all.example.com")) == 1


async def test_direct_send_alert_path_honours_entity_filter(webhooks):
    dispatch, received = webhooks
    dispatch.add_method(
        "webhook", {"webhook_url": ALL_URL},
        alert_sources=json.dumps({"m3u_refresh": {"filter_mode": "only_selected", "account_ids": [7]}}),
    )
    await alert_methods.send_alert(
        title="M3U", message="account 3", notification_type="error",
        alert_category="m3u_refresh", entity_id=3, metadata={"account_id": 3},
    )
    await alert_methods.send_alert(
        title="M3U", message="account 7", notification_type="error",
        alert_category="m3u_refresh", entity_id=7,
        metadata={"account_id": 7, "account_name": "Provider B"},
    )
    await dispatch.flush()
    [body] = _to(received, "all.example.com")
    assert body["category"] == "m3u_refresh"
    assert (body["source"], body["entity_id"]) == ("Provider B", "7")
    assert body["metadata"] == {"account_id": 7, "account_name": "Provider B"}
