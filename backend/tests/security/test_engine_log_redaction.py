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

import re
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
@pytest.mark.parametrize(
    ("yaml_content", "expected", "secrets"),
    [
        (
            "a: b\n  c: http://f8user:f8pw88y3@h.invalid/get.php?password=f8pw88y3\n",
            "Invalid YAML: mapping values are not allowed here (line 2, column 4)",
            ("f8pw88y3", "f8user", "h.invalid"),
        ),
        # The reviewer's shapes: PyYAML cuts its snippet with " ... ", which
        # splits the URL so the URL rules no longer see a whole path.
        (
            'rules:\n - name: x\n   : "http://h.invalid/U/PWsecret9/12345.ts',
            "Invalid YAML: expected <block end>, but found ':' (line 3, column 4)",
            # Prefixes: the cut can keep only the start of a credential.
            ("PWs", "/U/", "h.invalid"),
        ),
        (
            'rules:\n - name: x\n   : "http://h.invalid:8080/live/XCuser77/XCpass88/12345.ts',
            None,
            ("XCu", "XCp", "h.invalid"),
        ),
    ],
    ids=["userinfo", "xc-shape", "xc-live"],
)
async def test_invalid_import_yaml_detail_carries_no_snippet(async_client, yaml_content, expected, secrets):
    """The detail is the parser's problem and position only
    (enhancedchannelmanager-f88y3.2 review S1)."""
    response = await async_client.post(
        "/api/auto-creation/import/yaml", json={"yaml_content": yaml_content},
    )

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert re.fullmatch(r"Invalid YAML: [^\n]+ \(line \d+, column \d+\)", detail), detail
    if expected is not None:
        assert detail == expected
    for secret in secrets:
        assert secret not in detail, f"{secret!r} leaked: {detail!r}"


def test_yaml_error_detail_leaks_no_live_path_credential_in_generated_shapes():
    """The reviewer's sweep: a ``/live/`` URL at varying offsets, so PyYAML's
    ``" ... "`` cut lands at different points of the path."""
    import yaml

    from routers.channel_pipeline import _yaml_error_detail

    leaked = []
    for pad in range(60):
        # The host length moves PyYAML's cut through the path. The cut can
        # keep only the start of a credential, so the check is a marker at
        # the start of each one ("Qz", "Wv" occur nowhere else).
        content = (
            "rules:\n - name: x\n   : "
            f'"http://{"h" * (pad % 20 + 1)}.invalid{":8080" if pad >= 20 else ""}'
            f'{"/live" if pad < 40 else ""}/Qzuser{pad}/Wvpass{pad}/12345.ts'
        )
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as error:
            detail = _yaml_error_detail(error)
        else:  # pragma: no cover - every shape is invalid
            raise AssertionError(content)
        if "Qz" in detail or "Wv" in detail:
            leaked.append(detail)
    assert leaked == []
