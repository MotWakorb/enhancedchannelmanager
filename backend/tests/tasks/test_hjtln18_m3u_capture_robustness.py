"""M3U change capture robustness (bead enhancedchannelmanager-hjtln.18).

Three findings from the DI-4 review of ``capture_m3u_changes``:

- F7: the capture read the account's status once, before the long bulk stream
  pull. A refresh that started during the pull left a half-imported inventory
  recorded under the old timestamp. The capture now re-reads the account after
  the pull and discards the result if a refresh is running or ``updated_at``
  moved.
- F8: the capture swallowed its exceptions and returned None, so the change
  monitor's ``capture_failures`` counter never moved, and a persistent failure
  repeated the full bulk pull every poll with nothing to show for it. Failures
  now reach the caller; the monitor counts them, logs at WARNING and backs off
  per account. It also warns when an account sits in ``fetching``/``parsing``
  past the refresh bound, and an ``error`` status defers capture like a
  running refresh does.
- F9: the snapshot and its change-log rows were committed separately. When
  ``persist_changes`` failed, the snapshot carrying the refresh's timestamp
  was already committed, so the next capture saw that timestamp as captured
  and the refresh's changes were lost. Both now commit in one transaction.

The real ``capture_m3u_changes`` and ``M3UChangeDetector`` run against the
test database; only Dispatcharr is faked.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from models import M3UChangeLog, M3USnapshot

ACCOUNT_ID = 11
T1 = "2026-11-30T10:00:00Z"
T2 = "2026-12-01T10:00:00Z"
T3 = "2026-12-01T11:00:00Z"

GROUPS = [{"id": 1, "name": "Sports"}, {"id": 2, "name": "News"}]
FULL_ROWS = (
    [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]
    + [{"channel_group": 2, "name": f"News {i}"} for i in range(3)]
)


def _account(updated_at, status="success"):
    return {
        "id": ACCOUNT_ID,
        "name": "Prov",
        "is_active": True,
        "updated_at": updated_at,
        "status": status,
        "channel_groups": [
            {"channel_group": 1, "enabled": True},
            {"channel_group": 2, "enabled": True},
        ],
    }


def _client(account, rows=FULL_ROWS, *, during_pull=None):
    """A Dispatcharr fake. ``account`` is the live record: every read returns
    a copy of it as it stands. ``during_pull`` runs once inside the stream
    pull, to change the live record mid-capture."""
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(side_effect=lambda: [dict(account)])
    client.get_m3u_account = AsyncMock(side_effect=lambda _id: dict(account))
    client.get_channel_groups = AsyncMock(return_value=GROUPS)

    async def get_streams(page=1, page_size=500, **_kwargs):
        await asyncio.sleep(0)
        if during_pull is not None and page == 1:
            during_pull(account)
        start = (page - 1) * page_size
        return {"count": len(rows), "results": rows[start:start + page_size]}

    client.get_streams = AsyncMock(side_effect=get_streams)
    return client


def _broken_client(account):
    client = _client(account)
    client.get_streams = AsyncMock(side_effect=RuntimeError("upstream 502"))
    return client


@pytest.fixture(autouse=True)
def _fresh_uncaptured_streaks():
    """The per-account discard/deferral count is process state (review F-B)."""
    import tasks.m3u_refresh as refresh_module

    streaks = getattr(refresh_module, "_UNCAPTURED_STREAKS", None)
    if streaks is not None:
        streaks.clear()
    yield
    if streaks is not None:
        streaks.clear()


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def baseline(session_factory):
    """The account's last capture: T1, with only Sports imported."""
    from m3u_change_detector import M3UChangeDetector

    db = session_factory()
    try:
        M3UChangeDetector(db).create_snapshot(
            m3u_account_id=ACCOUNT_ID,
            groups_data=[
                {"name": "Sports", "stream_count": 4, "enabled": True},
                {"name": "News", "stream_count": 0, "enabled": True},
            ],
            total_streams=4,
            dispatcharr_updated_at=T1,
            stream_names_by_group={"Sports": [f"Sports {i}" for i in range(4)]},
        )
    finally:
        db.close()


def _snapshot_timestamps(session_factory):
    db = session_factory()
    try:
        return [
            s.dispatcharr_updated_at
            for s in db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == ACCOUNT_ID)
            .order_by(M3USnapshot.id)
            .all()
        ]
    finally:
        db.close()


def _change_logs(session_factory):
    db = session_factory()
    try:
        return db.query(M3UChangeLog).filter(M3UChangeLog.m3u_account_id == ACCOUNT_ID).all()
    finally:
        db.close()


def _patches(client, session_factory):
    import tasks.m3u_refresh as refresh_module

    return [
        patch.object(refresh_module, "get_client", return_value=client),
        patch("database.get_session", side_effect=session_factory),
    ]


async def _capture(client, session_factory, **kwargs):
    from tasks.m3u_refresh import capture_m3u_changes

    patches = _patches(client, session_factory)
    for p in patches:
        p.start()
    try:
        return await capture_m3u_changes(ACCOUNT_ID, "Prov", **kwargs)
    finally:
        for p in patches:
            p.stop()


async def _poll_monitor(task, client, session_factory, digest=None):
    """One change-monitor pass on ``task``, with the real capture."""
    patches = _patches(client, session_factory) + [
        patch("tasks.m3u_change_monitor.get_client", return_value=client),
        patch("tasks.m3u_change_monitor.get_session", side_effect=session_factory),
        patch("tasks.m3u_digest.send_immediate_digest", digest or AsyncMock()),
        patch(
            "services.profile_reconcile.reconcile_all_selected_groups",
            AsyncMock(return_value={}),
        ),
    ]
    for p in patches:
        p.start()
    try:
        return await task.execute()
    finally:
        for p in patches:
            p.stop()


def _monitor_warnings(caplog):
    return [
        r.getMessage() for r in caplog.records
        if r.name == "tasks.m3u_change_monitor" and r.levelno == logging.WARNING
    ]


# ---------------------------------------------------------------------------
# F7: a refresh that starts during the bulk pull
# ---------------------------------------------------------------------------


class TestRefreshStartingMidPull:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["fetching", "parsing"])
    async def test_a_refresh_starting_during_the_pull_discards_the_capture(
        self, session_factory, baseline, status,
    ):
        account = _account(T2)

        def refresh_starts(live):
            live["status"] = status

        client = _client(account, during_pull=refresh_starts)
        result = await _capture(client, session_factory, dispatcharr_updated_at=T2)

        assert result is None
        client.get_streams.assert_awaited()
        # Nothing recorded against the inventory the new refresh was rewriting.
        assert _snapshot_timestamps(session_factory) == [T1]
        assert _change_logs(session_factory) == []

    @pytest.mark.asyncio
    async def test_a_timestamp_that_moves_during_the_pull_discards_the_capture(
        self, session_factory, baseline,
    ):
        """A whole refresh can start and finish inside one long pull."""
        account = _account(T2)

        def refresh_ran(live):
            live["updated_at"] = T3

        client = _client(account, during_pull=refresh_ran)
        result = await _capture(
            client, session_factory, dispatcharr_updated_at=T2, account_data=dict(account),
        )

        assert result is None
        assert _snapshot_timestamps(session_factory) == [T1]
        assert _change_logs(session_factory) == []

    @pytest.mark.asyncio
    async def test_the_discarded_refresh_is_captured_once_it_finishes(
        self, session_factory, baseline,
    ):
        account = _account(T2)
        await _capture(
            _client(account, during_pull=lambda live: live.update(status="parsing")),
            session_factory, dispatcharr_updated_at=T2,
        )

        finished = _account(T3)
        result = await _capture(_client(finished), session_factory, dispatcharr_updated_at=T3)

        assert result is not None
        assert _snapshot_timestamps(session_factory) == [T1, T3]
        assert {(log.change_type, log.group_name, log.count) for log in _change_logs(session_factory)} == {
            ("streams_added", "News", 3),
        }


# ---------------------------------------------------------------------------
# F8: failures reach the monitor; backoff; stuck status; error status
# ---------------------------------------------------------------------------


class TestCaptureFailureIsVisible:

    @pytest.mark.asyncio
    async def test_a_capture_failure_reaches_the_caller(self, session_factory, baseline):
        with pytest.raises(RuntimeError, match="upstream 502"):
            await _capture(
                _broken_client(_account(T2)), session_factory, dispatcharr_updated_at=T2,
            )
        assert _snapshot_timestamps(session_factory) == [T1]

    @pytest.mark.asyncio
    async def test_the_monitor_counts_a_real_capture_failure_and_warns(
        self, session_factory, baseline, caplog,
    ):
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        result = await _poll_monitor(
            M3UChangeMonitorTask(), _broken_client(_account(T2)), session_factory,
        )

        assert result.failed_count == 1
        assert "1 account(s) failed change capture" in result.message
        warnings = _monitor_warnings(caplog)
        assert any("Prov" in w and "upstream 502" in w for w in warnings), warnings

    @pytest.mark.asyncio
    async def test_the_refresh_task_survives_a_capture_failure(self, caplog):
        """The refresh itself finished; a capture failure is a warning, and the
        monitor retries the capture because no snapshot carries the timestamp."""
        from tasks.m3u_refresh import M3URefreshTask
        import tasks.m3u_refresh as task_module

        caplog.set_level(logging.INFO)
        client = MagicMock()
        client.get_m3u_accounts = AsyncMock(return_value=[{"id": 1, "name": "Prov", "is_active": True}])
        client.get_channel_groups = AsyncMock(return_value=[])
        client.refresh_m3u_account = AsyncMock(return_value=None)
        reads = iter([
            {"id": 1, "updated_at": T1, "status": "success", "channel_groups": []},
            {"id": 1, "updated_at": T2, "status": "success", "channel_groups": []},
        ])
        client.get_m3u_account = AsyncMock(side_effect=lambda _id: next(reads))
        digest = AsyncMock()

        with patch.object(task_module, "get_client", return_value=client), \
             patch.object(task_module, "capture_m3u_changes",
                          AsyncMock(side_effect=RuntimeError("db locked"))), \
             patch.object(task_module, "_advance_refresh_watermark", MagicMock()), \
             patch.object(task_module, "send_immediate_digest", digest), \
             patch.object(task_module, "POLL_INTERVAL_SECONDS", 0), \
             patch.object(task_module.asyncio, "sleep", new=AsyncMock()):
            result = await M3URefreshTask().execute()

        assert result.success is True
        assert result.success_count == 1
        digest.assert_not_awaited()
        assert any(
            r.levelno == logging.WARNING and "db locked" in r.getMessage()
            for r in caplog.records if r.name == "tasks.m3u_refresh"
        )


class TestMonitorBackoff:

    @pytest.mark.asyncio
    async def test_repeated_failures_back_off_and_stay_visible(self, session_factory, baseline):
        """Backoff (DEFAULTED): after the k-th consecutive failure the monitor
        skips the next 2**(k-1) - 1 polls, capped at 12. The first failure is
        retried on the very next poll, as before."""
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        task = M3UChangeMonitorTask()
        pulls = []
        for _ in range(8):
            client = _broken_client(_account(T2))
            result = await _poll_monitor(task, client, session_factory)
            pulls.append(client.get_streams.await_count)
            # Every poll, attempted or skipped, reports the account as failing.
            assert result.failed_count == 1
            assert "change capture" in result.message

        # Attempt, attempt, skip 1, attempt, skip 3, attempt.
        assert pulls == [1, 1, 0, 1, 0, 0, 0, 1]

    @pytest.mark.asyncio
    async def test_a_successful_capture_clears_the_backoff(self, session_factory, baseline):
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        task = M3UChangeMonitorTask()
        digest = AsyncMock()
        await _poll_monitor(task, _broken_client(_account(T2)), session_factory)
        await _poll_monitor(task, _broken_client(_account(T2)), session_factory)

        # In backoff: the poll after the second failure is skipped.
        skipped = _client(_account(T2))
        await _poll_monitor(task, skipped, session_factory, digest)
        skipped.get_streams.assert_not_awaited()

        good = _client(_account(T2))
        result = await _poll_monitor(task, good, session_factory, digest)
        good.get_streams.assert_awaited()
        digest.assert_awaited_once_with(ACCOUNT_ID)
        assert result.failed_count == 0

        # The counter starts over: one new failure is retried on the next poll.
        await _poll_monitor(task, _broken_client(_account(T3)), session_factory)
        retry = _broken_client(_account(T3))
        await _poll_monitor(task, retry, session_factory)
        retry.get_streams.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_capture_by_another_path_clears_the_backoff(
        self, session_factory, baseline, caplog,
    ):
        """Review F-A: the monitor fails twice (so it would skip the next
        poll), then the scheduled refresh captures the account. With nothing
        left to capture the backoff is cleared, so the next new refresh is
        attempted at once and a fresh failure counts as failure 1."""
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        task = M3UChangeMonitorTask()
        await _poll_monitor(task, _broken_client(_account(T2)), session_factory)
        await _poll_monitor(task, _broken_client(_account(T2)), session_factory)

        # The scheduled refresh task captures T2 through the shared capture.
        assert await _capture(
            _client(_account(T2)), session_factory, dispatcharr_updated_at=T2,
        ) is not None

        # Nothing to capture on this poll.
        idle = _client(_account(T2))
        result = await _poll_monitor(task, idle, session_factory)
        idle.get_streams.assert_not_awaited()
        assert result.failed_count == 0

        # A new refresh: attempted on the very next poll, not skipped.
        caplog.clear()
        fresh = _broken_client(_account(T3))
        await _poll_monitor(task, fresh, session_factory)
        fresh.get_streams.assert_awaited()
        assert any("(1 consecutive failure(s)" in w for w in _monitor_warnings(caplog)), \
            _monitor_warnings(caplog)


class TestRepeatedDiscardsWarn:
    """Review F-B (DEFAULTED, PO to review): a capture discarded mid-pull or
    deferred for an ``error`` status records nothing, which is right once but
    silent forever if it keeps happening (a Dispatcharr refresh interval
    shorter than the pull, or an account stuck in ``error``). After 6 in a row
    the monitor warns and counts a task warning; a capture resets the count."""

    @pytest.mark.asyncio
    async def test_an_account_stuck_in_error_warns_after_six_deferrals(
        self, session_factory, baseline, caplog,
    ):
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        task = M3UChangeMonitorTask()
        for poll in range(1, 7):
            caplog.clear()
            result = await _poll_monitor(task, _client(_account(T2, "error")), session_factory)
            warned = [w for w in _monitor_warnings(caplog) if "consecutive" in w and "not captured" in w]
            if poll < 6:
                assert warned == [] and result.failed_count == 0, (poll, warned)
            else:
                assert len(warned) == 1 and "Prov" in warned[0], warned
                assert result.failed_count == 1
                assert "repeatedly not captured" in result.message

    @pytest.mark.asyncio
    async def test_refreshes_overlapping_every_pull_warn_after_six_discards(
        self, session_factory, baseline, caplog,
    ):
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        task = M3UChangeMonitorTask()
        results = []
        for poll in range(6):
            account = _account(f"2026-12-01T10:{poll:02d}:00Z")
            # Each pull is overtaken by the next refresh.
            client = _client(
                account,
                during_pull=lambda live, poll=poll: live.update(updated_at=f"2026-12-01T10:{poll:02d}:30Z"),
            )
            results.append(await _poll_monitor(task, client, session_factory))

        assert [r.failed_count for r in results] == [0, 0, 0, 0, 0, 1]
        assert _snapshot_timestamps(session_factory) == [T1]

    @pytest.mark.asyncio
    async def test_a_capture_resets_the_count(self, session_factory, baseline, caplog):
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        task = M3UChangeMonitorTask()
        for _ in range(5):
            await _poll_monitor(task, _client(_account(T2, "error")), session_factory)
        await _poll_monitor(task, _client(_account(T2)), session_factory)  # captured
        results = [
            await _poll_monitor(task, _client(_account(T3, "error")), session_factory)
            for _ in range(5)
        ]

        assert [r.failed_count for r in results] == [0] * 5
        assert not any("not captured" in w for w in _monitor_warnings(caplog))


class TestSnapshotCarriesThePulledTimestamp:

    @pytest.mark.asyncio
    async def test_the_snapshot_is_tagged_with_the_timestamp_the_data_was_pulled_at(
        self, session_factory, baseline,
    ):
        """Review F-C: the monitor passes the account LIST's timestamp, but the
        capture re-reads the account before pulling. When a refresh finished
        in between, the data belongs to the newer timestamp."""
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        task = M3UChangeMonitorTask()
        client = _client(_account(T3))
        client.get_m3u_accounts = AsyncMock(return_value=[_account(T2)])

        await _poll_monitor(task, client, session_factory)

        assert _snapshot_timestamps(session_factory) == [T1, T3]

        # The list now shows T3: already captured, no second pull.
        again = _client(_account(T3))
        await _poll_monitor(task, again, session_factory)
        again.get_streams.assert_not_awaited()
        assert _snapshot_timestamps(session_factory) == [T1, T3]


class TestStuckRefreshStatus:

    @pytest.mark.asyncio
    async def test_the_monitor_warns_when_a_refresh_status_is_stuck(
        self, session_factory, baseline, caplog,
    ):
        """Threshold (DEFAULTED): the refresh bound, 900s."""
        import tasks.m3u_change_monitor as monitor_module
        from tasks.m3u_change_monitor import M3UChangeMonitorTask

        caplog.set_level(logging.INFO)
        task = M3UChangeMonitorTask()
        now = [1000.0]
        with patch.object(monitor_module, "_clock", side_effect=lambda: now[0]):
            await _poll_monitor(task, _client(_account(T2, "parsing")), session_factory)
            assert not any("stuck" in w for w in _monitor_warnings(caplog))

            now[0] += 600
            await _poll_monitor(task, _client(_account(T2, "parsing")), session_factory)
            assert not any("stuck" in w for w in _monitor_warnings(caplog))

            now[0] += 301
            result = await _poll_monitor(task, _client(_account(T2, "parsing")), session_factory)
            stuck = [w for w in _monitor_warnings(caplog) if "stuck" in w]
            assert len(stuck) == 1 and "Prov" in stuck[0] and "parsing" in stuck[0], stuck
            assert "stuck" in result.message

            # The refresh finishes: the clock for that account resets.
            caplog.clear()
            now[0] += 300
            await _poll_monitor(task, _client(_account(T2, "success")), session_factory)
            now[0] += 300
            await _poll_monitor(task, _client(_account(T3, "fetching")), session_factory)
            assert not any("stuck" in w for w in _monitor_warnings(caplog))


class TestErrorStatusDefersCapture:

    @pytest.mark.asyncio
    async def test_an_account_in_error_is_not_captured(self, session_factory, baseline):
        """DEFAULTED: Dispatcharr's parse step commits stream batches as it goes
        and its error handler saves only status and last_message, so an account
        in ``error`` can hold a partly imported inventory."""
        client = _client(_account(T2, "error"))
        result = await _capture(client, session_factory, dispatcharr_updated_at=T2)

        assert result is None
        client.get_streams.assert_not_awaited()
        assert _snapshot_timestamps(session_factory) == [T1]

    @pytest.mark.asyncio
    async def test_an_account_that_errors_during_the_pull_is_not_captured(
        self, session_factory, baseline,
    ):
        client = _client(_account(T2), during_pull=lambda live: live.update(status="error"))
        result = await _capture(client, session_factory, dispatcharr_updated_at=T2)

        assert result is None
        assert _snapshot_timestamps(session_factory) == [T1]


# ---------------------------------------------------------------------------
# F9: snapshot and change log commit together
# ---------------------------------------------------------------------------


class TestSnapshotAndChangesAreAtomic:

    @pytest.mark.asyncio
    async def test_a_persist_failure_rolls_back_and_the_retry_records_the_changes(
        self, session_factory, baseline,
    ):
        from m3u_change_detector import M3UChangeDetector

        real_persist = M3UChangeDetector.persist_changes
        calls = {"n": 0}

        def persist_fails_once(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("disk I/O error")
            return real_persist(self, *args, **kwargs)

        account = _account(T2)
        with patch.object(M3UChangeDetector, "persist_changes", persist_fails_once):
            try:
                await _capture(_client(account), session_factory, dispatcharr_updated_at=T2)
            except RuntimeError:
                pass  # F8: the failure reaches the caller.

            # The failed capture left nothing behind: no snapshot claiming T2.
            assert _snapshot_timestamps(session_factory) == [T1]
            assert _change_logs(session_factory) == []

            result = await _capture(_client(account), session_factory, dispatcharr_updated_at=T2)

        assert result is not None
        assert _snapshot_timestamps(session_factory) == [T1, T2]
        assert {(log.change_type, log.group_name, log.count) for log in _change_logs(session_factory)} == {
            ("streams_added", "News", 3),
        }
