"""Per-task "send to webhook" toggle (bead enhancedchannelmanager-0m06f.7.1).

A scheduled task's ``send_to_webhook`` switch covers every generic webhook
alert method, the way ``send_to_discord`` covers every Discord one. It
defaults on, which keeps today's delivery: before the toggle existed a
webhook received every task result the task-level gates (``send_alerts`` and
the ``alert_on_*`` severities) let through, filtered only by the webhook's own
severities and categories.

Real: the dispatcher, the alert manager and ``WebhookMethod`` over the pinned
transport (the 8hatb harness); the task registry and the YAML restore over the
in-memory database; the 0059 migration on a scratch SQLite file. Faked: DNS
and the socket.
"""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import alert_methods
import alert_methods_webhook
import database
from alert_methods_webhook import WebhookMethod
from models import ScheduledTask
from security.ssrf import SSRFMode
from security.stream_outbound import SSRFPinnedTransport
from task_engine import TaskEngine
from task_registry import TaskRegistry
from tasks.journal_noise_purge import JournalNoisePurgeTask
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests.conftest import patch_ssrf_dns

HOOK_URL = "https://hooks.example.com/ecm"
LEGACY_OFF = {"send_to_email": False, "send_to_discord": False, "send_to_telegram": False}


@pytest.fixture
def webhooks(alert_dispatch, monkeypatch):  # noqa: F811 -- pytest fixture injection
    monkeypatch.setitem(alert_methods._method_registry, "webhook", WebhookMethod)
    received = []

    def _handler(request):
        received.append(json.loads(request.content))
        return httpx.Response(204)

    monkeypatch.setattr(
        alert_methods_webhook, "_transport",
        lambda: SSRFPinnedTransport(inner=httpx.MockTransport(_handler), mode=SSRFMode.LAN_FRIENDLY),
    )
    with patch_ssrf_dns("93.184.216.34"):
        alert_dispatch.add_method("webhook", {"webhook_url": HOOK_URL})
        yield alert_dispatch, received


# --- dispatch semantics -----------------------------------------------------

async def test_task_with_webhook_toggle_off_sends_nothing_to_webhooks(webhooks):
    dispatch, received = webhooks
    results = await dispatch.dispatch(
        title="Task", message="m", notification_type="warning", alert_category="task_results",
        channel_settings={**LEGACY_OFF, "send_to_webhook": False},
    )
    assert received == []
    assert results["webhook"] is None


async def test_task_with_webhook_toggle_on_reaches_webhooks_with_other_channels_off(webhooks):
    dispatch, received = webhooks
    results = await dispatch.dispatch(
        title="Task", message="m", notification_type="warning", alert_category="task_results",
        channel_settings={**LEGACY_OFF, "send_to_webhook": True},
    )
    assert [body["title"] for body in received] == ["Task"]
    assert results["webhook"] is True


async def test_webhook_toggle_off_leaves_other_destinations_alone(webhooks):
    dispatch, received = webhooks
    dispatch.add_discord()
    await dispatch.dispatch(
        title="Task", message="m", notification_type="warning", alert_category="task_results",
        channel_settings={"send_to_email": False, "send_to_discord": True,
                          "send_to_telegram": False, "send_to_webhook": False},
    )
    assert received == []
    assert len(dispatch.outbox.discord_embeds()) == 1


async def test_settings_without_the_webhook_key_keep_delivering(webhooks):
    # Callers that predate the toggle (and rows read before 0059) send no
    # send_to_webhook key; that must mean "on", today's behaviour.
    dispatch, received = webhooks
    await dispatch.dispatch(
        title="Task", message="m", notification_type="warning", alert_category="task_results",
        channel_settings=LEGACY_OFF,
    )
    assert len(received) == 1


# --- the task engine reads the toggle ---------------------------------------

def _scheduled_task(**overrides):
    values = {
        "send_alerts": True, "alert_on_success": True, "alert_on_warning": True,
        "alert_on_error": True, "alert_on_info": False, "send_to_email": True,
        "send_to_discord": True, "send_to_telegram": True, "send_to_webhook": True,
        "show_notifications": True,
    }
    values.update(overrides)
    return MagicMock(**values)


@pytest.mark.parametrize("show_notifications", [True, False])
async def test_task_result_carries_the_task_webhook_toggle(show_notifications):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = _scheduled_task(
        send_to_webhook=False, show_notifications=show_notifications,
    )
    create_notification = AsyncMock(return_value={"id": 1})
    dispatch = AsyncMock()
    with patch("task_engine.get_session", return_value=session), patch(
        "services.notification_service.create_notification_internal", create_notification,
    ), patch("services.notification_service._dispatch_to_alert_channels", dispatch), patch(
        "task_engine.asyncio.create_task", side_effect=lambda coro: coro.close(),
    ):
        await TaskEngine()._notify_task_result(
            task_name="EPG Refresh", task_id="epg_refresh", notification_type="success",
            title="Task complete", message="Done",
        )
    captured = create_notification if show_notifications else dispatch
    assert captured.call_args.kwargs["channel_settings"]["send_to_webhook"] is False


# --- storage, API and backup ------------------------------------------------

def test_new_scheduled_task_sends_to_webhooks_by_default(test_session):
    task = ScheduledTask(task_id="epg_refresh", task_name="EPG Refresh", schedule_type="manual")
    test_session.add(task)
    test_session.commit()
    assert task.send_to_webhook is True
    assert task.to_dict()["send_to_webhook"] is True


def test_registry_update_persists_the_webhook_toggle(monkeypatch, test_session):
    monkeypatch.setattr("task_registry.get_session", lambda: test_session)
    registry = TaskRegistry()
    registry.register(JournalNoisePurgeTask)
    test_session.add(ScheduledTask(
        task_id="journal_noise_purge", task_name="Journal Noise Purge", schedule_type="manual",
    ))
    test_session.commit()

    registry.update_task_config("journal_noise_purge", send_to_webhook=False)

    row = test_session.query(ScheduledTask).filter_by(task_id="journal_noise_purge").one()
    test_session.refresh(row)
    assert row.send_to_webhook is False
    assert row.send_to_discord is True


async def test_patch_route_passes_the_webhook_toggle_to_the_registry(async_client):
    registry = MagicMock()
    registry.update_task_config.return_value = {"task_id": "stream_probe"}
    with patch("task_registry.get_registry", return_value=registry):
        response = await async_client.patch("/api/tasks/stream_probe", json={"send_to_webhook": False})
    assert response.status_code == 200
    assert registry.update_task_config.call_args.kwargs["send_to_webhook"] is False


async def test_task_read_route_reports_the_webhook_toggle(async_client, test_session):
    test_session.add(ScheduledTask(
        task_id="stream_probe", task_name="Stream Probe", schedule_type="manual",
        send_to_webhook=False,
    ))
    test_session.commit()
    registry = MagicMock()
    registry.get_task_status.return_value = {"task_id": "stream_probe", "status": "idle"}
    registry.get_all_task_statuses.return_value = [{"task_id": "stream_probe", "status": "idle"}]
    with patch("task_registry.get_registry", return_value=registry), patch(
        "schedule_calculator.describe_schedule", MagicMock(return_value="Manual"),
    ):
        one = await async_client.get("/api/tasks/stream_probe")
        every = await async_client.get("/api/tasks")
    assert one.json()["send_to_webhook"] is False
    assert every.json()["tasks"][0]["send_to_webhook"] is False


def test_yaml_restore_carries_the_webhook_toggle_and_defaults_it_on(monkeypatch, test_session):
    from routers import backup

    monkeypatch.setattr(backup, "get_session", lambda: test_session)
    backup._restore_scheduled_tasks([
        {"task_id": "stream_probe", "task_name": "Stream Probe", "send_to_webhook": False},
        # A backup taken before the toggle existed.
        {"task_id": "epg_refresh", "task_name": "EPG Refresh"},
    ])
    rows = {row.task_id: row.send_to_webhook for row in test_session.query(ScheduledTask).all()}
    assert rows == {"stream_probe": False, "epg_refresh": True}


# --- migration 0059 ---------------------------------------------------------

def _columns(engine) -> set:
    return {column["name"] for column in inspect(engine).get_columns("scheduled_tasks")}


def test_migration_turns_the_toggle_on_for_existing_tasks_and_round_trips(tmp_path):
    url = f"sqlite:///{tmp_path / 'toggle.db'}"
    config = Config(str(Path(database.ALEMBIC_INI_PATH)))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0058")
    engine = create_engine(url)
    assert "send_to_webhook" not in _columns(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO scheduled_tasks (task_id, task_name, enabled, schedule_type, send_alerts, "
            "alert_on_success, alert_on_warning, alert_on_error, alert_on_info, send_to_email, "
            "send_to_discord, send_to_telegram, show_notifications, created_at, updated_at) "
            "VALUES ('stream_probe', 'Stream Probe', 1, 'manual', 1, 1, 1, 1, 0, 0, 0, 0, 1, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    command.upgrade(config, "0059")
    with engine.connect() as connection:
        value = connection.execute(text(
            "SELECT send_to_webhook FROM scheduled_tasks WHERE task_id='stream_probe'"
        )).scalar_one()
    assert value == 1

    command.upgrade(config, "head")
    assert database._schema_matches_head(engine) is True
    command.downgrade(config, "0058")
    assert "send_to_webhook" not in _columns(engine)
    command.upgrade(config, "0059")
    assert "send_to_webhook" in _columns(engine)
    engine.dispose()
