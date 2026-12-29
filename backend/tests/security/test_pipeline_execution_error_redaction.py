"""Pipeline execution errors and 500 details never carry raw upstream text
(enhancedchannelmanager-bvv0m).

The executor used to store ``error=str(e)`` for every failed action. For a
create, ``str(e)`` is ``"Channel creation failed: 400 - <raw Dispatcharr
body>"``; for a ``raise_for_status`` call it is httpx text naming the internal
Dispatcharr URL. That text reached ``failed_actions``, the persisted
``execution_log`` and ``error_message``, and every API read of the execution.
Several read-only endpoints also returned ``detail=str(e)`` on a 500.

The exceptions here come from the real ``DispatcharrClient`` over an
``httpx.MockTransport``, so they have exactly the shape production raises.
Synthetic sentinels only; none is registered with the process scrubber, so
every redaction below comes from a structural rule.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine as engine_module
from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_executor import ActionExecutor
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from models import ChannelPipelineExecution, ChannelPipelineRule

XC_USER = "synthetic-xc-user-bvv0m-5d2e"
XC_PASS = "synthetic-xc-pass-bvv0m-8a71"
PROVIDER_HOST = "synthetic-provider-bvv0m.invalid"
XC_STREAM_URL = f"http://{PROVIDER_HOST}:8080/live/{XC_USER}/{XC_PASS}/123.ts"
XC_PLAYLIST_URL = (
    f"http://{PROVIDER_HOST}:8080/get.php?username={XC_USER}&password={XC_PASS}&type=m3u_plus"
)
INTERNAL_HOST = "dispatcharr-bvv0m.internal"
INTERNAL_URL = f"http://{INTERNAL_HOST}:9191"
# Long and unique: the client registers it with the process-global redactor.
API_KEY = "test-only-bvv0m-api-key-3e9c71d04b"

# What Dispatcharr's DRF validation can echo back: a field error worth keeping,
# and messages quoting the provider URLs it was given.
REJECTION_BODY = {
    "name": ["This field is required."],
    "streams": [f"Invalid stream {XC_STREAM_URL}"],
    "non_field_errors": [f"Provider rejected {XC_PLAYLIST_URL}"],
}
SECRETS = (XC_USER, XC_PASS, XC_STREAM_URL, XC_PLAYLIST_URL, INTERNAL_HOST)

GROUP_ID = 1700


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into: {text[:400]!r}"


def _real_client(status: int, body) -> DispatcharrClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    client = DispatcharrClient(
        DispatcharrSettings(url=INTERNAL_URL, auth_method="api_key", api_key=API_KEY)
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


async def _real_error(method: str, *args, status: int = 400, body=REJECTION_BODY) -> Exception:
    """The exception the real client raises for ``method`` on this response."""
    client = _real_client(status, body)
    try:
        await getattr(client, method)(*args)
    except Exception as exc:  # noqa: BLE001 - the exception is the fixture
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError(f"{method} did not raise")


@pytest.mark.asyncio
async def test_fixture_exceptions_carry_the_raw_text():
    """The instrument: without the fix this raw text is what would be stored."""
    create = await _real_error("create_channel", {"name": "x"})
    assert XC_PASS in str(create) and str(create).startswith("Channel creation failed: 400 - ")
    group = await _real_error("create_channel_group", "x")
    assert XC_PASS in str(group)
    status = await _real_error("delete_channel", 5, status=500, body="<html>boom</html>")
    assert isinstance(status, httpx.HTTPStatusError)
    assert INTERNAL_HOST in str(status)


# ---------------------------------------------------------------------------
# Engine run -> failed_actions, persisted log, error_message, executions API
# ---------------------------------------------------------------------------


def _engine_client(*, create_channel_error=None, create_group_error=None) -> MagicMock:
    channels: dict[int, dict] = {}
    streams = [{"id": 301, "name": "Snooker bvv0m", "m3u_account": 1, "channel_group": GROUP_ID}]
    client = MagicMock()

    async def get_channels(page=1, page_size=100, **_):
        rows = [copy.deepcopy(c) for c in channels.values()]
        return {"count": len(rows), "next": None, "results": rows}

    async def get_streams(page=1, page_size=1000, m3u_account=None, **_):
        rows = [copy.deepcopy(s) for s in streams if s["m3u_account"] == m3u_account]
        return {"count": len(rows), "next": None, "results": rows}

    client.get_channels = AsyncMock(side_effect=get_channels)
    client.get_channel = AsyncMock(side_effect=lambda cid: copy.deepcopy(channels[cid]))
    client.get_channel_groups = AsyncMock(return_value=[{"id": GROUP_ID, "name": "Snooker"}])
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": 1, "name": "Provider A"}])
    client.get_streams = AsyncMock(side_effect=get_streams)
    client.create_channel = AsyncMock(side_effect=create_channel_error)
    client.create_channel_group = AsyncMock(side_effect=create_group_error)
    client.update_channel = AsyncMock()
    client.delete_channel = AsyncMock()
    client.get_channel_profiles = AsyncMock(return_value=[])
    client.get_epg_data = AsyncMock(return_value=[])
    client.get_epg_sources = AsyncMock(return_value=[])
    return client


@pytest.fixture
def SessionLocal(test_engine):
    factory = sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)
    session = factory()
    try:
        session.query(ChannelPipelineRule).delete()
        session.query(ChannelPipelineExecution).delete()
        session.commit()
    finally:
        session.close()
    return factory


def _add_rule(SessionLocal, actions: list[dict]) -> int:
    session = SessionLocal()
    try:
        rule = ChannelPipelineRule(
            name="bvv0m rule", enabled=True, priority=0, m3u_account_id=None,
            target_group_id=GROUP_ID, run_on_refresh=False, orphan_action="none",
            conditions=json.dumps([{"type": "always"}]), actions=json.dumps(actions),
        )
        session.add(rule)
        session.commit()
        return rule.id
    finally:
        session.close()


async def _run(client, SessionLocal, monkeypatch) -> dict:
    # Every target module is imported here, before ``database.get_session`` is
    # replaced. A module first imported while it is replaced (for example by
    # ``patch("selected_pipeline_rules.get_session")``, which imports its
    # target) binds the replacement with ``from database import get_session``,
    # and restoring the patch then puts that replacement back: later test
    # files would query this test's disposed in-memory engine.
    import database
    import journal
    import selected_pipeline_rules

    # Scoped to the run itself, so nothing imported later in the test sees it.
    with monkeypatch.context() as mp:
        mp.setattr(engine_module, "get_session", SessionLocal)
        mp.setattr(selected_pipeline_rules, "get_session", SessionLocal)
        mp.setattr(database, "get_session", SessionLocal)
        mp.setattr(journal, "log_entries", MagicMock())
        mp.setattr(journal, "log_entry", MagicMock())
        return await ChannelPipelineEngine(client).run_pipeline(dry_run=False, triggered_by="manual")


def _latest(SessionLocal) -> ChannelPipelineExecution:
    session = SessionLocal()
    try:
        return session.query(ChannelPipelineExecution).order_by(ChannelPipelineExecution.id.desc()).first()
    finally:
        session.close()


def _failed_log_actions(log: list) -> list[dict]:
    return [
        action for entry in log if isinstance(entry, dict)
        for action in entry.get("actions_executed", []) if not action.get("success")
    ]


async def _api_views(async_client, SessionLocal, execution_id: int) -> str:
    with patch("routers.channel_pipeline.get_session", SessionLocal):
        detail = await async_client.get(
            f"/api/auto-creation/executions/{execution_id}", params={"include_log": "true"},
        )
        listing = await async_client.get("/api/auto-creation/executions")
    assert detail.status_code == 200, detail.text
    assert listing.status_code == 200, listing.text
    return detail.text + listing.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "method", "args", "prefix", "client_kwarg"),
    [
        (
            {"type": "create_channel", "name_template": "{stream_name}", "group_id": GROUP_ID},
            "create_channel", ({"name": "x"},),
            "Failed to create channel 'Snooker bvv0m': Dispatcharr rejected the request (HTTP 400): ",
            "create_channel_error",
        ),
        (
            {"type": "create_group", "name_template": "New Group bvv0m"},
            "create_channel_group", ("x",),
            "Failed to create group 'New Group bvv0m': Dispatcharr rejected the request (HTTP 400): ",
            "create_group_error",
        ),
    ],
    ids=["create_channel", "create_group"],
)
async def test_create_rejection_is_scrubbed_everywhere_it_is_kept(
    async_client, SessionLocal, monkeypatch, action, method, args, prefix, client_kwarg,
):
    error = await _real_error(method, *args)
    client = _engine_client(**{client_kwarg: error})
    _add_rule(SessionLocal, [action])

    result = await _run(client, SessionLocal, monkeypatch)

    # Isolation: the run's session replacement did not outlive it.
    import database
    import selected_pipeline_rules
    assert database.get_session is not SessionLocal
    assert selected_pipeline_rules.get_session is database.get_session

    # Run-level aggregation the router and the notifier read.
    failed = result["failed_actions"]
    assert len(failed) == 1, failed
    _assert_clean(json.dumps(failed))
    # The field error stays useful.
    assert failed[0]["error"].startswith(prefix), failed[0]["error"]
    assert "name: This field is required." in failed[0]["error"]

    # Persisted row: raw JSON log and the summary.
    execution = _latest(SessionLocal)
    assert execution.status == "completed_with_errors"
    _assert_clean(execution.execution_log or "")
    _assert_clean(execution.error_message or "")
    assert "name: This field is required." in execution.error_message
    logged = _failed_log_actions(execution.get_execution_log())
    assert [a["error"] for a in logged] == [failed[0]["error"]]

    # Executions API (detail with log, and the list).
    _assert_clean(await _api_views(async_client, SessionLocal, execution.id))


# ---------------------------------------------------------------------------
# Other executor sites: httpx raise_for_status text and non-upstream errors
# ---------------------------------------------------------------------------


def _executor(client) -> ActionExecutor:
    return ActionExecutor(
        client,
        existing_channels=[{"id": 5, "name": "Doomed", "streams": [], "channel_group_id": GROUP_ID}],
        existing_groups=[{"id": GROUP_ID, "name": "Snooker"}],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "client_method", "upstream_method", "upstream_args"),
    [
        (lambda ex: ex.remove_channel(5), "delete_channel", "delete_channel", (5,)),
        (lambda ex: ex.move_channel_to_uncategorized(5), "update_channel", "update_channel", (5, {})),
        (lambda ex: ex.delete_group_if_empty(GROUP_ID), "delete_channel_group", "delete_channel_group", (GROUP_ID,)),
    ],
    ids=["remove_channel", "move_channel", "delete_group"],
)
@pytest.mark.parametrize("status", [400, 500])
async def test_reconcile_failures_keep_internal_url_out(call, client_method, upstream_method, upstream_args, status):
    error = await _real_error(upstream_method, *upstream_args, status=status, body=REJECTION_BODY)
    assert isinstance(error, httpx.HTTPStatusError) and INTERNAL_HOST in str(error)
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={"count": 0, "results": []})
    setattr(client, client_method, AsyncMock(side_effect=error))

    result = await call(_executor(client))

    assert result.success is False
    _assert_clean(result.error)
    _assert_clean(result.description)
    assert "Dispatcharr" in result.error
    if status == 400:
        assert "name: This field is required." in result.error


@pytest.mark.asyncio
async def test_non_upstream_failure_gets_a_fixed_message_and_a_redacted_log(caplog):
    client = MagicMock()
    client.delete_channel = AsyncMock(side_effect=RuntimeError(f"transport to {XC_PLAYLIST_URL} broke"))

    with caplog.at_level("WARNING", logger="channel_pipeline_executor"):
        result = await _executor(client).remove_channel(5)

    assert result.success is False
    _assert_clean(result.error)
    # Names the channel, not its ID number (ly1ns).
    assert result.error == "Failed to delete channel 'Doomed'; see the server log for details."
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "transport to" in logged  # the operator still gets the diagnostic
    assert XC_PASS not in logged


def test_no_executor_site_stores_raw_exception_text():
    """Source guard: every failure path goes through the safe mapping.

    Two local failures are exempt and bound under their own names so this
    guard can tell them apart: ``set_variable``'s ``re.error`` (the operator's
    own pattern failing to compile, ``regex_error``) and ECM's normalization
    engine failing (``normalize_error``). Neither carries upstream text.
    """
    source = (Path(__file__).resolve().parents[2] / "channel_pipeline_executor.py").read_text()
    offenders = re.findall(
        r"error\s*=\s*(?:str\((?:e|exc|error)\)|error_str)"
        r"|\"error\"\s*:\s*str\("
        r"|\[\"error\"\]\s*=\s*str\("
        r"|: \{(?:e|exc|error)\}\"",
        source,
    )
    assert offenders == []


# ---------------------------------------------------------------------------
# Router 500 details
#
# The app-level ``sanitized_http_exception_handler`` already turns every 500
# into "Internal server error" for HTTP clients, so these tests read the
# routers' own ``HTTPException`` detail from an app without that handler. The
# detail is still consumed in process: the debug bundle stores
# ``f"{type(e).__name__}: {e}"`` for a failed Event Sync fetch.
# ---------------------------------------------------------------------------


@pytest.fixture
async def bare_client(async_client):
    """The two routers on an app without the 500-masking handler. Depends on
    ``async_client`` for its session and dependency overrides."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from main import app as main_app
    from routers.channel_merges import router as merges_router
    from routers.channel_pipeline import router as pipeline_router

    bare = FastAPI()
    bare.include_router(merges_router)
    bare.include_router(pipeline_router, prefix="/api/auto-creation")
    bare.include_router(pipeline_router, prefix="/api/channel-pipeline")
    bare.dependency_overrides = dict(main_app.dependency_overrides)
    async with AsyncClient(transport=ASGITransport(app=bare), base_url="http://test") as client:
        yield client


async def _get_channels_error() -> Exception:
    return await _real_error("get_channels", status=500, body="<html>boom</html>")


@pytest.mark.asyncio
async def test_merge_candidates_500_has_fixed_detail(bare_client, async_client):
    client = AsyncMock()
    client.get_channels.side_effect = await _get_channels_error()
    with patch("routers.channel_merges.get_client", return_value=client):
        response = await bare_client.get("/api/channel-merges/candidates", params={"stream_name": "ESPN"})
        through_app = await async_client.get("/api/channel-merges/candidates", params={"stream_name": "ESPN"})
    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to fetch channels from Dispatcharr."
    _assert_clean(response.text)
    # The full app still answers with its own generic 500.
    assert through_app.status_code == 500
    assert through_app.json()["detail"] == "Internal server error"


@pytest.mark.asyncio
async def test_merge_enqueue_500_has_fixed_detail(bare_client):
    client = AsyncMock()
    client.get_channels.side_effect = await _get_channels_error()
    with patch("routers.channel_merges.get_client", return_value=client):
        response = await bare_client.post("/api/channel-merges", json={"stream_name": "ESPN"})
    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to fetch channels from Dispatcharr."
    _assert_clean(response.text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "kwargs"),
    [
        ("get", "/api/channel-merges/candidates", {"params": {"stream_name": "ESPN"}}),
        ("post", "/api/channel-merges", {"json": {"stream_name": "ESPN"}}),
    ],
    ids=["candidates", "enqueue"],
)
async def test_merge_matcher_500_has_fixed_detail(bare_client, method, url, kwargs):
    client = AsyncMock()
    client.get_channels.return_value = {"results": [{"id": "1", "name": "ESPN HD"}]}
    with patch("routers.channel_merges.get_client", return_value=client), \
         patch("routers.channel_merges.find_candidate", side_effect=RuntimeError(f"matcher {INTERNAL_URL}")):
        response = await getattr(bare_client, method)(url, **kwargs)
    assert response.status_code == 500
    assert response.json()["detail"] == "Duplicate matching failed."
    _assert_clean(response.text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        ("get_channels", "Failed to fetch channels from Dispatcharr."),
        ("get_streams", "Failed to fetch streams from Dispatcharr."),
    ],
)
async def test_fuzzy_preview_500_has_fixed_detail(bare_client, failing, expected):
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={"results": [], "next": None})
    client.get_streams = AsyncMock(return_value={"results": [], "next": None})
    client._channel_group_name_for_id = AsyncMock(return_value="Locals")
    error = await _real_error(failing, status=500, body="<html>boom</html>")
    setattr(client, failing, AsyncMock(side_effect=error))
    with patch("routers.channel_pipeline.get_client", return_value=client):
        response = await bare_client.get(
            "/api/auto-creation/fuzzy-preview", params={"group_ids": [42], "min_score": 0.6},
        )
    assert response.status_code == 500
    assert response.json()["detail"] == expected
    _assert_clean(response.text)


def _event_sync_client():
    from tests.event_sync_fixtures import (
        GROUP_NAMES, GROUP_SETTINGS_OK, M3U_ACCOUNTS, MASTER_CHANNELS, SECONDARY_STREAMS,
    )

    client = MagicMock()
    client.get_all_m3u_group_settings = AsyncMock(return_value=GROUP_SETTINGS_OK)
    client.get_m3u_accounts = AsyncMock(return_value=M3U_ACCOUNTS)
    client._channel_group_name_for_id = AsyncMock(side_effect=lambda gid: GROUP_NAMES.get(gid))

    async def _get_channels(page=1, page_size=100, search=None, channel_group=None):
        rows = [c for c in MASTER_CHANNELS if channel_group is None or c["channel_group_id"] == channel_group]
        return {"count": len(rows), "next": None, "results": rows}

    async def _get_streams(page=1, page_size=100, search=None, channel_group_name=None, m3u_account=None):
        rows = list(SECONDARY_STREAMS.get(channel_group_name, []))
        return {"count": len(rows), "next": None, "results": rows}

    client.get_channels = AsyncMock(side_effect=_get_channels)
    client.get_streams = AsyncMock(side_effect=_get_streams)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        ("get_all_m3u_group_settings", "Event Sync pre-flight failed."),
        ("get_channels", "Failed to fetch master channels from Dispatcharr."),
        ("build_master_name_to_id", "Failed to resolve master channel identities."),
        ("get_streams", "Failed to fetch streams from Dispatcharr."),
    ],
)
async def test_event_sync_preview_500_has_fixed_detail(bare_client, failing, expected):
    from tests.event_sync_fixtures import MASTER_GROUP_ID, SECONDARY_A, SECONDARY_B

    client = _event_sync_client()
    patches = [patch("routers.channel_pipeline.get_client", return_value=client)]
    if failing == "build_master_name_to_id":
        patches.append(patch(
            "services.event_sync_resolver.build_master_name_to_id",
            AsyncMock(side_effect=RuntimeError(f"identity via {INTERNAL_URL}")),
        ))
    else:
        error = await _real_error("get_channels", status=500, body="<html>boom</html>")
        setattr(client, failing, AsyncMock(side_effect=error))
    for p in patches:
        p.start()
    try:
        response = await bare_client.post(
            "/api/channel-pipeline/event-sync-preview",
            json={"event_sync_config": {
                "master_group_id": MASTER_GROUP_ID, "secondary_group_ids": [SECONDARY_A, SECONDARY_B],
            }},
        )
    finally:
        for p in reversed(patches):
            p.stop()
    assert response.status_code == 500, response.text
    assert response.json()["detail"] == expected
    _assert_clean(response.text)


# ---------------------------------------------------------------------------
# Rows written before the fix are scrubbed when the API returns them
# ---------------------------------------------------------------------------


RAW_CREATE = f"Channel creation failed: 400 - {json.dumps(REJECTION_BODY)}"
RAW_HTTPX = (
    f"Server error '500 Internal Server Error' for url '{INTERNAL_URL}/api/channels/channels/5/'\n"
    "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/500"
)


def _legacy_row(test_session) -> ChannelPipelineExecution:
    execution = ChannelPipelineExecution(
        rule_name="Legacy", mode="execute", triggered_by="api", started_at=datetime.utcnow(),
        status="completed_with_errors",
        error_message=f"2 action(s) failed during this run ('Legacy' create_channel: {RAW_CREATE}; {RAW_HTTPX})",
    )
    execution.set_execution_log([
        {"stream_id": 1, "stream_name": "One", "actions_executed": [
            {"type": "create_channel", "description": "Failed to create channel 'One'",
             "success": False, "entity_id": None, "error": RAW_CREATE},
        ]},
        {"stream_id": None, "stream_name": "[AUTO-CREATE-EXEC] Two", "actions_executed": [
            {"type": "merge_streams_prune", "success": False, "entity_id": 5,
             "description": f"Failed to remove non-matching streams from 'Two': {RAW_HTTPX}",
             "error": RAW_HTTPX},
        ]},
        {"stream_id": 3, "stream_name": "Three", "actions_executed": [
            {"type": "create_channel", "description": "Created channel 'Three'", "success": True,
             "entity_id": 9, "error": None},
        ]},
    ])
    test_session.add(execution)
    test_session.commit()
    test_session.refresh(execution)
    return execution


@pytest.mark.asyncio
async def test_pre_existing_raw_row_is_scrubbed_in_api_responses(async_client, test_session):
    execution = _legacy_row(test_session)
    stored_log, stored_message = execution.execution_log, execution.error_message

    detail = await async_client.get(
        f"/api/auto-creation/executions/{execution.id}", params={"include_log": "true"},
    )
    listing = await async_client.get("/api/auto-creation/executions")

    assert detail.status_code == 200 and listing.status_code == 200
    _assert_clean(detail.text)
    _assert_clean(listing.text)
    body = detail.json()
    errors = [a["error"] for e in body["execution_log"] for a in e["actions_executed"]]
    # The status is kept and the upstream named from ECM's own prefix; httpx
    # text names no upstream ECM can trust (bead 6qem7).
    assert errors[0] == (
        "Channel creation failed: Dispatcharr rejected the request (HTTP 400): "
        "name: This field is required. streams: Invalid stream [URL omitted] "
        "non_field_errors: Provider rejected [URL omitted]"
    )
    assert errors[1] == "The remote server returned an error (HTTP 500)."
    assert errors[2] is None
    assert body["execution_log"][2]["actions_executed"][0]["description"] == "Created channel 'Three'"
    assert "name: This field is required." in body["error_message"]

    # Scrub on read only: the stored row is not rewritten.
    test_session.expire_all()
    reread = test_session.get(ChannelPipelineExecution, execution.id)
    assert reread.execution_log == stored_log
    assert reread.error_message == stored_message


@pytest.mark.parametrize(
    "text",
    [
        "Dispatcharr rejected the channel: name: This field is required.",
        "Failed to delete channel 5: Dispatcharr returned an error (HTTP 500).",
        "Failed to assign logo; see the server log for details.",
        "No EPG data match found",
        "2 action(s) failed during this run ('R' create_channel: x).\n\nRerun is safe.",
    ],
)
def test_read_scrub_leaves_safe_text_unchanged(text):
    from models import scrub_execution_error_text

    assert scrub_execution_error_text(text) == text


@pytest.mark.asyncio
async def test_create_with_a_5xx_html_body_reads_as_a_fixed_status_message():
    error = await _real_error("create_channel", {"name": "x"}, status=502, body=f"<html>{XC_PLAYLIST_URL}</html>")
    client = MagicMock()
    client.create_channel = AsyncMock(side_effect=error)
    executor = ActionExecutor(client, existing_channels=[], existing_groups=[{"id": GROUP_ID, "name": "Snooker"}])
    from channel_pipeline_evaluator import StreamContext
    from channel_pipeline_executor import ExecutionContext

    result = await executor.execute(
        {"type": "create_channel", "name_template": "{stream_name}", "group_id": GROUP_ID},
        StreamContext(stream_id=1, stream_name="Snooker", m3u_account_id=1, m3u_account_name="A",
                      group_name="Snooker"),
        ExecutionContext(dry_run=False),
    )

    assert result.success is False
    assert result.error == "Failed to create channel 'Snooker': Dispatcharr returned an error (HTTP 502)."


def test_to_dict_scrubs_log_and_message(test_session):
    payload = _legacy_row(test_session).to_dict(include_log=True)
    _assert_clean(json.dumps(payload))
    assert "name: This field is required." in payload["execution_log"][0]["actions_executed"][0]["error"]


# ---------------------------------------------------------------------------
# Security review follow-ups (B1, S1, S3, N1, N5, N6)
# ---------------------------------------------------------------------------

# Registered with the process-lifetime scrubber by the tests that use them;
# unique, so registering cannot change another test's result.
STRADDLE_SECRET = "Zq9SecretPassphraseValue77-bvv0m"
PLAIN_SECRET = "Plainsecretword-bvv0m-41c7"
PRE_CUT = 16_000


def _straddling(prefix: str, token: str, cut_inside: int = 9) -> str:
    """``prefix`` padded with words so ``token`` starts ``cut_inside``
    characters before the stored-error pre-cut."""
    gap = PRE_CUT - cut_inside - len(prefix)
    assert gap > 2
    filler = "w " * (gap // 2) + (" " if gap % 2 else "")
    text = prefix + filler + token + " trailing words"
    assert text.index(token) == PRE_CUT - cut_inside
    return text


def _json_head() -> str:
    body = json.dumps({"name": ["y" * 14_870]})
    return f"Channel creation failed: 400 - {body} note "


def _httpx_head() -> str:
    return (
        f"Server error '500 Internal Server Error' for url '{INTERNAL_URL}/api/{'a' * 14_800}'"
        " then "
    )


@pytest.mark.parametrize("head", [_json_head, _httpx_head], ids=["json", "httpx"])
def test_registered_secret_straddling_the_pre_cut_never_survives(head):
    from dispatcharr_client import scrub_upstream_error_text
    from log_utils import register_sensitive_values

    register_sensitive_values(STRADDLE_SECRET)
    out = scrub_upstream_error_text(_straddling(head(), STRADDLE_SECRET))

    assert STRADDLE_SECRET[:6] not in out, out[-120:]
    _assert_clean(out)


@pytest.mark.parametrize("head", [_json_head, _httpx_head], ids=["json", "httpx"])
def test_unregistered_token_straddling_the_pre_cut_leaves_no_prefix(head):
    from dispatcharr_client import scrub_upstream_error_text

    token = "UnregisteredTokenValue-bvv0m-93ab"
    out = scrub_upstream_error_text(_straddling(head(), token))

    assert token[:6] not in out, out[-120:]


CONNECT_FAILURE = "[Errno 111] Connect call failed ('10.0.0.5', 9191)"
AKIA_KEY = "AKIAIOSFODNN7BVV0MXQ"


def test_every_string_goes_through_the_full_scrub():
    """No pre-filter: even text with nothing to mask runs the full scrub, so a
    second, drifting copy of the mask rules cannot decide to skip it."""
    import dispatcharr_client

    safe = "Failed to assign logo; see the server log for details."
    real = dispatcharr_client._scrub_upstream_text
    with patch.object(dispatcharr_client, "_scrub_upstream_text", side_effect=real) as full:
        assert dispatcharr_client.scrub_upstream_error_text(safe) == safe
    full.assert_called_once()


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("url", f"fetch {XC_PLAYLIST_URL} broke"),
        ("userinfo", "proxy someuser:somepass-bvv0m@proxy.invalid refused"),
        ("ipv4", CONNECT_FAILURE),
        ("akia", f"upload denied for {AKIA_KEY}"),
        ("bearer", "Authorization: Bearer abcdefghijklmnop-bvv0m-token"),
        ("key_value", "request had password=hunter2-bvv0m set"),
        ("registered", f"boom {STRADDLE_SECRET} happened"),
    ],
)
def test_each_mask_rule_changes_its_sample(label, text):
    """Differential guard: every mask rule reaches stored error text."""
    from log_utils import register_sensitive_values
    from models import scrub_execution_error_text

    register_sensitive_values(STRADDLE_SECRET)
    assert scrub_execution_error_text(text) != text, label


@pytest.mark.asyncio
async def test_legacy_connect_failure_ip_and_akia_details_are_scrubbed(async_client, test_session):
    execution = ChannelPipelineExecution(
        rule_name="Legacy IP", mode="execute", triggered_by="api",
        started_at=datetime.utcnow(), status="completed_with_errors",
    )
    execution.set_execution_log([
        {"stream_id": 1, "stream_name": "One", "actions_executed": [
            {"type": "update_channel", "description": "Failed to update channel", "success": False,
             "entity_id": 9, "error": CONNECT_FAILURE},
            {"type": "create_channel", "description": "Created channel 'One'", "success": True,
             "entity_id": 9, "error": None, "details": [f"logo upload used {AKIA_KEY}"]},
        ]},
    ])
    test_session.add(execution)
    test_session.commit()

    response = await async_client.get(
        f"/api/auto-creation/executions/{execution.id}", params={"include_log": "true"},
    )

    assert response.status_code == 200, response.text
    actions = response.json()["execution_log"][0]["actions_executed"]
    assert "10.0.0.5" not in response.text
    assert "[REDACTED_IP]" in actions[0]["error"]
    assert AKIA_KEY not in response.text


def test_safe_failure_message_drops_the_ip_of_a_connect_error():
    import routers.channel_pipeline as router

    error = httpx.ConnectError(CONNECT_FAILURE)
    message = router._safe_failure_message(error)

    assert message.startswith("ConnectError: ")
    assert "10.0.0.5" not in message


def test_registered_literal_without_trigger_characters_is_scrubbed():
    from dispatcharr_client import scrub_upstream_error_text
    from log_utils import register_sensitive_values

    register_sensitive_values(PLAIN_SECRET)
    assert PLAIN_SECRET not in scrub_upstream_error_text(f"boom {PLAIN_SECRET} happened")


def _legacy_detail_rows(test_session) -> tuple[ChannelPipelineExecution, ChannelPipelineExecution]:
    live = ChannelPipelineExecution(
        rule_name="Legacy details", mode="execute", triggered_by="api",
        started_at=datetime.utcnow(), status="completed",
    )
    live.set_execution_log([
        {"stream_id": 1, "stream_name": "One", "actions_executed": [
            {"type": "create_channel", "description": "Created channel 'One'", "success": True,
             "entity_id": 9, "error": None,
             "details": [f"Failed to rename channel: {RAW_HTTPX}", "tvg_id left empty (tvg_id_mode=none)"]},
            {"type": "update_channel", "description": "Failed to update channel", "success": False,
             "entity_id": 9, "error": {"message": RAW_HTTPX, "items": [RAW_CREATE, 3]}},
        ]},
    ])
    live.set_event_sync_summary([
        {"rule_id": 1, "rule_name": "ES", "attach_errors": 1,
         "cleanup": {"error": RAW_CREATE, "decisions": []}},
    ])
    dry = ChannelPipelineExecution(
        rule_name="Legacy dry run", mode="dry_run", triggered_by="api",
        started_at=datetime.utcnow(), status="completed",
    )
    dry.set_dry_run_results([
        {"stream_id": 2, "stream_name": "Two", "actions_executed": [
            {"type": "create_channel", "description": f"Would fail: {RAW_HTTPX}", "success": False,
             "error": RAW_CREATE, "details": [f"lookup said {XC_PLAYLIST_URL}"]},
        ]},
    ])
    test_session.add_all([live, dry])
    test_session.commit()
    return live, dry


@pytest.mark.asyncio
async def test_legacy_details_summary_and_dry_run_results_are_scrubbed(async_client, test_session):
    live, dry = _legacy_detail_rows(test_session)

    live_detail = await async_client.get(
        f"/api/auto-creation/executions/{live.id}", params={"include_log": "true"},
    )
    dry_detail = await async_client.get(f"/api/auto-creation/executions/{dry.id}")
    listing = await async_client.get("/api/auto-creation/executions")

    for response in (live_detail, dry_detail, listing):
        assert response.status_code == 200, response.text
        _assert_clean(response.text)
    actions = live_detail.json()["execution_log"][0]["actions_executed"]
    # Safe detail text is unchanged; the non-string error keeps its shape.
    assert actions[0]["details"][1] == "tvg_id left empty (tvg_id_mode=none)"
    assert actions[1]["error"]["message"] == "The remote server returned an error (HTTP 500)."
    assert actions[1]["error"]["items"][1] == 3
    assert "name: This field is required." in actions[1]["error"]["items"][0]
    summary = live_detail.json()["event_sync_summary"][0]
    assert "name: This field is required." in summary["cleanup"]["error"]


@pytest.mark.asyncio
def _recording_run_cpu_bound(router, calls):
    real = router.run_cpu_bound

    async def recording(func, *args, **kwargs):
        calls.append(getattr(func, "__name__", repr(func)))
        return await real(func, *args, **kwargs)

    return recording


@pytest.mark.asyncio
async def test_small_execution_payloads_are_scrubbed_inline(async_client, test_session):
    """A typical poll stays on the loop: a thread hop would let a running
    pipeline evaluation finish before the poll answers (see
    test_pipeline_responsiveness)."""
    import routers.channel_pipeline as router

    live, _ = _legacy_detail_rows(test_session)
    calls = []
    with patch.object(router, "run_cpu_bound", _recording_run_cpu_bound(router, calls)):
        detail = await async_client.get(
            f"/api/auto-creation/executions/{live.id}", params={"include_log": "true"},
        )
        listing = await async_client.get("/api/auto-creation/executions")

    assert detail.status_code == 200 and listing.status_code == 200
    assert "scrub_execution_payloads" not in calls, calls
    _assert_clean(detail.text + listing.text)


LARGE_HTML_ERROR = (
    "Channel creation failed: 500 - <html><body>"
    + f"<p>{XC_PLAYLIST_URL}</p>" * 120
    + "x" * 16_000
)[:16_000]


@pytest.mark.asyncio
async def test_large_execution_payloads_are_scrubbed_off_the_loop(async_client, test_session):
    """The worst case, 500 failed entries of 16,000-character HTML errors,
    still goes through run_cpu_bound, for the detail and the list."""
    import routers.channel_pipeline as router

    execution = ChannelPipelineExecution(
        rule_name="Huge", mode="execute", triggered_by="api", started_at=datetime.utcnow(),
        status="completed_with_errors", error_message=LARGE_HTML_ERROR,
    )
    execution.set_execution_log([
        {"stream_id": i, "stream_name": f"S{i}", "actions_executed": [
            {"type": "create_channel", "description": "Failed to create channel", "success": False,
             "error": LARGE_HTML_ERROR},
        ]}
        for i in range(500)
    ])
    test_session.add(execution)
    for index in range(20):
        test_session.add(ChannelPipelineExecution(
            rule_name=f"Huge {index}", mode="execute", triggered_by="api",
            started_at=datetime.utcnow(), status="failed", error_message=LARGE_HTML_ERROR,
        ))
    test_session.commit()

    detail_calls, list_calls = [], []
    with patch.object(router, "run_cpu_bound", _recording_run_cpu_bound(router, detail_calls)):
        detail = await async_client.get(
            f"/api/auto-creation/executions/{execution.id}", params={"include_log": "true"},
        )
    with patch.object(router, "run_cpu_bound", _recording_run_cpu_bound(router, list_calls)):
        listing = await async_client.get("/api/auto-creation/executions")

    assert detail.status_code == 200 and listing.status_code == 200
    assert detail_calls.count("scrub_execution_payloads") == 1, detail_calls
    assert list_calls.count("scrub_execution_payloads") == 1, list_calls
    _assert_clean(detail.text + listing.text)


def test_scrub_workload_counts_the_strings_the_scrub_visits():
    from models import execution_scrub_workload

    payload = {
        "error_message": "abc",
        "status": "failed",
        "execution_log": [{"actions_executed": [
            {"success": False, "description": "dd", "error": {"m": "eeee", "n": 3}},
            {"success": True, "description": "not visited", "details": ["ff"]},
        ]}],
    }
    # error_message, the failed description, the error leaf and the detail;
    # not the successful entry's description or the status.
    assert execution_scrub_workload([payload]) == (4, len("abc" "dd" "eeee" "ff"))


@pytest.mark.asyncio
async def test_logo_lookup_failure_is_logged_redacted(caplog):
    client = MagicMock()
    client.find_logo_by_url = AsyncMock(side_effect=RuntimeError(f"lookup via {XC_PLAYLIST_URL}"))
    client.create_logo = AsyncMock(return_value={"id": 77})
    executor = ActionExecutor(client, existing_channels=[], existing_groups=[])

    with caplog.at_level("WARNING", logger="channel_pipeline_executor"):
        logo_id = await executor._resolve_logo_id("http://logos.invalid/a.png", "A")

    assert logo_id == 77
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "Logo lookup by URL failed" in logged
    assert XC_PASS not in logged and XC_USER not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["local", "upstream"])
async def test_mark_execution_failed_writes_a_safe_error_message(test_engine, test_session, kind):
    import routers.channel_pipeline as router

    execution = ChannelPipelineExecution(
        rule_name="Doomed", mode="execute", triggered_by="api",
        started_at=datetime.utcnow(), status="running",
    )
    test_session.add(execution)
    test_session.commit()
    if kind == "local":
        error = RuntimeError(f"engine exploded near {XC_PLAYLIST_URL} via {INTERNAL_URL}")
    else:
        error = await _real_error("create_channel", {"name": "x"})

    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    with patch.object(router, "get_session", factory):
        router._mark_execution_failed(execution.id, error)

    test_session.expire_all()
    stored = test_session.get(ChannelPipelineExecution, execution.id).error_message
    _assert_clean(stored)
    if kind == "local":
        assert stored.startswith("RuntimeError: engine exploded near ")
    else:
        assert stored.startswith("Exception: ")
        assert "name: This field is required." in stored
