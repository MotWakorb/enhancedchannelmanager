"""A blocked Dispatcharr live status page is reported once, not every 10 seconds.

Bead enhancedchannelmanager-nz3y8. Field debug bundle (ECM 0.18.2-0203):
behind an authentication gateway, ``GET /proxy/ts/status`` answered ``302
Found`` to a login page on every poll, and the bandwidth tracker logged a
WARNING with the full redirect target every 10 s (about 8,500 lines a day)
while live stats, bandwidth and watch history silently stopped.

The fake Dispatcharr is the real ``DispatcharrClient`` over an
``httpx.MockTransport``, so the 302 reaches the tracker exactly as in the
field. Polls are driven by calling ``_collect_stats`` and reading the delay
the loop would sleep next, never by sleeping.
"""

import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bandwidth_tracker import (
    LIVE_STATUS_BACKOFF_MAX_SECONDS,
    LIVE_STATUS_NOTICE_SOURCE,
    BandwidthTracker,
)
from dispatcharr_client import DispatcharrClient, DispatcharrSettings
from models import Notification
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.asyncio

LOGIN_LOCATION = (
    "https://dispatcharr.example.invalid/auth/resource/"
    "dde05db4-9bea-487f-82e9-9df2b5593695"
    "?redirect=https%3A%2F%2Fdispatcharr.example.invalid%2Fproxy%2Fts%2Fstatus"
)


class FakeDispatcharr:
    """Serves /proxy/ts/status from whatever ``answer`` currently returns."""

    def __init__(self):
        self.answer = lambda: httpx.Response(302, headers={"Location": LOGIN_LOCATION})
        self.client = DispatcharrClient(
            DispatcharrSettings(
                url="https://dispatcharr.example.invalid",
                auth_method="api_key",
                api_key="synthetic-nz3y8-key",
            )
        )
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(self._serve))

    def _serve(self, request):
        if request.url.path == "/proxy/ts/status":
            return self.answer()
        raise AssertionError(request.url.path)


@pytest.fixture
def env(test_engine):
    sessions = sessionmaker(bind=test_engine, expire_on_commit=False)
    fake = FakeDispatcharr()
    tracker = BandwidthTracker(fake.client, poll_interval=10)
    # Only the live status read is under test: what the tracker does with a
    # successful snapshot is covered elsewhere.
    tracker._process_channel_snapshot = AsyncMock()
    dispatch = AsyncMock()
    with (
        patch("services.notification_service.get_session", sessions),
        patch("bandwidth_tracker.get_session", sessions),
        patch("services.notification_service._dispatch_to_alert_channels", dispatch),
    ):
        yield tracker, fake, sessions, dispatch


def _notices(sessions):
    with sessions() as session:
        return session.query(Notification).filter(
            Notification.source == LIVE_STATUS_NOTICE_SOURCE
        ).all()


def _bandwidth_warnings(caplog):
    return [r for r in caplog.records
            if r.name == "bandwidth_tracker" and r.levelno >= logging.WARNING]


async def test_blocked_page_logs_once_and_raises_one_notice(env, caplog):
    tracker, _, sessions, dispatch = env

    with caplog.at_level(logging.DEBUG, logger="bandwidth_tracker"):
        for _ in range(20):
            await tracker._collect_stats()

    warnings = _bandwidth_warnings(caplog)
    assert len(warnings) == 1
    assert "redirected ECM to a login page" in warnings[0].getMessage()
    for record in caplog.records:
        for leaked in ("auth/resource", "dde05db4", "redirect="):
            assert leaked not in record.getMessage()
    notices = _notices(sessions)
    assert len(notices) == 1
    assert notices[0].type == "error"
    assert "redirected ECM to a login page" in notices[0].message
    assert "allow /proxy/ts/status" in notices[0].message
    assert dispatch.await_count == 1


async def test_blocked_page_backs_off_to_a_bounded_delay(env):
    tracker, _, _, _ = env
    assert tracker._next_poll_delay() == 10

    delays = []
    for _ in range(10):
        await tracker._collect_stats()
        delays.append(tracker._next_poll_delay())

    assert delays[0] > 10
    assert delays == sorted(delays)
    assert delays[-1] == LIVE_STATUS_BACKOFF_MAX_SECONDS
    assert LIVE_STATUS_BACKOFF_MAX_SECONDS <= 300


async def test_recovery_clears_the_notice_and_restores_the_cadence(env, caplog):
    tracker, fake, sessions, _ = env
    for _ in range(3):
        await tracker._collect_stats()
    assert len(_notices(sessions)) == 1

    fake.answer = lambda: httpx.Response(200, json={"channels": [], "count": 0})
    with caplog.at_level(logging.INFO, logger="bandwidth_tracker"):
        await tracker._collect_stats()
        await tracker._collect_stats()

    assert _notices(sessions) == []
    assert tracker._next_poll_delay() == 10
    recovered = [r for r in caplog.records if "readable again" in r.getMessage()]
    assert len(recovered) == 1
    assert tracker._process_channel_snapshot.await_count == 2


async def test_a_different_refusal_replaces_the_notice(env):
    tracker, fake, sessions, dispatch = env
    await tracker._collect_stats()
    fake.answer = lambda: httpx.Response(403, json={"detail": "no"})
    await tracker._collect_stats()
    await tracker._collect_stats()

    notices = _notices(sessions)
    assert len(notices) == 1
    assert "refused ECM's access" in notices[0].message
    assert dispatch.await_count == 2


async def test_a_stale_notice_is_cleared_by_the_first_good_read_after_restart(env):
    tracker, fake, sessions, _ = env
    await tracker._collect_stats()
    assert len(_notices(sessions)) == 1

    fake.answer = lambda: httpx.Response(200, json={"channels": [], "count": 0})
    restarted = BandwidthTracker(fake.client, poll_interval=10)
    restarted._process_channel_snapshot = AsyncMock()
    await restarted._collect_stats()

    assert _notices(sessions) == []


async def test_transient_failures_keep_the_cadence_and_log_once(env, caplog):
    tracker, fake, sessions, dispatch = env
    fake.answer = lambda: httpx.Response(503, text="busy")

    with caplog.at_level(logging.DEBUG, logger="bandwidth_tracker"):
        for _ in range(5):
            await tracker._collect_stats()

    assert tracker._next_poll_delay() == 10
    assert len(_bandwidth_warnings(caplog)) == 1
    assert _notices(sessions) == []
    assert dispatch.await_count == 0
