"""Five more routers log no raw exception text
(enhancedchannelmanager-f88y3.15, slice B1).

SEC-7 ran the widened f88y3.13 log guard over every router and found raw
exception logging in ``epg``, ``tasks``, ``stats``, ``normalization`` and
``channel_groups``: ``logger.exception`` (whose traceback is the original,
unscrubbed one), ``exc_info=True``, and the exception as a bare ``%s``
argument. The static guard now covers those five modules (see
``test_f88y3_13_delegated_log_redaction.GUARDED_MODULES``); the tests below
push a registered secret and a credential URL, in the exception and its
cause, through one real failing route per router and read the captured
records.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tests.security.test_channels_router_log_redaction import (
    SECRETS,
    _error,
    _FailingClient,
)


def _assert_scrubbed(caplog, logger_name: str, fragment: str, *, chain: bool,
                     level: str) -> None:
    records = [r for r in caplog.records if r.name == logger_name]
    matching = [r for r in records if fragment in r.getMessage()]
    assert matching, [r.getMessage()[:160] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        # No raw traceback rides alongside the scrubbed one.
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    record = matching[0]
    message = record.getMessage()
    # The diagnostic survives, scrubbed, at the level it had before.
    assert "outer-marker" in message
    if chain:
        assert "Traceback" in message and "cause-marker" in message
    assert record.levelname == level


def _failing_engine():
    engine = MagicMock()
    engine.get_status.side_effect = _error()
    return engine


# (method, path, body, the patch that makes the route fail, logger, the line
# that must carry the diagnostic, whether it keeps the scrubbed chain).
ROUTE_FAILURES = [
    ("post", "/api/epg/sources", {"name": "Guide"},
     lambda: patch("routers.epg.get_client", return_value=_FailingClient()),
     "routers.epg", "[EPG] Failed to create EPG source", True),
    # Message-only line (no traceback was logged before either).
    ("post", "/api/epg/import", None,
     lambda: patch("routers.epg.get_client", return_value=_FailingClient()),
     "routers.epg", "[EPG] EPG import failed", False),
    ("get", "/api/tasks/engine/status", None,
     lambda: patch("task_engine.get_engine", return_value=_failing_engine()),
     "routers.tasks", "[TASKS] Failed to get engine status", True),
    ("get", "/api/stats/bandwidth", None,
     lambda: patch("routers.stats.BandwidthTracker.get_bandwidth_summary",
                   side_effect=_error()),
     "routers.stats", "[STATS] Failed to get bandwidth stats", True),
    ("get", "/api/normalization/rules", None,
     lambda: patch("routers.normalization.get_session", side_effect=_error()),
     "routers.normalization", "[NORMALIZE] Failed to get normalization rules", True),
    ("get", "/api/channel-groups", None,
     lambda: patch("routers.channel_groups.get_client", return_value=_FailingClient()),
     "routers.channel_groups", "[GROUPS] Failed to fetch channel groups", True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "failure", "logger_name", "fragment", "chain"),
    ROUTE_FAILURES,
    ids=[f"{m} {p}" for m, p, *_ in ROUTE_FAILURES],
)
async def test_router_failure_log_is_scrubbed(
    async_client, caplog, method, path, body, failure, logger_name, fragment, chain
):
    kwargs = {"json": body} if body is not None else {}
    with failure(), caplog.at_level("DEBUG", logger=logger_name):
        response = await async_client.request(method.upper(), path, **kwargs)

    # The response is unchanged: a generic 500 (f88y3.14 owns responses).
    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_scrubbed(caplog, logger_name, fragment, chain=chain, level="ERROR")
