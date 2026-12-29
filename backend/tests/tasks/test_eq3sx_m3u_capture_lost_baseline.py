"""The M3U change capture re-establishes a lost baseline without flooding
M3U Changes, and says so once in the journal (bead
enhancedchannelmanager-eq3sx).

The real ``capture_m3u_changes`` and ``M3UChangeDetector`` run against the
test database; only Dispatcharr and the journal writer are faked.
"""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot

ACCOUNT_ID = 21
T2 = "2026-12-24T10:00:00Z"
GROUPS = [{"id": 1, "name": "Sports"}, {"id": 2, "name": "News"}]
ROWS = (
    [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]
    + [{"channel_group": 2, "name": f"News {i}"} for i in range(3)]
)


def _client():
    account = {
        "id": ACCOUNT_ID,
        "name": "Alpha TV",
        "is_active": True,
        "updated_at": T2,
        "status": "success",
        "channel_groups": [
            {"channel_group": 1, "enabled": True},
            {"channel_group": 2, "enabled": True},
        ],
    }
    client = MagicMock()
    client.get_m3u_account = AsyncMock(side_effect=lambda _id: dict(account))
    client.get_channel_groups = AsyncMock(return_value=GROUPS)

    async def get_streams(page=1, page_size=500, **_kwargs):
        await asyncio.sleep(0)
        start = (page - 1) * page_size
        return {"count": len(ROWS), "results": ROWS[start:start + page_size]}

    client.get_streams = AsyncMock(side_effect=get_streams)
    return client


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


async def _capture(session_factory, log_entry):
    import tasks.m3u_refresh as refresh_module
    from tasks.m3u_refresh import capture_m3u_changes

    with patch.object(refresh_module, "get_client", return_value=_client()), \
         patch("database.get_session", side_effect=session_factory), \
         patch("journal.log_entry", log_entry):
        return await capture_m3u_changes(
            ACCOUNT_ID, "Alpha TV", dispatcharr_updated_at=T2,
        )


def _rows(session_factory, model):
    db = session_factory()
    try:
        return db.query(model).filter(model.m3u_account_id == ACCOUNT_ID).all()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_a_new_provider_logs_its_first_listing_and_writes_no_journal_line(
    session_factory,
):
    log_entry = MagicMock()

    result = await _capture(session_factory, log_entry)

    assert sorted(g["group_name"] for g in result["groups_added"]) == ["News", "Sports"]
    assert {r.change_type for r in _rows(session_factory, M3UChangeLog)} == {
        "group_added", "streams_added",
    }
    [marker] = _rows(session_factory, M3UAccountBaseline)
    assert marker.account_name == "Alpha TV"
    log_entry.assert_not_called()


@pytest.mark.asyncio
async def test_a_lost_baseline_is_stored_quietly_with_one_journal_line(session_factory):
    db = session_factory()
    db.add(M3UAccountBaseline(
        m3u_account_id=ACCOUNT_ID,
        first_captured_at=datetime.utcnow() - timedelta(days=120),
        account_name="Alpha TV",
    ))
    db.commit()
    db.close()
    log_entry = MagicMock()

    result = await _capture(session_factory, log_entry)

    assert result is None
    assert _rows(session_factory, M3UChangeLog) == []
    [snapshot] = _rows(session_factory, M3USnapshot)
    assert snapshot.dispatcharr_updated_at == T2
    log_entry.assert_called_once()
    kwargs = log_entry.call_args.kwargs
    assert kwargs["category"] == "m3u"
    assert kwargs["entity_id"] == ACCOUNT_ID
    assert kwargs["entity_name"] == "Alpha TV"
    assert kwargs["user_initiated"] is False
    assert kwargs["description"] == (
        "Re-established the M3U change baseline for 'Alpha TV': ECM had no "
        "earlier listing to compare with, so this listing of 2 groups and "
        "7 streams was stored without logging it as added"
    )


@pytest.mark.asyncio
async def test_a_failed_journal_write_does_not_fail_the_capture(session_factory):
    db = session_factory()
    db.add(M3UAccountBaseline(
        m3u_account_id=ACCOUNT_ID, first_captured_at=datetime.utcnow(), account_name="Alpha TV",
    ))
    db.commit()
    db.close()

    result = await _capture(session_factory, MagicMock(side_effect=RuntimeError("disk I/O error")))

    assert result is None
    assert len(_rows(session_factory, M3USnapshot)) == 1
