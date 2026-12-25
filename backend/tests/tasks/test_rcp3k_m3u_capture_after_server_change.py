"""The M3U change capture after a Dispatcharr URL change (bead
enhancedchannelmanager-rcp3k).

The real ``capture_m3u_changes``, ``M3UChangeDetector`` and
``mark_dispatcharr_server_changed`` run against the test database; only
Dispatcharr and the journal writer are faked.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from m3u_change_detector import M3UChangeDetector
from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot, mark_dispatcharr_server_changed

ACCOUNT_ID = 21
T1 = "2026-12-20T10:00:00Z"
T2 = "2026-12-24T10:00:00Z"
GROUPS = [{"id": 1, "name": "Sports"}, {"id": 2, "name": "News"}]
ROWS = (
    [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]
    + [{"channel_group": 2, "name": f"News {i}"} for i in range(3)]
)
CAPTURED_GROUPS = [
    {"name": "Sports", "stream_count": 4, "enabled": True},
    {"name": "News", "stream_count": 3, "enabled": True},
]
CAPTURED_NAMES = {
    "Sports": [f"Sports {i}" for i in range(4)],
    "News": [f"News {i}" for i in range(3)],
}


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


def _captured_on_the_old_url(session_factory, name):
    """The account's last capture before the URL change, then the change."""
    db = session_factory()
    try:
        M3UChangeDetector(db).create_snapshot(
            ACCOUNT_ID, CAPTURED_GROUPS, 7, dispatcharr_updated_at=T1,
            stream_names_by_group=CAPTURED_NAMES, account_name=name,
        )
        db.add(M3UChangeLog(
            m3u_account_id=ACCOUNT_ID, change_type="group_added",
            group_name="Sports", count=4,
        ))
        db.commit()
        mark_dispatcharr_server_changed(db)
        db.commit()
    finally:
        db.close()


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
async def test_the_same_account_keeps_its_history_and_logs_no_flood(session_factory):
    _captured_on_the_old_url(session_factory, "Alpha TV")
    log_entry = MagicMock()

    result = await _capture(session_factory, log_entry)

    assert result is None  # same listing: nothing changed
    assert len(_rows(session_factory, M3UChangeLog)) == 1  # the old row, kept
    assert len(_rows(session_factory, M3USnapshot)) == 2
    [marker] = _rows(session_factory, M3UAccountBaseline)
    assert marker.server_changed_at is None
    log_entry.assert_not_called()


@pytest.mark.asyncio
async def test_an_unconfirmed_account_is_stored_quietly_with_one_journal_line(
    session_factory,
):
    _captured_on_the_old_url(session_factory, None)
    log_entry = MagicMock()

    result = await _capture(session_factory, log_entry)

    assert result is None
    assert len(_rows(session_factory, M3UChangeLog)) == 1
    log_entry.assert_called_once()
    assert log_entry.call_args.kwargs["description"] == (
        "Re-established the M3U change baseline for 'Alpha TV': the "
        "Dispatcharr URL changed and ECM could not confirm this is the account "
        "it captured before, so this listing of 2 groups and 7 streams was "
        "stored without logging it as added"
    )
