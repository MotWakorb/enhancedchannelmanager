"""Scheduled refresh: change capture includes groups the refresh created
(bead enhancedchannelmanager-hjtln.15).

The scheduled ``m3u_refresh`` task fetches the channel-group list once, before
any account refreshes (bead iwfr7 cut the API volume that way), and hands it
to ``capture_m3u_changes``. A group the refresh itself creates is missing from
that list. Capture resolves the account's ``channel_groups[]`` IDs and every
stream's ``channel_group`` through it, so the new group and its streams were
dropped from the snapshot and the change log.

These tests run the real task, the real ``capture_m3u_changes`` and the real
``M3UChangeDetector`` against the test database; only Dispatcharr is faked.
They also pin the iwfr7 property: the group list is still fetched once per
run when no refresh adds a group, and never once per account.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from models import M3UChangeLog, M3USnapshot

T1 = "2026-11-30T10:00:00Z"
T2 = "2026-12-01T10:00:00Z"

SPORTS = {"id": 1, "name": "Sports"}
NEWS = {"id": 2, "name": "News"}
MOVIES = {"id": 3, "name": "Movies"}


class FakeDispatcharr:
    """Dispatcharr with a live, global channel-group list and per-account
    inventories. ``refresh_adds`` maps an account ID to the groups (and their
    stream names) its refresh creates."""

    def __init__(self, accounts, groups, streams, refresh_adds=None):
        self.accounts = accounts          # {id: account dict}
        self.groups = list(groups)        # global channel-group list
        self.streams = streams            # {account_id: [stream rows]}
        self.refresh_adds = refresh_adds or {}
        self.group_list_calls = 0
        self.group_list_error = None

        self.client = MagicMock()
        self.client.get_m3u_accounts = AsyncMock(
            side_effect=lambda: [dict(a) for a in self.accounts.values()]
        )
        self.client.get_m3u_account = AsyncMock(side_effect=self._get_account)
        self.client.get_channel_groups = AsyncMock(side_effect=self._get_groups)
        self.client.refresh_m3u_account = AsyncMock(side_effect=self._refresh)
        self.client.get_streams = AsyncMock(side_effect=self._get_streams)

    async def _get_account(self, account_id):
        account = self.accounts[account_id]
        return {**account, "channel_groups": [dict(g) for g in account["channel_groups"]]}

    async def _get_groups(self):
        self.group_list_calls += 1
        if self.group_list_error is not None:
            raise self.group_list_error
        return [dict(g) for g in self.groups]

    async def _refresh(self, account_id):
        account = self.accounts[account_id]
        for group, names in self.refresh_adds.get(account_id, []):
            if group not in self.groups:
                self.groups.append(group)
            account["channel_groups"].append({"channel_group": group["id"], "enabled": True})
            self.streams[account_id].extend(
                {"channel_group": group["id"], "name": name} for name in names
            )
        account["updated_at"] = T2
        account["status"] = "success"

    async def _get_streams(self, page=1, page_size=500, m3u_account=None, **_kwargs):
        await asyncio.sleep(0)
        rows = self.streams[m3u_account]
        start = (page - 1) * page_size
        return {"count": len(rows), "results": rows[start:start + page_size]}


def _account(account_id, name, group_ids):
    return {
        "id": account_id,
        "name": name,
        "is_active": True,
        "updated_at": T1,
        "status": "success",
        "channel_groups": [{"channel_group": gid, "enabled": True} for gid in group_ids],
    }


@pytest.fixture(autouse=True)
def _fresh_uncaptured_streaks():
    import tasks.m3u_refresh as refresh_module

    refresh_module._UNCAPTURED_STREAKS.clear()
    yield
    refresh_module._UNCAPTURED_STREAKS.clear()


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


def _baseline(session_factory, account_id, groups_with_names):
    """The account's last capture, at T1."""
    from m3u_change_detector import M3UChangeDetector

    db = session_factory()
    try:
        M3UChangeDetector(db).create_snapshot(
            m3u_account_id=account_id,
            groups_data=[
                {"name": name, "stream_count": len(names), "enabled": True}
                for name, names in groups_with_names.items()
            ],
            total_streams=sum(len(n) for n in groups_with_names.values()),
            dispatcharr_updated_at=T1,
            stream_names_by_group=groups_with_names,
        )
    finally:
        db.close()


def _change_logs(session_factory, account_id):
    db = session_factory()
    try:
        return {
            (log.change_type, log.group_name, log.count)
            for log in db.query(M3UChangeLog)
            .filter(M3UChangeLog.m3u_account_id == account_id)
            .all()
        }
    finally:
        db.close()


def _snapshot_timestamps(session_factory, account_id):
    db = session_factory()
    try:
        return [
            s.dispatcharr_updated_at
            for s in db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == account_id)
            .order_by(M3USnapshot.id)
            .all()
        ]
    finally:
        db.close()


def _latest_snapshot_groups(session_factory, account_id):
    db = session_factory()
    try:
        snap = (
            db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == account_id)
            .order_by(M3USnapshot.id.desc())
            .first()
        )
        return {g["name"]: g for g in snap.get_groups_data().get("groups", [])}
    finally:
        db.close()


async def _run_refresh_task(fake, session_factory):
    import tasks.m3u_refresh as task_module

    with patch.object(task_module, "get_client", return_value=fake.client), \
         patch("database.get_session", side_effect=session_factory), \
         patch.object(task_module, "_advance_refresh_watermark", MagicMock()), \
         patch.object(task_module, "send_immediate_digest", AsyncMock()), \
         patch.object(task_module, "invalidate_refreshed_stream_caches", MagicMock()), \
         patch.object(task_module, "POLL_INTERVAL_SECONDS", 0), \
         patch.object(task_module.asyncio, "sleep", new=AsyncMock()):
        return await task_module.M3URefreshTask().execute()


SPORTS_NAMES = [f"Sports {i}" for i in range(4)]
NEWS_NAMES = [f"News {i}" for i in range(3)]


class TestGroupCreatedByTheRefresh:

    @pytest.mark.asyncio
    async def test_streams_in_a_group_the_refresh_created_are_captured_as_additions(
        self, session_factory,
    ):
        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        fake = FakeDispatcharr(
            accounts={1: _account(1, "Prov", [1])},
            groups=[SPORTS],
            streams={1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES]},
            refresh_adds={1: [(NEWS, NEWS_NAMES)]},
        )

        result = await _run_refresh_task(fake, session_factory)

        assert result.success is True
        assert _snapshot_timestamps(session_factory, 1) == [T1, T2]
        # The detector records a group that is new since the last snapshot as
        # one ``group_added`` row whose count is its streams.
        assert _change_logs(session_factory, 1) == {("group_added", "News", 3)}
        # The snapshot holds the new group's streams, so the next refresh
        # diffs News stream by stream.
        news = _latest_snapshot_groups(session_factory, 1)["News"]
        assert news["stream_count"] == 3
        assert news["stream_names"] == NEWS_NAMES

    @pytest.mark.asyncio
    async def test_a_group_created_by_a_later_account_in_the_run_is_captured_too(
        self, session_factory,
    ):
        """The run-level list stays current across accounts: the second
        account's new group is resolved even after the first one refetched."""
        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        _baseline(session_factory, 2, {"Sports": SPORTS_NAMES})
        fake = FakeDispatcharr(
            accounts={1: _account(1, "A", [1]), 2: _account(2, "B", [1])},
            groups=[SPORTS],
            streams={
                1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES],
                2: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES],
            },
            refresh_adds={1: [(NEWS, NEWS_NAMES)], 2: [(MOVIES, ["Movie 0", "Movie 1"])]},
        )

        await _run_refresh_task(fake, session_factory)

        assert _change_logs(session_factory, 1) == {("group_added", "News", 3)}
        assert _change_logs(session_factory, 2) == {("group_added", "Movies", 2)}
        # The run's first fetch, then one refetch per account that created a
        # group the run's copy lacked.
        assert fake.group_list_calls == 3

    @pytest.mark.asyncio
    async def test_a_failed_refetch_records_nothing_and_leaves_the_refresh_for_the_monitor(
        self, session_factory,
    ):
        """A refetch failure is a capture failure (bead hjtln.18): no partial
        snapshot that would mark this refresh captured without its new group."""
        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        fake = FakeDispatcharr(
            accounts={1: _account(1, "Prov", [1])},
            groups=[SPORTS],
            streams={1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES]},
            refresh_adds={1: [(NEWS, NEWS_NAMES)]},
        )
        original_refresh = fake.client.refresh_m3u_account.side_effect

        async def refresh_then_break_group_list(account_id):
            await original_refresh(account_id)
            fake.group_list_error = RuntimeError("upstream 502")

        fake.client.refresh_m3u_account.side_effect = refresh_then_break_group_list

        result = await _run_refresh_task(fake, session_factory)

        # The refresh itself finished; only the capture failed.
        assert result.success is True
        assert _snapshot_timestamps(session_factory, 1) == [T1]
        assert _change_logs(session_factory, 1) == set()


async def _capture_directly(fake, session_factory, account_id, **kwargs):
    import tasks.m3u_refresh as task_module

    with patch.object(task_module, "get_client", return_value=fake.client), \
         patch("database.get_session", side_effect=session_factory):
        return await task_module.capture_m3u_changes(account_id, "Prov", **kwargs)


class TestCaptureGivenAStaleList:
    """``capture_m3u_changes`` itself refetches a caller's stale list (review
    DI15-1), not only the refresh task's loop."""

    @pytest.mark.asyncio
    async def test_a_stale_list_passed_to_capture_still_captures_the_new_group(
        self, session_factory,
    ):
        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        account = _account(1, "Prov", [1, 2])
        account["updated_at"] = T2
        fake = FakeDispatcharr(
            accounts={1: account},
            groups=[SPORTS, NEWS],
            streams={1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES]
                     + [{"channel_group": 2, "name": n} for n in NEWS_NAMES]},
        )

        await _capture_directly(
            fake, session_factory, 1,
            dispatcharr_updated_at=T2,
            account_data=await fake.client.get_m3u_account(1),
            all_channel_groups=[SPORTS],
        )

        news = _latest_snapshot_groups(session_factory, 1)["News"]
        assert news["stream_count"] == 3
        assert news["stream_names"] == NEWS_NAMES
        assert _change_logs(session_factory, 1) == {("group_added", "News", 3)}

    @pytest.mark.asyncio
    async def test_a_group_missing_even_after_the_refetch_is_logged_once(
        self, session_factory, caplog,
    ):
        """Review DI15-2: a listed group the refetched list still lacks is
        dropped from the capture, and says so once."""
        import logging

        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        account = _account(1, "Prov", [1, 98, 99])
        account["updated_at"] = T2
        fake = FakeDispatcharr(
            accounts={1: account},
            groups=[SPORTS],
            streams={1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES]
                     + [{"channel_group": 99, "name": "orphan"}]},
        )

        caplog.set_level(logging.WARNING, logger="tasks.m3u_refresh")
        await _capture_directly(
            fake, session_factory, 1,
            dispatcharr_updated_at=T2,
            account_data=await fake.client.get_m3u_account(1),
            all_channel_groups=[SPORTS],
        )

        warnings = [
            r.getMessage() for r in caplog.records
            if r.name == "tasks.m3u_refresh" and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1, warnings
        assert "account 1" in warnings[0]
        assert "[98, 99]" in warnings[0]
        # The capture itself still ran for the groups it could name.
        assert _snapshot_timestamps(session_factory, 1) == [T1, T2]

    @pytest.mark.asyncio
    async def test_no_warning_when_every_listed_group_is_named(self, session_factory, caplog):
        import logging

        _baseline(session_factory, 1, {"Sports": SPORTS_NAMES})
        account = _account(1, "Prov", [1])
        account["updated_at"] = T2
        fake = FakeDispatcharr(
            accounts={1: account},
            groups=[SPORTS],
            streams={1: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES]},
        )

        caplog.set_level(logging.WARNING, logger="tasks.m3u_refresh")
        await _capture_directly(
            fake, session_factory, 1,
            dispatcharr_updated_at=T2,
            account_data=await fake.client.get_m3u_account(1),
            all_channel_groups=[SPORTS],
        )

        assert not [
            r for r in caplog.records
            if r.name == "tasks.m3u_refresh" and r.levelno == logging.WARNING
        ]


class TestChannelGroupsCovering:

    @pytest.mark.asyncio
    async def test_a_list_that_covers_the_account_is_reused(self):
        from tasks.m3u_refresh import channel_groups_covering

        client = MagicMock()
        client.get_channel_groups = AsyncMock()
        groups = [SPORTS, NEWS]
        account = _account(1, "Prov", [1, 2])

        assert await channel_groups_covering(client, groups, account) is groups
        client.get_channel_groups.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("given", [None, [SPORTS]])
    async def test_a_missing_or_stale_list_is_fetched(self, given):
        from tasks.m3u_refresh import channel_groups_covering

        client = MagicMock()
        client.get_channel_groups = AsyncMock(return_value=[SPORTS, NEWS])

        result = await channel_groups_covering(client, given, _account(1, "Prov", [1, 2]))

        assert result == [SPORTS, NEWS]
        client.get_channel_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_refetch_failure_propagates(self):
        from tasks.m3u_refresh import channel_groups_covering

        client = MagicMock()
        client.get_channel_groups = AsyncMock(side_effect=RuntimeError("upstream 502"))

        with pytest.raises(RuntimeError, match="upstream 502"):
            await channel_groups_covering(client, [SPORTS], _account(1, "Prov", [1, 2]))


class TestGroupListApiVolume:
    """iwfr7: the group list is a per-run read, not a per-account one."""

    @pytest.mark.asyncio
    async def test_one_group_list_fetch_per_run_when_no_group_is_created(self, session_factory):
        accounts = {i: _account(i, f"Prov {i}", [1]) for i in (1, 2, 3)}
        fake = FakeDispatcharr(
            accounts=accounts,
            groups=[SPORTS],
            streams={i: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES] for i in accounts},
        )

        await _run_refresh_task(fake, session_factory)

        assert fake.group_list_calls == 1

    @pytest.mark.asyncio
    async def test_a_created_group_costs_one_extra_fetch_not_one_per_account(
        self, session_factory,
    ):
        """Account 1's refresh creates News, which account 2 also lists.
        One refetch covers both; account 3 creates nothing."""
        accounts = {i: _account(i, f"Prov {i}", [1]) for i in (1, 2, 3)}
        fake = FakeDispatcharr(
            accounts=accounts,
            groups=[SPORTS],
            streams={i: [{"channel_group": 1, "name": n} for n in SPORTS_NAMES] for i in accounts},
            refresh_adds={1: [(NEWS, NEWS_NAMES)], 2: [(NEWS, NEWS_NAMES)]},
        )

        await _run_refresh_task(fake, session_factory)

        assert fake.group_list_calls == 2
