"""Engine-level pipeline log entries, run warnings and rollback/restore
responses never carry raw upstream text (enhancedchannelmanager-xaydx).

bvv0m made the executor's per-action errors safe. The engine writes its own
``execution_log`` entries and ``failed_actions`` outside the executor (group
sort, renumber, XMLTV regeneration, EPG source refresh), Event Sync run
warnings, and the rollback and restore responses, and each of those stored
``str(e)``. For a Dispatcharr call that is httpx text naming the internal
Dispatcharr URL, or ``"... failed: 400 - <raw body>"``. The rollback and
restore errors reach the API as a 400 detail, which the global 500 handler
does not mask, and ``failed_channels[].error`` rides a 200 response.

The exceptions come from the real ``DispatcharrClient`` over an
``httpx.MockTransport``. Synthetic sentinels only; none is registered with the
process scrubber, so every redaction is structural.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from channel_pipeline_engine import ChannelPipelineEngine
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from models import (
    ChannelPipelineExecution,
    ChannelPipelineSnapshot,
    execution_scrub_workload,
    scrub_execution_log_errors,
    scrub_execution_payloads,
)

XC_USER = "synthetic-xc-user-xaydx-41b0"
XC_PASS = "synthetic-xc-pass-xaydx-9c3e"
PROVIDER_HOST = "synthetic-provider-xaydx.invalid"
XC_STREAM_URL = f"http://{PROVIDER_HOST}:8080/live/{XC_USER}/{XC_PASS}/123.ts"
XC_PLAYLIST_URL = (
    f"http://{PROVIDER_HOST}:8080/get.php?username={XC_USER}&password={XC_PASS}&type=m3u_plus"
)
INTERNAL_HOST = "dispatcharr-xaydx.internal"
INTERNAL_URL = f"http://{INTERNAL_HOST}:9191"
API_KEY = "test-only-xaydx-api-key-70d2e94b1c"
REJECTION_BODY = {
    "name": ["This field is required."],
    "streams": [f"Invalid stream {XC_STREAM_URL}"],
    "non_field_errors": [f"Provider rejected {XC_PLAYLIST_URL}"],
}
SECRETS = (XC_USER, XC_PASS, XC_STREAM_URL, XC_PLAYLIST_URL, INTERNAL_HOST)


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into: {text[:400]!r}"


async def _real_error(method: str, *args, status: int = 400, body=REJECTION_BODY) -> Exception:
    """The exception the real client raises for ``method`` on this response."""

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    client = DispatcharrClient(
        DispatcharrSettings(url=INTERNAL_URL, auth_method="api_key", api_key=API_KEY)
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await getattr(client, method)(*args)
    except Exception as exc:  # noqa: BLE001 - the exception is the fixture
        return exc
    finally:
        await client._client.aclose()
    raise AssertionError(f"{method} did not raise")


async def _httpx_500() -> Exception:
    """``raise_for_status`` text: names the internal Dispatcharr URL."""
    error = await _real_error("delete_channel", 5, status=500, body="<html>boom</html>")
    assert isinstance(error, httpx.HTTPStatusError) and INTERNAL_HOST in str(error)
    return error


async def _create_400() -> Exception:
    """``"Channel creation failed: 400 - <raw body>"``: quotes provider URLs."""
    error = await _real_error("create_channel", {"name": "x"})
    assert XC_PASS in str(error)
    return error


def _logged(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


def _empty_results() -> dict:
    return {
        "execution_log": [], "dry_run_results": [], "failed_actions": [],
        "event_sync_warnings": [],
    }


# ---------------------------------------------------------------------------
# Group sort (Pass 3.6)
# ---------------------------------------------------------------------------


def _sort_executor() -> MagicMock:
    executor = MagicMock()
    executor._channel_by_id = {
        1: {"id": 1, "name": "B", "channel_group_id": 9, "channel_number": 1},
        2: {"id": 2, "name": "A", "channel_group_id": 9, "channel_number": 2},
    }
    executor._group_by_id = {9: {"id": 9, "name": "Snooker"}}
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", [_httpx_500, _create_400], ids=["httpx_500", "create_400"])
async def test_group_sort_failure_stores_the_safe_mapping(make_error, caplog):
    error = await make_error()
    client = MagicMock()
    client.assign_channel_numbers = AsyncMock(side_effect=error)
    results = _empty_results()

    with caplog.at_level("WARNING"):
        await ChannelPipelineEngine(client)._sort_channel_groups(
            {9: {"order": "asc"}}, _sort_executor(), results, dry_run=False,
        )

    (entry,) = results["execution_log"]
    (action,) = entry["actions_executed"]
    assert action["success"] is False
    stored = json.dumps(results)
    _assert_clean(stored)
    assert action["error"].startswith("Failed to sort group 'Snooker'")
    assert "Dispatcharr" in action["error"]
    assert action["description"] == action["error"]
    (failed,) = results["failed_actions"]
    assert failed["error"] == action["error"]
    logged = _logged(caplog)
    assert "Failed to sort group 'Snooker'" in logged
    _assert_clean(logged)


@pytest.mark.asyncio
async def test_group_sort_local_failure_gets_a_fixed_message():
    client = MagicMock()
    client.assign_channel_numbers = AsyncMock(
        side_effect=RuntimeError(f"transport to {XC_PLAYLIST_URL} broke")
    )
    results = _empty_results()

    await ChannelPipelineEngine(client)._sort_channel_groups(
        {9: {"order": "asc"}}, _sort_executor(), results, dry_run=False,
    )

    action = results["execution_log"][0]["actions_executed"][0]
    assert action["error"] == "Failed to sort group 'Snooker'; see the server log for details."


# ---------------------------------------------------------------------------
# Pass 5: XMLTV regeneration
# ---------------------------------------------------------------------------


@pytest.fixture
def SessionLocal(test_engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_xmltv_regeneration_failure_stores_no_raw_text(SessionLocal, caplog):
    error = await _httpx_500()
    executor = MagicMock()
    executor._deferred_epg_assignments = []
    executor._channel_by_id = {}
    executor._group_by_id = {}
    results = _empty_results()
    # Imported before ``database.get_session`` is replaced: a module first
    # imported while it is replaced binds the replacement for good.
    import tasks.dummy_epg_refresh  # noqa: F401

    with patch("database.get_session", SessionLocal), patch(
        "tasks.dummy_epg_refresh.DummyEPGRefreshTask._regenerate_xmltv",
        AsyncMock(side_effect=error),
    ), caplog.at_level("WARNING"):
        await ChannelPipelineEngine(MagicMock())._refresh_dummy_epg_and_retry(
            executor, results, epg_sources=[], dry_run=False,
        )

    import sys
    leaked = [
        name for name, module in list(sys.modules.items())
        if getattr(module, "get_session", None) is SessionLocal
    ]
    assert leaked == []
    (entry,) = [e for e in results["execution_log"] if e["stream_name"] == "[Pass 5] Regenerate XMLTV"]
    (action,) = entry["actions_executed"]
    assert action["success"] is False
    assert action["error"].startswith("Failed to regenerate XMLTV")
    assert "Dispatcharr returned an error (HTTP 500)." in action["error"]
    _assert_clean(json.dumps(results))
    # The traceback is kept for the operator, scrubbed.
    logged = _logged(caplog)
    assert "Traceback" in logged
    _assert_clean(logged)
    assert not any(record.exc_info for record in caplog.records)


# ---------------------------------------------------------------------------
# Event Sync run warnings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_sync_prerefresh_warning_stores_the_safe_mapping(caplog):
    error = await _httpx_500()
    engine = ChannelPipelineEngine(MagicMock())
    engine._resolve_event_sync_refresh_accounts = AsyncMock(return_value={1})
    rule = MagicMock()
    rule.name, rule.id = "ES rule", 4
    results = _empty_results()

    with patch("tasks.m3u_refresh.M3URefreshTask.execute", AsyncMock(side_effect=error)), \
            caplog.at_level("WARNING"):
        await engine._prerefresh_event_sync_providers(rule, {}, results, {})

    (warning,) = results["event_sync_warnings"]
    assert warning["type"] == "event_sync_prerefresh_failed"
    assert warning["message"] == (
        "event_sync rule 'ES rule': pre-run provider refresh failed: Dispatcharr "
        "returned an error (HTTP 500). The run proceeded against current data (best-effort)."
    )
    _assert_clean(json.dumps(results))
    _assert_clean(_logged(caplog))


# ---------------------------------------------------------------------------
# Rollback and restore responses
# ---------------------------------------------------------------------------


def _seed(SessionLocal, *, created=None, channels=None) -> int:
    session = SessionLocal()
    try:
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="manual", started_at=datetime.utcnow(),
            status="completed", rule_name="xaydx rule",
        )
        execution.set_created_entities(created or [])
        session.add(execution)
        session.commit()
        if channels is not None:
            snapshot = ChannelPipelineSnapshot(
                execution_id=execution.id, snapshot_time=datetime.utcnow(),
                channel_count=len(channels),
            )
            snapshot.set_channels_data({"channels": channels})
            session.add(snapshot)
            session.commit()
        return execution.id
    finally:
        session.close()


@pytest.mark.asyncio
# This rollback journals no stream changes (bead hjtln.9 review F2).
@pytest.mark.usefixtures("empty_stream_journal")
@pytest.mark.parametrize("make_error", [_httpx_500, _create_400], ids=["httpx_500", "create_400"])
async def test_rollback_failure_error_is_the_safe_mapping(SessionLocal, make_error, caplog):
    error = await make_error()
    execution_id = _seed(SessionLocal, created=[{"type": "channel", "id": 7, "name": "x"}])
    engine = ChannelPipelineEngine(MagicMock())
    engine._rollback_created_entity = AsyncMock(side_effect=error)

    with patch("channel_pipeline_engine.get_session", side_effect=SessionLocal), \
            caplog.at_level("WARNING"):
        result = await engine.rollback_execution(execution_id)

    assert result["success"] is False
    _assert_clean(result["error"])
    assert result["error"].startswith("Rollback failed")
    assert "Dispatcharr" in result["error"]
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
async def test_restore_failure_error_is_the_safe_mapping(SessionLocal, caplog):
    error = await _httpx_500()
    execution_id = _seed(
        SessionLocal, created=[{"type": "channel", "id": 7, "name": "x"}],
        channels=[{"id": 10, "name": "ESPN", "stream_ids": [1]}],
    )
    engine = ChannelPipelineEngine(MagicMock())
    engine._rollback_created_entity = AsyncMock(side_effect=error)

    with patch("channel_pipeline_engine.get_session", side_effect=SessionLocal), \
            caplog.at_level("WARNING"):
        result = await engine.restore_snapshot(execution_id)

    assert result == {
        "success": False,
        "error": "Restore failed: Dispatcharr returned an error (HTTP 500).",
    }
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "Failed to restore channel 11: Dispatcharr rejected the request (HTTP 400)."),
        (500, "Failed to restore channel 11: Dispatcharr returned an error (HTTP 500)."),
    ],
)
async def test_restore_failed_channel_error_is_the_safe_mapping(SessionLocal, status, expected, caplog):
    error = await _real_error("update_channel", 11, {}, status=status, body="<html>gone</html>")
    assert INTERNAL_HOST in str(error)
    execution_id = _seed(
        SessionLocal,
        channels=[{"id": 10, "name": "ESPN", "stream_ids": [1]}, {"id": 11, "name": "GONE", "stream_ids": [2]}],
    )
    client = MagicMock()

    async def update(channel_id, payload):
        if channel_id == 11:
            raise error
        return {}

    client.update_channel = AsyncMock(side_effect=update)

    with patch("channel_pipeline_engine.get_session", side_effect=SessionLocal), \
            caplog.at_level("WARNING"):
        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

    assert result["restored_channels"] == 1
    assert result["failed_channels"] == [{"id": 11, "name": "GONE", "error": expected}]
    _assert_clean(_logged(caplog))


@pytest.mark.asyncio
async def test_restore_skipped_deleted_channel_carries_no_upstream_text(SessionLocal, caplog):
    # A 404 is a channel deleted since the run (bead hjtln.36): it is skipped
    # with a fixed reason, and neither the result nor the log carries the
    # upstream body or host.
    error = await _real_error("update_channel", 11, {}, status=404, body="<html>gone</html>")
    assert INTERNAL_HOST in str(error)
    execution_id = _seed(
        SessionLocal,
        channels=[{"id": 10, "name": "ESPN", "stream_ids": [1]}, {"id": 11, "name": "GONE", "stream_ids": [2]}],
    )
    client = MagicMock()

    async def update(channel_id, payload):
        if channel_id == 11:
            raise error
        return {}

    client.update_channel = AsyncMock(side_effect=update)
    # The connection check before a channel 404 is trusted (bead hjtln.36).
    client.get_channels = AsyncMock(return_value={"count": 1, "next": None, "results": []})

    with patch("channel_pipeline_engine.get_session", side_effect=SessionLocal), \
            caplog.at_level("INFO"):
        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

    assert result["failed_channels"] == []
    assert result["skipped_channels"] == [
        {"id": 11, "name": "GONE", "reason": "channel_deleted", "statusCode": 404},
    ]
    assert INTERNAL_HOST not in repr(result)
    _assert_clean(_logged(caplog))


# ---------------------------------------------------------------------------
# Source guard: every engine exception reaching stored or returned text goes
# through the safe mapping.
# ---------------------------------------------------------------------------


def test_no_engine_site_stores_raw_exception_text():
    """ECM's own normalization engine failing keeps its text (bvv0m's rule),
    scrubbed on write through ``redact_log_diagnostic`` since
    enhancedchannelmanager-f88y3.2, so no site is exempt."""
    source = (Path(__file__).resolve().parents[2] / "channel_pipeline_engine.py").read_text()
    offenders = [
        line.strip() for line in source.splitlines()
        if re.search(
            r"\"error\"\s*:\s*str\(|_error\s*=\s*str\((?:e|exc|err)\)|\{(?:e|exc|err)\}",
            line,
        )
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# Run warnings scrubbed on read
# ---------------------------------------------------------------------------


RAW_WARNINGS = [
    {
        "type": "event_sync_fetch_failed",
        "rule_id": 4,
        "rule_name": "ES rule",
        "channel_ids": [1, 2],
        "message": f"event_sync rule 'ES rule' skipped: secondary stream fetch failed ({XC_STREAM_URL})",
    },
    {
        "type": "event_sync_preflight_failed",
        "failures": [{"group_id": 3, "message": f"Group fetch failed: {XC_PLAYLIST_URL}"}],
        "message": f"pre-flight failed ({INTERNAL_URL}/api/channels/groups/)",
    },
]


def test_scrub_execution_log_errors_scrubs_warnings():
    scrubbed = scrub_execution_log_errors({"warnings": RAW_WARNINGS})["warnings"]

    _assert_clean(json.dumps(scrubbed))
    assert [w["type"] for w in scrubbed] == ["event_sync_fetch_failed", "event_sync_preflight_failed"]
    assert scrubbed[0]["channel_ids"] == [1, 2]
    assert scrubbed[0]["rule_name"] == "ES rule"
    assert scrubbed[0]["message"].startswith("event_sync rule 'ES rule' skipped: secondary stream fetch failed (")


def test_safe_warning_text_is_unchanged_on_read():
    warning = {
        "type": "non_reversible_profile_changes",
        "count": 2,
        "channel_ids": [5, 6],
        "message": "This run changed channel-profile membership on 2 channel(s).",
    }
    assert scrub_execution_log_errors({"warnings": [warning]}) == {"warnings": [warning]}


def test_to_dict_scrubs_run_warnings(test_session):
    execution = ChannelPipelineExecution(
        mode="execute", triggered_by="manual", started_at=datetime.utcnow(), status="completed",
    )
    execution.set_warnings(RAW_WARNINGS)
    test_session.add(execution)
    test_session.commit()

    data = execution.to_dict()

    _assert_clean(json.dumps(data["warnings"]))
    assert [w["type"] for w in data["warnings"]] == [w["type"] for w in RAW_WARNINGS]
    # The stored row is not rewritten.
    assert XC_PASS in execution.warnings


def test_scrub_workload_counts_warning_strings():
    payload = {"warnings": [{"type": "t", "message": "abc"}]}
    strings, characters = execution_scrub_workload([payload])
    assert (strings, characters) == (1, 3)
    (scrubbed,) = scrub_execution_payloads([{"warnings": RAW_WARNINGS}])
    _assert_clean(json.dumps(scrubbed))


@pytest.mark.asyncio
async def test_executions_api_scrubs_run_warnings(async_client, test_session):
    execution = ChannelPipelineExecution(
        mode="execute", triggered_by="manual", started_at=datetime.utcnow(), status="completed",
    )
    execution.set_warnings(RAW_WARNINGS)
    test_session.add(execution)
    test_session.commit()

    detail = await async_client.get(f"/api/auto-creation/executions/{execution.id}")
    listing = await async_client.get("/api/auto-creation/executions")

    assert detail.status_code == 200, detail.text
    assert listing.status_code == 200, listing.text
    _assert_clean(detail.text + listing.text)
    assert "event_sync_fetch_failed" in detail.text
