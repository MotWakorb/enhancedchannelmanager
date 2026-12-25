"""Database Cleanup removes the M3U snapshots (bead
enhancedchannelmanager-e75e9) and change-log rows (bead s9k0z) of accounts
deleted directly in Dispatcharr.

Cleanup keeps each account's newest snapshot whatever its age (bead qbd8j),
and ECM's own account delete removes them all. An account deleted in
Dispatcharr itself left its newest snapshot (up to ~650 KB) forever, and its
change-log rows until retention pruned them.

The pass acts only on a complete account list. A fetch error, a non-list
body, an empty list, an entry without a usable id, or a list that shares no
account with ECM's records deletes nothing and says why. Baseline markers are
left alone.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from models import Base, M3UAccountBaseline, M3UChangeLog, M3USnapshot
from tasks.cleanup import CleanupTask

FETCH = "tasks.cleanup._fetch_dispatcharr_m3u_accounts"


def _engine(db_file: Path):
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        m3u_snapshot_days=30,
        m3u_change_log_days=90,
        auto_creation_snapshot_days=30,
        auto_creation_snapshot_max=50,
        unique_client_connection_days=90,
    )


def _seed_account(session, account_id: int, *, name: str | None, snapshots: int = 1) -> None:
    now = datetime.utcnow()
    for i in range(snapshots):
        ts = now - timedelta(days=2 + i)
        session.add(M3USnapshot(
            m3u_account_id=account_id,
            snapshot_time=ts,
            groups_data=json.dumps({"groups": []}),
            total_streams=0,
            created_at=ts,
        ))
    session.add(M3UAccountBaseline(
        m3u_account_id=account_id,
        first_captured_at=now - timedelta(days=60),
        account_name=name,
    ))
    session.commit()


def _snapshot_accounts(engine) -> dict[int, int]:
    session = sessionmaker(bind=engine)()
    try:
        counts: dict[int, int] = {}
        for snap in session.query(M3USnapshot).all():
            counts[snap.m3u_account_id] = counts.get(snap.m3u_account_id, 0) + 1
        return counts
    finally:
        session.close()


def _marker_accounts(engine) -> set[int]:
    session = sessionmaker(bind=engine)()
    try:
        return {row.m3u_account_id for row in session.query(M3UAccountBaseline).all()}
    finally:
        session.close()


def _add_change_rows(engine, rows_per_account: dict[int, int]) -> None:
    session = sessionmaker(bind=engine)()
    try:
        for account_id, rows in rows_per_account.items():
            for _ in range(rows):
                session.add(M3UChangeLog(
                    m3u_account_id=account_id, change_time=datetime.utcnow(),
                    change_type="group_added", group_name="Sports", count=1,
                ))
        session.commit()
    finally:
        session.close()


def _change_row_accounts(engine) -> dict[int, int]:
    session = sessionmaker(bind=engine)()
    try:
        counts: dict[int, int] = {}
        for row in session.query(M3UChangeLog).all():
            counts[row.m3u_account_id] = counts.get(row.m3u_account_id, 0) + 1
        return counts
    finally:
        session.close()


async def _run(engine, fetch):
    session = sessionmaker(bind=engine)()
    task = CleanupTask()
    task.vacuum_db = False
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=_settings()), \
         patch(FETCH, fetch):
        return await task.execute()


@pytest.fixture
def engine(tmp_path):
    engine = _engine(tmp_path / "deleted_accounts.db")
    session = sessionmaker(bind=engine)()
    _seed_account(session, 1, name="Alpha TV")
    _seed_account(session, 2, name="Beta TV", snapshots=2)
    _seed_account(session, 3, name=None)
    session.close()
    yield engine
    engine.dispose()


class TestRemovesDeletedAccounts:
    @pytest.mark.asyncio
    async def test_snapshots_of_accounts_missing_from_dispatcharr_are_removed(self, engine):
        result = await _run(engine, AsyncMock(return_value=[{"id": 1, "name": "Alpha TV"}]))

        assert _snapshot_accounts(engine) == {1: 1}
        assert result.details["deleted"]["m3u_deleted_account_snapshots"] == 3

    @pytest.mark.asyncio
    async def test_present_accounts_keep_every_snapshot(self, engine):
        await _run(engine, AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 99}]))

        assert _snapshot_accounts(engine) == {1: 1, 2: 2}

    @pytest.mark.asyncio
    async def test_the_baseline_markers_of_removed_accounts_are_kept(self, engine):
        """Only snapshots go. If an account judged gone is still in Dispatcharr,
        its kept marker makes the next capture a quiet baseline, not a flood."""
        await _run(engine, AsyncMock(return_value=[{"id": 1}]))

        assert _marker_accounts(engine) == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_an_account_with_only_a_marker_is_not_reported(self, engine):
        session = sessionmaker(bind=engine)()
        session.add(M3UAccountBaseline(
            m3u_account_id=60, first_captured_at=datetime.utcnow(), account_name="Old TV",
        ))
        session.commit()
        session.close()

        result = await _run(engine, AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 3}]))

        assert _marker_accounts(engine) == {1, 2, 3, 60}
        assert result.details["m3u_deleted_accounts"] == {"removed": [], "not_checked": None}

    @pytest.mark.asyncio
    async def test_change_rows_of_removed_accounts_are_removed(self, engine):
        """Bead s9k0z: the change-log rows of an account gone from Dispatcharr
        go with its snapshots; a present account keeps its rows."""
        _add_change_rows(engine, {1: 2, 2: 3})

        result = await _run(engine, AsyncMock(return_value=[{"id": 1}]))

        assert _change_row_accounts(engine) == {1: 2}
        assert result.details["deleted"]["m3u_deleted_account_change_logs"] == 3

    @pytest.mark.asyncio
    async def test_an_account_with_only_change_rows_is_removed(self, engine):
        """Its snapshots went earlier (an older cleanup, or 8b), but its change
        rows still name it in M3U Changes."""
        _add_change_rows(engine, {40: 2})
        session = sessionmaker(bind=engine)()
        session.add(M3UAccountBaseline(
            m3u_account_id=40, first_captured_at=datetime.utcnow(), account_name="Delta TV",
        ))
        session.commit()
        session.close()

        result = await _run(engine, AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 3}]))

        assert _change_row_accounts(engine) == {}
        assert _marker_accounts(engine) == {1, 2, 3, 40}
        assert result.details["m3u_deleted_accounts"] == {
            "removed": ["Delta TV"], "not_checked": None,
        }
        assert result.message.endswith(
            "Removed 2 M3U change-log rows of 1 account no longer in "
            "Dispatcharr: 'Delta TV'."
        )

    @pytest.mark.asyncio
    async def test_change_rows_written_after_the_list_was_fetched_are_kept(self, engine):
        session = sessionmaker(bind=engine)()

        async def fetch_then_capture():
            later = datetime.utcnow() + timedelta(seconds=1)
            session.add(M3UChangeLog(
                m3u_account_id=51, change_time=later,
                change_type="group_added", group_name="Sports", count=1,
            ))
            session.commit()
            return [{"id": 1}]

        await _run(engine, fetch_then_capture)
        session.close()

        assert _change_row_accounts(engine) == {51: 1}

    @pytest.mark.asyncio
    async def test_a_snapshot_taken_after_the_list_was_fetched_is_kept(self, engine):
        """An account created and captured while the list was in flight is
        not in the list, and is not deleted."""
        session = sessionmaker(bind=engine)()

        async def fetch_then_capture():
            later = datetime.utcnow() + timedelta(seconds=1)
            session.add(M3USnapshot(
                m3u_account_id=50, snapshot_time=later, groups_data="{}",
                total_streams=0, created_at=later,
            ))
            session.add(M3UAccountBaseline(m3u_account_id=50, first_captured_at=later))
            session.commit()
            return [{"id": 1}]

        await _run(engine, fetch_then_capture)
        session.close()

        assert _snapshot_accounts(engine) == {1: 1, 50: 1}
        assert _marker_accounts(engine) == {1, 2, 3, 50}


class TestResultText:
    @pytest.mark.asyncio
    async def test_the_message_names_the_removed_accounts(self, engine):
        result = await _run(engine, AsyncMock(return_value=[{"id": 1}]))

        assert result.success is True
        assert result.message.endswith(
            "Removed 3 M3U snapshots of 2 accounts no longer in Dispatcharr: "
            "'Beta TV' and an account removed in Dispatcharr."
        )
        assert result.details["m3u_deleted_accounts"] == {
            "removed": ["Beta TV", "an account removed in Dispatcharr"],
            "not_checked": None,
        }

    @pytest.mark.asyncio
    async def test_the_message_counts_removed_change_rows(self, engine):
        _add_change_rows(engine, {2: 1, 3: 2})

        result = await _run(engine, AsyncMock(return_value=[{"id": 1}]))

        assert result.message.endswith(
            "Removed 3 M3U snapshots and 3 M3U change-log rows of 2 accounts "
            "no longer in Dispatcharr: 'Beta TV' and an account removed in "
            "Dispatcharr."
        )

    @pytest.mark.asyncio
    async def test_one_named_account_reads_in_the_singular(self, engine):
        result = await _run(engine, AsyncMock(return_value=[{"id": 1}, {"id": 2}]))

        assert result.message.endswith(
            "Removed 1 M3U snapshot of 1 account no longer in Dispatcharr: "
            "an account removed in Dispatcharr."
        )

    @pytest.mark.asyncio
    async def test_several_unnamed_accounts_are_counted_not_repeated(self, tmp_path):
        engine = _engine(tmp_path / "unnamed.db")
        session = sessionmaker(bind=engine)()
        _seed_account(session, 1, name="Alpha TV")
        _seed_account(session, 4, name=None)
        _seed_account(session, 5, name="")
        session.close()
        try:
            result = await _run(engine, AsyncMock(return_value=[{"id": 1}]))
        finally:
            engine.dispose()

        assert result.message.endswith(
            "Removed 2 M3U snapshots of 2 accounts no longer in Dispatcharr: "
            "2 accounts removed in Dispatcharr."
        )

    @pytest.mark.asyncio
    async def test_nothing_to_remove_adds_nothing_to_the_message(self, engine):
        result = await _run(engine, AsyncMock(return_value=[{"id": 1}, {"id": 2}, {"id": 3}]))

        assert "Dispatcharr" not in result.message
        assert result.details["deleted"]["m3u_deleted_account_snapshots"] == 0
        assert result.details["m3u_deleted_accounts"] == {"removed": [], "not_checked": None}


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://dispatcharr.test/api/m3u/accounts/")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(status, request=request),
    )


class TestFailsSafe:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("fetch", "reason"),
        [
            (AsyncMock(side_effect=httpx.ConnectError("refused")),
             "Dispatcharr's account list could not be fetched"),
            (AsyncMock(side_effect=_http_error(502)),
             "Dispatcharr's account list could not be fetched"),
            (AsyncMock(side_effect=ValueError("Expecting value")),
             "Dispatcharr's account list could not be fetched"),
            (AsyncMock(return_value=[]),
             "Dispatcharr returned an empty account list"),
            (AsyncMock(return_value={"count": 3, "next": "?page=2", "results": [{"id": 1}]}),
             "Dispatcharr's account list was not a complete list"),
            (AsyncMock(return_value=None),
             "Dispatcharr's account list was not a complete list"),
            (AsyncMock(return_value=[{"id": 1}, {"name": "no id"}]),
             "an entry in Dispatcharr's account list has no account id"),
            (AsyncMock(return_value=[{"id": 1}, {"id": "2"}]),
             "an entry in Dispatcharr's account list has no account id"),
            (AsyncMock(return_value=[{"id": 1}, {"id": True}]),
             "an entry in Dispatcharr's account list has no account id"),
            (AsyncMock(return_value=[{"id": 1}, "2"]),
             "an entry in Dispatcharr's account list has no account id"),
            (AsyncMock(return_value=[{"id": 77}, {"id": 78}]),
             "none of the 3 accounts ECM has M3U change data for is in "
             "Dispatcharr's account list"),
        ],
        ids=[
            "connect-error", "http-502", "bad-json", "empty", "paged-envelope",
            "null-body", "entry-without-id", "string-id", "bool-id", "non-dict-entry",
            "no-overlap",
        ],
    )
    async def test_an_incomplete_list_removes_nothing_and_says_why(self, engine, fetch, reason):
        _add_change_rows(engine, {2: 1, 3: 1})

        result = await _run(engine, fetch)

        assert _snapshot_accounts(engine) == {1: 1, 2: 2, 3: 1}
        assert _change_row_accounts(engine) == {2: 1, 3: 1}
        assert _marker_accounts(engine) == {1, 2, 3}
        assert result.details["deleted"]["m3u_deleted_account_snapshots"] == 0
        assert result.details["deleted"]["m3u_deleted_account_change_logs"] == 0
        assert result.details["m3u_deleted_accounts"] == {"removed": [], "not_checked": reason}
        assert result.message.endswith(
            "M3U snapshots and change-log rows of accounts deleted in Dispatcharr "
            f"were not checked: {reason}."
        )

    @pytest.mark.asyncio
    async def test_a_list_sharing_no_account_with_change_rows_alone_removes_nothing(
        self, tmp_path,
    ):
        """Change-log accounts count toward the overlap check too."""
        engine = _engine(tmp_path / "rows_only.db")
        _add_change_rows(engine, {8: 1, 9: 1})
        try:
            result = await _run(engine, AsyncMock(return_value=[{"id": 77}]))
            assert _change_row_accounts(engine) == {8: 1, 9: 1}
        finally:
            engine.dispose()
        assert result.details["m3u_deleted_accounts"]["not_checked"] == (
            "none of the 2 accounts ECM has M3U change data for is in "
            "Dispatcharr's account list"
        )

    @pytest.mark.asyncio
    async def test_an_unreachable_dispatcharr_is_not_a_cleanup_error(self, engine):
        result = await _run(engine, AsyncMock(side_effect=httpx.ConnectError("refused")))

        assert result.success is True
        assert result.failed_count == 0
        assert "errors" not in result.details

    @pytest.mark.asyncio
    async def test_no_snapshots_means_no_fetch(self, tmp_path):
        engine = _engine(tmp_path / "empty.db")
        fetch = AsyncMock(return_value=[{"id": 1}])
        try:
            result = await _run(engine, fetch)
        finally:
            engine.dispose()

        fetch.assert_not_awaited()
        assert result.details["m3u_deleted_accounts"] == {"removed": [], "not_checked": None}


@pytest.mark.asyncio
async def test_the_real_fetch_refuses_an_unconfigured_dispatcharr():
    from tasks.cleanup import _fetch_dispatcharr_m3u_accounts

    client = SimpleNamespace(
        settings=SimpleNamespace(is_configured=MagicMock(return_value=False)),
        get_m3u_accounts=AsyncMock(return_value=[{"id": 1}]),
    )
    with patch("dispatcharr_client.get_client", return_value=client), \
         pytest.raises(RuntimeError, match="not configured"):
        await _fetch_dispatcharr_m3u_accounts()
    client.get_m3u_accounts.assert_not_awaited()
