"""Channel Pipeline engine logs never carry raw exception text
(enhancedchannelmanager-f88y3.2).

xaydx made the engine's stored and returned errors safe, and hbdsf covers the
persistent file, but the engine's log lines still reached the console and the
ring buffer unscrubbed: two ``logger.exception`` calls with a raw ``e``, the
rollback and restore failures, and about thirty warnings passing a bare
exception. Each now follows the 3hob5 pattern: ``redact_exception(e)`` where a
traceback was kept, ``redact_log_diagnostic(str(e))`` for message text.

The same bead scrubs two operator-facing texts on write: the channel pipeline
YAML import's "Invalid YAML" detail (as dummy EPG did in gkq8x), and the
required-provider ``normalization_error`` (covered in
``tests/unit/test_required_provider_coverage.py``).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from tests.security.test_channels_router_log_redaction import (
    SECRETS,
    _error,
    _raw_exception_log_calls,
)

ENGINE_SOURCE = Path(__file__).resolve().parents[2] / "channel_pipeline_engine.py"


def _engine_records(caplog) -> list:
    return [r for r in caplog.records if r.name == "channel_pipeline_engine"]


def _assert_scrubbed(caplog, prefix: str, *, traceback: bool) -> None:
    records = _engine_records(caplog)
    matching = [r for r in records if r.getMessage().startswith(prefix)]
    assert len(matching) == 1, [r.getMessage()[:120] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    message = matching[0].getMessage()
    assert "outer-marker" in message
    if traceback:
        assert "Traceback" in message and "cause-marker" in message


@pytest.mark.asyncio
async def test_rollback_created_entity_failure_is_scrubbed(caplog):
    client = MagicMock()
    client.delete_channel = AsyncMock(side_effect=_error())
    with caplog.at_level("DEBUG", logger="channel_pipeline_engine"):
        await ChannelPipelineEngine(client)._rollback_created_entity(
            {"type": "channel", "id": 7, "name": "x"}
        )

    _assert_scrubbed(caplog, "[AUTO-CREATE-ENGINE] Failed to rollback channel 7", traceback=False)


@pytest.mark.asyncio
async def test_rollback_modified_entity_failure_is_scrubbed(caplog):
    client = MagicMock()
    client.update_channel = AsyncMock(side_effect=_error())
    with caplog.at_level("DEBUG", logger="channel_pipeline_engine"):
        await ChannelPipelineEngine(client)._rollback_modified_entity(
            {"type": "channel", "id": 7, "previous": {"streams": [1]}}
        )

    _assert_scrubbed(caplog, "[AUTO-CREATE-ENGINE] Failed to restore channel 7", traceback=False)


@pytest.mark.asyncio
async def test_load_existing_data_failure_logs_a_scrubbed_chain(caplog):
    client = MagicMock()
    client.get_channels = AsyncMock(side_effect=_error())
    engine = ChannelPipelineEngine(client)
    with caplog.at_level("DEBUG", logger="channel_pipeline_engine"):
        await engine._load_existing_data()

    assert engine._existing_channels == [] and engine._existing_groups == []
    _assert_scrubbed(caplog, "[AUTO-CREATE-ENGINE] Failed to load existing data", traceback=True)


def test_no_engine_log_passes_a_raw_exception():
    """The 3hob5 AST guard, pointed at the engine. Its own bite test is
    ``test_guard_detects_raw_exception_logging``."""
    assert _raw_exception_log_calls(ENGINE_SOURCE.read_text()) == []


@pytest.mark.asyncio
async def test_invalid_import_yaml_keeps_its_text_scrubbed(async_client):
    # Short enough that the parser's quoted snippet holds the whole line.
    yaml_content = "a: b\n  c: http://f8user:f8pw88y3@h.invalid/get.php?password=f8pw88y3\n"

    response = await async_client.post(
        "/api/auto-creation/import/yaml", json={"yaml_content": yaml_content},
    )

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail.startswith("Invalid YAML: mapping values are not allowed here")
    assert "line 2, column 4" in detail  # the parser's position survives
    assert "f8pw88y3" not in detail
    assert "f8user" not in detail
