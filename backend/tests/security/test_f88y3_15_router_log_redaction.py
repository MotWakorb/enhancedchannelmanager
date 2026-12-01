"""Nineteen more routers log no raw exception text
(enhancedchannelmanager-f88y3.15, slices B1 and B2).

SEC-7 ran the widened f88y3.13 log guard over every router and found raw
exception logging in 19 of them: ``logger.exception`` (whose traceback is the
original, unscrubbed one), ``exc_info=True``, and the exception as a bare
``%s`` argument. Slice B1 fixed ``epg``, ``tasks``, ``stats``,
``normalization`` and ``channel_groups``; slice B2 fixed the other 14. The
static guard now covers all 19 modules (see
``test_f88y3_13_delegated_log_redaction.GUARDED_MODULES``); the tests below
push a registered secret and a credential URL, in the exception and its
cause, through one real failing route per router and read the captured
records.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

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


# -- slice B2 ----------------------------------------------------------------

@contextmanager
def _patches(*patchers):
    with ExitStack() as stack:
        for patcher in patchers:
            stack.enter_context(patcher)
        yield


def _failing_session():
    session = MagicMock()
    session.query.side_effect = _error()
    return session


def _failing_prober():
    prober = MagicMock()
    prober._fetch_all_streams = AsyncMock(side_effect=_error())
    return prober


SMTP_TEST_BODY = {
    "smtp_host": "smtp.example.com", "smtp_port": 587, "smtp_user": "",
    "smtp_password": "", "smtp_from_email": "ecm@example.com",
    "smtp_use_tls": False, "smtp_use_ssl": False, "to_email": "ops@example.com",
}

# (method, path, body, the patch that makes the route fail, logger, the line
# that must carry the diagnostic, whether it keeps the scrubbed chain, its
# level, and the route's unchanged status code).
B2_ROUTE_FAILURES = [
    ("post", "/api/settings/test-smtp", SMTP_TEST_BODY,
     lambda: _patches(
         patch("routers.settings.get_settings",
               return_value=MagicMock(smtp_user="", smtp_password="")),
         patch("smtplib.SMTP", side_effect=_error()),
     ),
     "routers.settings", "[SETTINGS-TEST] SMTP test failed - unexpected error",
     True, "ERROR", 200),
    ("post", "/api/cloud-targets/test",
     {"provider_type": "webdav", "credentials": {"base_url": "https://dav.example.com/x"}},
     lambda: patch("routers.cloud_targets.get_adapter", side_effect=_error()),
     "routers.cloud_targets", "[CLOUD-TARGETS] Inline cloud target test failed",
     True, "ERROR", 200),
    ("get", "/api/alert-methods", None,
     lambda: patch("routers.alert_methods.get_session", return_value=_failing_session()),
     "routers.alert_methods", "[ALERTS] Failed to list alert methods", True, "ERROR", 500),
    # Message-only line (no traceback was logged before either).
    ("get", "/api/sync-targets/source-credential-needs", None,
     lambda: patch("dispatcharr_client.get_client", return_value=_FailingClient()),
     "routers.sync_targets", "[SYNC] Could not read local EPG sources",
     False, "WARNING", 200),
    ("get", "/api/stream-stats", None,
     lambda: patch("routers.stream_stats.StreamProber.get_all_stats", side_effect=_error()),
     "routers.stream_stats", "[STREAM-STATS] Failed to get stream stats", True, "ERROR", 500),
    # The probe's upstream fetch: message-only, as before.
    ("post", "/api/stream-stats/probe/7", None,
     lambda: patch("routers.stream_stats.ensure_prober", return_value=_failing_prober()),
     "routers.stream_stats", "[STREAM-STATS-PROBE] Failed to probe stream 7",
     False, "ERROR", 500),
    ("get", "/api/streams?bypass_cache=true", None,
     lambda: patch("routers.streams.get_client", return_value=_FailingClient()),
     "routers.streams", "[STREAMS] Failed to fetch streams", True, "ERROR", 500),
    ("get", "/api/providers/catchup-status", None,
     lambda: patch("routers.streams.get_client", return_value=_FailingClient()),
     "routers.streams", "[STREAMS] catchup-status: could not list M3U accounts",
     False, "WARNING", 500),
    ("get", "/api/stream-profiles", None,
     lambda: patch("routers.profiles.get_client", return_value=_FailingClient()),
     "routers.profiles", "[PROFILES] Failed to fetch stream profiles", True, "ERROR", 500),
    ("get", "/api/tags/groups", None,
     lambda: patch("routers.tags.get_session", side_effect=_error()),
     "routers.tags", "[TAGS] Failed to list tag groups", True, "ERROR", 500),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "failure", "logger_name", "fragment", "chain", "level",
     "status"),
    B2_ROUTE_FAILURES,
    ids=[f"{m} {p}" for m, p, *_ in B2_ROUTE_FAILURES],
)
async def test_b2_router_failure_log_is_scrubbed(
    async_client, caplog, method, path, body, failure, logger_name, fragment, chain,
    level, status,
):
    kwargs = {"json": body} if body is not None else {}
    with failure(), caplog.at_level("DEBUG", logger=logger_name):
        response = await async_client.request(method.upper(), path, **kwargs)

    # The response is unchanged (f88y3.14 owns responses).
    assert response.status_code == status, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_scrubbed(caplog, logger_name, fragment, chain=chain, level=level)


@pytest.mark.asyncio
async def test_channel_merge_accept_failure_log_is_scrubbed(
    async_client, test_session, caplog
):
    """The accept route's candidate lookup: a Dispatcharr failure there was
    logged with ``logger.exception`` and the exception as a bare argument."""
    from models import PendingMerge

    row = PendingMerge(
        stream_name="ESPN HD", group_id=5, candidate_channel_id="ch-f88y3-15",
        confidence=0.9, status="pending", created_at=1_700_000_000_000,
        trigger_context="m3u_refresh",
    )
    test_session.add(row)
    test_session.commit()
    test_session.refresh(row)

    with patch("routers.channel_merges.get_client", return_value=_FailingClient()), \
            caplog.at_level("DEBUG", logger="routers.channel_merges"):
        response = await async_client.post(f"/api/channel-merges/{row.id}/accept")

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    _assert_scrubbed(caplog, "routers.channel_merges",
                     "[DEDUP] accept failed: candidate lookup raised", chain=True,
                     level="ERROR")


@pytest.mark.asyncio
async def test_health_dispatcharr_ping_failure_log_is_scrubbed(caplog):
    """``/api/health/ready`` is auth-exempt and polled; its Dispatcharr ping
    logged the connection error's traceback raw."""
    from routers import health

    client = MagicMock()
    client.base_url = "http://dispatcharr-f88y3-15.invalid:9191"
    client._client.get = AsyncMock(side_effect=_error())
    with patch("routers.health.get_settings", return_value=MagicMock(url=client.base_url)), \
            patch("routers.health.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.health"):
        result = await health._ping_dispatcharr()

    assert result == {"status": "fail", "detail": "RuntimeError"}
    _assert_scrubbed(caplog, "routers.health", "[HEALTH] Dispatcharr readiness ping failed",
                     chain=True, level="ERROR")
