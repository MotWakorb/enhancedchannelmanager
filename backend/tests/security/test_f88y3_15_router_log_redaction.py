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

import httpx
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
    # Bead qllls: the route reads its one stream through the real prober, and
    # an unexpected failure there is the generic 500.
    from stream_prober import StreamProber
    return StreamProber(_FailingClient())


def _unreadable_stream_prober():
    # An HTTP failure reading the stream is the route's 502; its text can
    # carry the provider URL, as the chained error here does.
    from stream_prober import StreamProber
    client = MagicMock()
    error = _error()
    read_error = httpx.ConnectError(str(error))
    read_error.__cause__ = error
    client.get_stream = AsyncMock(side_effect=read_error)
    return StreamProber(client)


SMTP_TEST_BODY = {
    # A public address literal: the outbound policy (bead nnqqz) passes it with no lookup.
    "smtp_host": "93.184.216.34", "smtp_port": 587, "smtp_user": "",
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
    ("post", "/api/stream-stats/probe/8", None,
     lambda: patch("routers.stream_stats.ensure_prober", return_value=_unreadable_stream_prober()),
     "routers.stream_stats", "[STREAM-STATS-PROBE] Could not read stream 8 from Dispatcharr",
     False, "ERROR", 502),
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
    client.ping = AsyncMock(side_effect=_error())
    with patch("routers.health.get_settings", return_value=MagicMock(url=client.base_url)), \
            patch("routers.health.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.health"):
        result = await health._ping_dispatcharr()

    assert result == {"status": "fail", "detail": "RuntimeError"}
    _assert_scrubbed(caplog, "routers.health", "[HEALTH] Dispatcharr readiness ping failed",
                     chain=True, level="ERROR")


# -- security review S15-1: an unsaved token in the request URL -------------
#
# The settings test endpoints test a Telegram bot token or a Discord webhook
# typed into the Alert Methods dialog BEFORE it is saved, so the token is
# never registered with the literal sweep. aiohttp's error text quotes the
# request URL, and both services keep the token in the path, which the URL
# rules kept whole. The tokens below are never registered.

S15_TG_TOKEN = "7123456789:AAHs15UnsavedSecretZ9x8w7v6u5t4s3r2"
S15_TG_SECRET = S15_TG_TOKEN.split(":", 1)[1]
S15_HOOK_TOKEN = "s15UnsavedWebhookTokenAbc123XyZ456-_qw"
S15_HOOK_URL = f"https://discord.com/api/webhooks/112233445566778899/{S15_HOOK_TOKEN}"


def _s15_content_type_error(url):
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL

    url = URL(url)
    info = aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url)
    return aiohttp.ContentTypeError(info, (), status=502, message="unexpected mimetype: text/html")


class _RaisingSession:
    """``aiohttp.ClientSession`` stand-in whose ``post`` raises ``error``."""

    def __init__(self, error):
        self._error = error

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        raise self._error


S15_SETTINGS_TESTS = [
    ("/api/settings/test-telegram", {"bot_token": S15_TG_TOKEN, "chat_id": "424242"},
     f"https://api.telegram.org/bot{S15_TG_TOKEN}/sendMessage",
     (S15_TG_TOKEN, S15_TG_SECRET), "[SETTINGS-TEST] Telegram test failed"),
    ("/api/settings/test-discord", {"webhook_url": S15_HOOK_URL},
     S15_HOOK_URL, (S15_HOOK_TOKEN,), "[SETTINGS-TEST] Discord test failed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_error",
    [_s15_content_type_error, lambda url: RuntimeError("failed calling %s" % url)],
    ids=["client-error", "unexpected-error"],
)
@pytest.mark.parametrize(
    ("path", "body", "url", "secrets", "fragment"),
    S15_SETTINGS_TESTS,
    ids=["telegram", "discord"],
)
async def test_settings_test_endpoint_never_logs_an_unsaved_token(
    async_client, caplog, monkeypatch, make_error, path, body, url, secrets, fragment
):
    error = make_error(url)
    assert any(secret in str(error) for secret in secrets), "precondition"
    monkeypatch.setattr("aiohttp.ClientSession", _RaisingSession(error))

    with caplog.at_level("DEBUG", logger="routers.settings"):
        response = await async_client.post(path, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["success"] is False
    records = [r for r in caplog.records if r.name == "routers.settings"]
    assert any(fragment in r.getMessage() for r in records), [
        r.getMessage()[:160] for r in records
    ]
    for record in records:
        message = record.getMessage()
        for secret in secrets:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
    for secret in secrets:
        assert secret not in response.text


# -- security review S15-3: an exception whose ``__str__`` raises ------------
#
# ``redact_log_diagnostic(str(e))`` evaluates ``str(e)`` before the
# redactor's own ``try``. On a mapped-4xx path an exception whose ``__str__``
# raises escaped the ``except`` that was logging it, so the actionable 4xx
# became a 500. ``redact_exception_text(e)`` renders the message inside its
# own ``try``. ``upstream_http_exception`` reads an ``httpx.HTTPStatusError``
# from its response, never from ``str``, so the mapping still happens.

class _UnprintableStatusError(httpx.HTTPStatusError):
    def __str__(self):
        raise RuntimeError("__str__ exploded")


def _unprintable_4xx():
    request = httpx.Request("POST", "http://dispatcharr-s15.invalid/api/x")
    response = httpx.Response(400, request=request, json={"detail": "bad field"})
    return _UnprintableStatusError("unused", request=request, response=response)


class _Unprintable4xxClient:
    """Every client coroutine raises an unprintable upstream 400."""

    def __getattr__(self, name):
        return AsyncMock(side_effect=_unprintable_4xx())


S15_3_ROUTES = [
    ("post", "/api/epg/sources", {"name": "Guide"},
     lambda: patch("routers.epg.get_client", return_value=_Unprintable4xxClient()),
     "routers.epg", "[EPG] Create EPG source rejected by Dispatcharr"),
    ("get", "/api/channel-profiles", None,
     lambda: patch("routers.profiles.get_client", return_value=_Unprintable4xxClient()),
     "routers.profiles", "[PROFILES] Fetch channel profiles rejected by Dispatcharr"),
    ("delete", "/api/channel-groups/5", None,
     lambda: _patches(
         patch("routers.channel_groups.get_client", return_value=_Unprintable4xxClient()),
         patch("routers.channel_groups.hide_associated_group",
               AsyncMock(side_effect=_unprintable_4xx())),
     ),
     "routers.channel_groups", "[GROUPS] Delete channel group 5 rejected by Dispatcharr"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "failure", "logger_name", "fragment"),
    S15_3_ROUTES,
    ids=[f"{m} {p}" for m, p, *_ in S15_3_ROUTES],
)
async def test_unprintable_upstream_4xx_keeps_its_mapped_status(
    async_client, caplog, method, path, body, failure, logger_name, fragment
):
    kwargs = {"json": body} if body is not None else {}
    with failure(), caplog.at_level("DEBUG", logger=logger_name):
        response = await async_client.request(method.upper(), path, **kwargs)

    assert response.status_code == 400, response.text
    messages = [r.getMessage() for r in caplog.records if r.name == logger_name]
    line = [m for m in messages if fragment in m]
    assert line, messages
    assert "_UnprintableStatusError (message unavailable)" in line[0]


# The six f88y3.15 routers that carried ``redact_log_diagnostic(str(<exc>))``
# (S15-3), and the other 13 f88y3.15 routers so none reintroduces it.
F88Y3_15_ROUTERS = sorted([
    "routers/epg.py", "routers/tasks.py", "routers/stats.py", "routers/normalization.py",
    "routers/channel_groups.py", "routers/stream_stats.py", "routers/settings.py",
    "routers/channel_merges.py", "routers/event_sync_reviews.py", "routers/tags.py",
    "routers/cloud_targets.py", "routers/profiles.py", "routers/streams.py",
    "routers/alert_methods.py", "routers/sync_targets.py", "routers/health.py",
    "routers/event_sync_exclusions.py", "routers/client_errors.py", "routers/m3u_digest.py",
])


def _str_of_exception_into_redactor(source: str) -> list[int]:
    """Lines where ``redact_log_diagnostic(str(<name>))`` renders an exception
    bound by an ``except ... as <name>`` in the same module."""
    import ast

    tree = ast.parse(source)
    handler_names = {
        node.name for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.name
    }
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "redact_log_diagnostic":
            continue
        arg = node.args[0]
        if (
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id == "str"
            and len(arg.args) == 1
            and isinstance(arg.args[0], ast.Name)
            and arg.args[0].id in handler_names
        ):
            hits.append(node.lineno)
    return hits


def test_str_of_exception_guard_catches_the_shape():
    """The guard must be able to fail: a known-bad and a known-good sample."""
    bad = (
        "try:\n    pass\nexcept Exception as e:\n"
        "    log.warning('x %s', redact_log_diagnostic(str(e)))\n"
    )
    good = (
        "try:\n    pass\nexcept Exception as e:\n"
        "    log.warning('x %s', redact_exception_text(e))\n"
        "    redact_log_diagnostic(str(result.message))\n"
    )
    assert _str_of_exception_into_redactor(bad) == [4]
    assert _str_of_exception_into_redactor(good) == []


@pytest.mark.parametrize("module", F88Y3_15_ROUTERS)
def test_f88y3_15_router_renders_exception_text_safely(module):
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    assert _str_of_exception_into_redactor((backend / module).read_text()) == []
