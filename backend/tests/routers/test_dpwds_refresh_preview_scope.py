"""dpwds: a dry run previewed AS the M3U refresh runs only the rules a refresh runs.

The unattended refresh executes enabled ``run_on_refresh`` standard rules and
enabled event_sync rules that opted in with ``auto_run`` (both inside their
active date window). A preview that ran EVERY enabled rule would predict
deferrals the refresh would never perform. ``POST /run`` with
``preview_trigger: "m3u_refresh"`` therefore scopes itself with the same
selector the refresh task uses (``select_refresh_eligible_rules``).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from models import ChannelPipelineRule
from routers import channel_pipeline as router_module
from routers.channel_pipeline import RunPipelinePreviewableRequest
from tasks.channel_pipeline import select_refresh_eligible_rules
from tests.fixtures.operator_clock import operator_clock

# The refresh selector compares active windows with the operator's local date
# (``operator_today()`` in tasks/channel_pipeline.py: the Settings timezone,
# UTC when unset; bead oo2mx). A host-local ``date.today()`` here was a day
# ahead of the selector's UTC date east of UTC early in the local day, which
# kept rule 4's closed window open (bead 49so8). Every test runs on a frozen
# operator clock instead: 00:30 on the 15th in Tokyo, while UTC is still the
# 14th, and TODAY is that frozen operator date.
FROZEN_UTC_NOW = datetime(2026, 3, 14, 15, 30)
FROZEN_OPERATOR_TIMEZONE = "Asia/Tokyo"
TODAY = date(2026, 3, 15)


@pytest.fixture(autouse=True)
def _frozen_operator_clock():
    with operator_clock(FROZEN_UTC_NOW, FROZEN_OPERATOR_TIMEZONE):
        yield


def _rule(session, rule_id, **kw):
    fields = dict(
        id=rule_id, name=f"Rule {rule_id}", enabled=True, run_on_refresh=False,
        priority=rule_id, conditions='[{"type":"always"}]', actions='[{"type":"skip"}]',
    )
    fields.update(kw)
    session.add(ChannelPipelineRule(**fields))


def _seed(session):
    _rule(session, 1, run_on_refresh=True)                       # eligible
    _rule(session, 2, run_on_refresh=False)                      # no refresh opt-in
    _rule(session, 3, run_on_refresh=True, enabled=False)        # disabled
    _rule(session, 4, run_on_refresh=True,
          active_until=TODAY - timedelta(days=1))                # window closed
    _rule(session, 5, run_on_refresh=True,
          active_from=TODAY - timedelta(days=1))                 # in window
    _rule(session, 6, event_sync_config=json.dumps({"auto_run": True}))   # eligible ES
    _rule(session, 7, event_sync_config=json.dumps({"auto_run": False}))  # ES, no opt-in
    # run_on_refresh on an event_sync rule is NOT the opt-in (auto_run is).
    _rule(session, 8, run_on_refresh=True,
          event_sync_config=json.dumps({"auto_run": False}))
    session.commit()


def test_selector_returns_exactly_the_refresh_executed_rules(test_session):
    _seed(test_session)
    ids, names = select_refresh_eligible_rules(test_session)
    assert sorted(ids) == [1, 5, 6]
    assert len(names) == len(ids)


@pytest.fixture
def refresh_task(monkeypatch):
    """The registry's auto_creation task: enabled, no account scope, breaker clear."""
    from types import SimpleNamespace
    task = SimpleNamespace(is_enabled=True, m3u_account_ids=[])
    registry = MagicMock()
    registry.get_task_instance.return_value = task
    monkeypatch.setattr("task_registry.get_registry", lambda: registry)
    monkeypatch.setattr(
        "tasks.channel_pipeline.get_settings",
        lambda: SimpleNamespace(auto_creation_run_on_refresh_disabled=False),
    )
    monkeypatch.delenv("ECM_DISABLE_RUN_ON_REFRESH", raising=False)
    return task


@pytest.fixture
def captured(monkeypatch, test_session, refresh_task):
    monkeypatch.setattr("database._SessionLocal", sessionmaker(
        bind=test_session.get_bind(), expire_on_commit=False,
    ))
    calls = {}
    engine = MagicMock()

    def run_pipeline(**kwargs):
        calls["run_pipeline"] = kwargs
        return MagicMock()

    engine.run_pipeline.side_effect = run_pipeline
    monkeypatch.setattr(router_module, "_ensure_engine", AsyncMock(return_value=engine))
    monkeypatch.setattr(
        router_module, "_create_pending_execution",
        lambda **kw: calls.setdefault("create", kw) and 41,
    )
    monkeypatch.setattr(
        router_module, "_supervise_background_pipeline", lambda *a, **kw: None,
    )
    return calls


@pytest.mark.asyncio
async def test_refresh_preview_runs_only_refresh_eligible_rules(captured, test_session):
    _seed(test_session)
    response = await router_module.run_auto_creation_pipeline(
        RunPipelinePreviewableRequest(dry_run=True, preview_trigger="m3u_refresh"),
        _admin=None, caller_is_mcp=False,
    )
    assert response.status_code == 202
    assert sorted(captured["run_pipeline"]["rule_ids"]) == [1, 5, 6]
    assert captured["run_pipeline"]["triggered_by"] == "m3u_refresh"
    assert captured["run_pipeline"]["dry_run"] is True
    assert json.loads(response.body)["rule_ids"] == captured["run_pipeline"]["rule_ids"]


@pytest.mark.asyncio
async def test_refresh_preview_with_no_eligible_rule_is_refused_not_widened(captured, test_session):
    """An empty rule_ids list would mean EVERY enabled rule to the engine."""
    _rule(test_session, 1, run_on_refresh=False)
    test_session.commit()
    with pytest.raises(HTTPException) as caught:
        await router_module.run_auto_creation_pipeline(
            RunPipelinePreviewableRequest(dry_run=True, preview_trigger="m3u_refresh"),
            _admin=None, caller_is_mcp=False,
        )
    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "no_refresh_rules"
    assert "run_pipeline" not in captured and "create" not in captured


@pytest.mark.asyncio
async def test_plain_dry_run_still_runs_every_enabled_rule(captured, test_session):
    _seed(test_session)
    await router_module.run_auto_creation_pipeline(
        RunPipelinePreviewableRequest(dry_run=True),
        _admin=None, caller_is_mcp=False,
    )
    assert captured["run_pipeline"]["rule_ids"] is None
    assert captured["run_pipeline"]["triggered_by"] == "api"


@pytest.mark.asyncio
async def test_explicit_rule_ids_are_respected_with_the_preview(captured, test_session):
    _seed(test_session)
    await router_module.run_auto_creation_pipeline(
        RunPipelinePreviewableRequest(
            dry_run=True, preview_trigger="m3u_refresh", rule_ids=[2],
        ),
        _admin=None, caller_is_mcp=False,
    )
    assert captured["run_pipeline"]["rule_ids"] == [2]


async def _preview(**kw):
    return await router_module.run_auto_creation_pipeline(
        RunPipelinePreviewableRequest(dry_run=True, preview_trigger="m3u_refresh", **kw),
        _admin=None, caller_is_mcp=False,
    )


@pytest.mark.asyncio
async def test_empty_rule_ids_are_scoped_like_none(captured, test_session):
    _seed(test_session)
    await _preview(rule_ids=[])
    assert sorted(captured["run_pipeline"]["rule_ids"]) == [1, 5, 6]


@pytest.mark.asyncio
async def test_409_wording_uses_the_ui_label(captured, test_session):
    _rule(test_session, 1, run_on_refresh=False)
    test_session.commit()
    with pytest.raises(HTTPException) as caught:
        await _preview()
    assert "Run on M3U refresh" in caught.value.detail["message"]
    assert "Run after M3U refresh" not in caught.value.detail["message"]


@pytest.mark.asyncio
async def test_disabled_refresh_task_refuses_the_preview(captured, refresh_task, test_session):
    _seed(test_session)
    refresh_task.is_enabled = False
    with pytest.raises(HTTPException) as caught:
        await _preview()
    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "refresh_suppressed"
    assert "disabled" in caught.value.detail["message"].lower()
    assert "run_pipeline" not in captured


@pytest.mark.asyncio
async def test_tripped_breaker_refuses_the_preview(captured, monkeypatch, test_session):
    from types import SimpleNamespace
    _seed(test_session)
    monkeypatch.setattr(
        "tasks.channel_pipeline.get_settings",
        lambda: SimpleNamespace(auto_creation_run_on_refresh_disabled=True),
    )
    with pytest.raises(HTTPException) as caught:
        await _preview()
    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "refresh_suppressed"
    assert "circuit breaker" in caught.value.detail["message"].lower()
    assert "run_pipeline" not in captured


@pytest.mark.asyncio
async def test_break_glass_env_refuses_the_preview(captured, monkeypatch, test_session):
    _seed(test_session)
    monkeypatch.setenv("ECM_DISABLE_RUN_ON_REFRESH", "1")
    with pytest.raises(HTTPException) as caught:
        await _preview()
    assert caught.value.detail["code"] == "refresh_suppressed"
    assert "ECM_DISABLE_RUN_ON_REFRESH" in caught.value.detail["message"]


@pytest.mark.asyncio
async def test_account_scoped_task_scopes_the_preview(captured, refresh_task, test_session):
    _seed(test_session)
    refresh_task.m3u_account_ids = [3, 4]
    await _preview()
    assert captured["run_pipeline"]["m3u_account_ids"] == [3, 4]


@pytest.mark.asyncio
async def test_unscoped_task_leaves_accounts_unrestricted(captured, test_session):
    _seed(test_session)
    await _preview()
    assert captured["run_pipeline"]["m3u_account_ids"] is None
    assert sorted(captured["run_pipeline"]["rule_ids"]) == [1, 5, 6]


@pytest.mark.asyncio
async def test_explicit_rule_ids_skip_the_task_gates(captured, refresh_task, test_session):
    """Explicit ids are the caller's choice; only the implicit scoping is gated."""
    _seed(test_session)
    refresh_task.is_enabled = False
    await _preview(rule_ids=[2])
    assert captured["run_pipeline"]["rule_ids"] == [2]
