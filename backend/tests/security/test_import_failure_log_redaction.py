"""A failed tag or normalization import logs a scrubbed chain
(enhancedchannelmanager-f88y3.5, security review F6).

Both import handlers ended in ``logger.exception(...)``, which appends the
original, unscrubbed traceback to the console, ring and persistent logs, and
raised ``HTTPException(500, detail=str(e))``. They now log
``redact_exception(e)`` as a normal argument and answer a fixed detail.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests.security.test_channels_router_log_redaction import (
    SECRETS,
    _error,
    _raw_exception_log_calls,
)

CASES = [
    (
        "/api/tags/import", "routers.tags",
        "tags:\n  groups: []\n", "[TAGS] Failed to import tags",
    ),
    (
        "/api/normalization/import", "routers.normalization",
        "normalization_rules:\n  groups: []\n",
        "[NORMALIZE] Failed to import normalization rules",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "module", "yaml_content", "prefix"), CASES,
                         ids=["tags", "normalization"])
async def test_import_failure_logs_a_scrubbed_chain(
    async_client, caplog, route, module, yaml_content, prefix,
):
    with patch(f"{module}.get_session", side_effect=_error()), \
            caplog.at_level("DEBUG", logger=module):
        response = await async_client.post(route, json={"yaml_content": yaml_content})

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    records = [r for r in caplog.records if r.name == module]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    failure = [r.getMessage() for r in records if r.getMessage().startswith(prefix)]
    assert len(failure) == 1
    assert "Traceback" in failure[0] and "cause-marker" in failure[0]


@pytest.mark.parametrize(
    ("module", "handler"),
    [("tags", "import_tags"), ("normalization", "import_normalization_rules")],
)
def test_import_handler_logs_no_raw_exception(module, handler):
    """The log guard over just the import handler: the rest of each router
    predates this review and is not claimed here."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "routers" / f"{module}.py").read_text()
    function = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == handler
    )
    assert _raw_exception_log_calls(ast.get_source_segment(source, function)) == []
