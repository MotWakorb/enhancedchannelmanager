"""Raw exception text stored BEFORE f88y3.14 never leaves through the API
(bead enhancedchannelmanager-f88y3.17).

WHAT WAS WRONG
--------------

f88y3.14 stopped new rows from storing raw exception text, but rows written
before it still hold it: ``TaskExecution.message`` / ``.error`` /
``details["errors"]``, the engine's ``error`` journal row (``description`` and
``after_value["error"]``), the "Task Error" notification (``message`` and
``metadata["error"]``) and ``ProfileConflictReview.retry_error``. The model
serializers returned them exactly as stored, so the task history, journal,
notifications and profile-conflict-review endpoints (and the UI and MCP tools
reading them) served a registered secret or a provider URL with credentials.
Task history and notifications age out after 30 days and the journal after
90, but ``retry_error`` has no retention at all.

WHAT THIS PINS
--------------

* Read side: legacy rows of each kind, seeded through the real database and
  read through the real endpoints, carry no registered secret, credential,
  or provider host in the response. Ordinary text is returned unchanged.
* Backups: the standard artifact's ``journal.db`` (the one cleartext copy a
  backup makes) carries none of it either.
* Migration: the one-time ``retry_error`` rewrite scrubs stored values, is
  idempotent, runs once, and defers when the table does not exist yet.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import database
from auth import RequireHumanAdminForOperatorDecision
from log_utils import register_sensitive_values
from models import (
    JournalEntry,
    Notification,
    ProfileConflictReview,
    TaskExecution,
    User,
)

REGISTERED = "Reg1steredSecret-f88y317-7c1d"
CREDENTIAL_URL = (
    "http://uf88y317:pf88y317pw@prov-f88y317.invalid:8080/live/"
    "xcf88y317user/xcf88y317pass/42.ts?password=qf88y317pw"
)
# Every token below must be absent from every served or exported byte.
SECRETS = (
    REGISTERED,
    "pf88y317pw",
    "uf88y317",
    "xcf88y317user",
    "xcf88y317pass",
    "qf88y317pw",
    "prov-f88y317.invalid",
)
RAW = f"Client error 401 for {CREDENTIAL_URL}: token {REGISTERED} rejected"
SAFE_MESSAGE = "Refreshed 3 of 4 M3U accounts"


@pytest.fixture(autouse=True)
def _registered_secret():
    # conftest's autouse fixture restores the registry after the test.
    register_sensitive_values(REGISTERED)


def _assert_clean(payload) -> None:
    serialized = payload if isinstance(payload, str) else json.dumps(payload)
    leaked = [secret for secret in SECRETS if secret in serialized]
    assert leaked == [], f"leaked {leaked} in {serialized[:600]}"


def _seed_task_execution(session) -> TaskExecution:
    row = TaskExecution(
        task_id="m3u_refresh",
        started_at=datetime(2026, 11, 1, 9, 0, 0),
        completed_at=datetime(2026, 11, 1, 9, 0, 5),
        status="failed",
        success=False,
        message=f"M3U refresh failed: {RAW}",
        error=RAW,
        details=json.dumps({
            "refreshed": ["Provider A"],
            "errors": [f"Provider B: {RAW}", {"account_id": 2, "error": RAW}],
            "rollup_outcomes": {"daily": {"error": RAW, "rows": 3}},
        }),
        triggered_by="scheduled",
    )
    session.add(row)
    session.commit()
    return row


def _seed_journal(session) -> JournalEntry:
    row = JournalEntry(
        timestamp=datetime(2026, 11, 1, 9, 0, 6),
        category="task",
        action_type="error",
        entity_id=1,
        entity_name="M3U Refresh",
        description=f"Error in M3U Refresh: {RAW}",
        after_value=json.dumps({
            "task_id": "m3u_refresh", "error": RAW, "triggered_by": "scheduled",
        }),
        user_initiated=False,
    )
    session.add(row)
    session.commit()
    return row


def _seed_notification(session) -> Notification:
    row = Notification(
        type="error",
        title="Task Error: M3U Refresh",
        message=f"Task failed with exception: {RAW}",
        source="task",
        source_id="m3u_refresh",
        extra_data=json.dumps({"source_id": 7, "error": RAW}),
        created_at=datetime(2026, 11, 1, 9, 0, 7),
    )
    session.add(row)
    session.commit()
    return row


def _seed_review(
    session,
    retry_error: str | None = f"account 1: {RAW}",
    fingerprint: str = "f88y317-legacy",
) -> ProfileConflictReview:
    evidence = {
        "fingerprint_version": 1,
        "target": {"effective_group_id": 665, "name": "NBA"},
        "choices": [],
    }
    row = ProfileConflictReview(
        fingerprint=fingerprint,
        fingerprint_version=1,
        effective_group_id=665,
        status="accepted",
        accepted_choice_key="a",
        accepted_profile_ids="[6]",
        evidence=json.dumps(evidence),
        created_at=1,
        last_seen_at=1,
        resolved_at=1,
        retry_error=retry_error,
    )
    session.add(row)
    session.commit()
    return row


@pytest.fixture
def _human_admin():
    from main import app

    admin = User(
        id=42, username="f88y317-admin", is_admin=True, is_active=True,
        auth_provider="local",
    )
    app.dependency_overrides[RequireHumanAdminForOperatorDecision.dependency] = (
        lambda: admin
    )
    yield
    app.dependency_overrides.pop(RequireHumanAdminForOperatorDecision.dependency, None)


# ---------------------------------------------------------------------------
# Read side, through the real endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/tasks/history/all", "/api/tasks/m3u_refresh/history"])
async def test_task_history_never_serves_legacy_exception_text(
    async_client, test_session, path,
):
    _seed_task_execution(test_session)

    response = await async_client.get(path)

    assert response.status_code == 200, response.text
    history = response.json()["history"]
    assert len(history) == 1
    _assert_clean(response.text)
    # The scrubbed text keeps what the operator needs: the failure itself.
    assert history[0]["message"].startswith("M3U refresh failed:")
    assert "Provider B:" in history[0]["details"]["errors"][0]
    assert history[0]["details"]["refreshed"] == ["Provider A"]
    assert history[0]["details"]["rollup_outcomes"]["daily"]["rows"] == 3


@pytest.mark.asyncio
async def test_journal_never_serves_legacy_exception_text(async_client, test_session):
    _seed_journal(test_session)

    response = await async_client.get("/api/journal")

    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert len(results) == 1
    _assert_clean(response.text)
    assert results[0]["description"].startswith("Error in M3U Refresh:")
    assert results[0]["after_value"]["task_id"] == "m3u_refresh"


@pytest.mark.asyncio
async def test_notifications_never_serve_legacy_exception_text(async_client, test_session):
    _seed_notification(test_session)

    response = await async_client.get("/api/notifications")

    assert response.status_code == 200, response.text
    notifications = response.json()["notifications"]
    assert len(notifications) == 1
    _assert_clean(response.text)
    assert notifications[0]["message"].startswith("Task failed with exception:")
    assert notifications[0]["metadata"]["source_id"] == 7


@pytest.mark.asyncio
async def test_single_notification_update_never_serves_legacy_exception_text(
    async_client, test_session,
):
    row = _seed_notification(test_session)

    response = await async_client.patch(f"/api/notifications/{row.id}?read=true")

    assert response.status_code == 200, response.text
    _assert_clean(response.text)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_human_admin")
async def test_profile_conflict_reviews_never_serve_legacy_retry_error(
    async_client, test_session,
):
    _seed_review(test_session)

    response = await async_client.get("/api/profile-conflict-reviews?status=accepted")

    assert response.status_code == 200, response.text
    reviews = response.json()["reviews"]
    assert len(reviews) == 1
    _assert_clean(response.text)
    assert reviews[0]["retry_error"].startswith("account 1:")


@pytest.mark.asyncio
async def test_ordinary_stored_text_is_served_unchanged(async_client, test_session):
    """The scrub is a no-op on text that carries nothing sensitive."""
    test_session.add(TaskExecution(
        task_id="m3u_refresh", started_at=datetime(2026, 11, 2), status="completed",
        success=True, message=SAFE_MESSAGE, error=None,
        details=json.dumps({"refreshed": ["A"], "errors": ["Provider D: timed out"]}),
    ))
    test_session.add(JournalEntry(
        category="channel", action_type="update", entity_name="ESPN",
        description="Renamed channel 'ESPN HD' to 'ESPN'",
    ))
    test_session.add(Notification(type="info", message=SAFE_MESSAGE))
    test_session.commit()

    history = (await async_client.get("/api/tasks/history/all")).json()["history"]
    journal = (await async_client.get("/api/journal")).json()["results"]
    notes = (await async_client.get("/api/notifications")).json()["notifications"]

    assert history[0]["message"] == SAFE_MESSAGE
    assert history[0]["details"]["errors"] == ["Provider D: timed out"]
    assert journal[0]["description"] == "Renamed channel 'ESPN HD' to 'ESPN'"
    assert notes[0]["message"] == SAFE_MESSAGE


def test_read_scrub_is_idempotent():
    from models import scrub_execution_error_text

    once = scrub_execution_error_text(RAW)
    assert scrub_execution_error_text(once) == once
    _assert_clean(once)


# ---------------------------------------------------------------------------
# Backups: the standard artifact's journal.db copy
# ---------------------------------------------------------------------------


def _file_engine(db_file: Path):
    return create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def test_standard_backup_journal_db_carries_no_legacy_exception_text(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from routers.backup import _scrub_journal_db_to_temp

    db_file = tmp_path / "journal.db"
    engine = _file_engine(db_file)
    database.Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        _seed_task_execution(session)
        _seed_journal(session)
        _seed_notification(session)
        _seed_review(session)
    finally:
        session.close()
        engine.dispose()
    assert REGISTERED.encode() in db_file.read_bytes()  # the seed really landed

    scrubbed = _scrub_journal_db_to_temp(db_file)
    try:
        raw = scrubbed.read_bytes()
    finally:
        scrubbed.unlink()

    leaked = [secret for secret in SECRETS if secret.encode() in raw]
    assert leaked == []


# ---------------------------------------------------------------------------
# One-time retry_error migration
# ---------------------------------------------------------------------------


def _retry_errors(db_file: Path) -> list:
    with sqlite3.connect(db_file) as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT retry_error FROM profile_conflict_reviews ORDER BY id"
            )
        ]


def _seed_migration_db(db_file: Path):
    from sqlalchemy.orm import sessionmaker

    engine = _file_engine(db_file)
    ProfileConflictReview.__table__.create(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        _seed_review(session)
        _seed_review(
            session,
            retry_error="account 2: ValueError (see the server log for details)",
            fingerprint="f88y317-safe",
        )
        _seed_review(session, retry_error=None, fingerprint="f88y317-none")
    finally:
        session.close()
    return engine


def test_retry_error_migration_scrubs_stored_values(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _seed_migration_db(db_file)
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_retry_error(conn)
    finally:
        engine.dispose()

    legacy, safe, none_value = _retry_errors(db_file)
    _assert_clean(legacy)
    assert legacy.startswith("account 1:")
    assert safe == "account 2: ValueError (see the server log for details)"
    assert none_value is None


def test_retry_error_migration_is_idempotent_and_runs_once(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _seed_migration_db(db_file)
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_retry_error(conn)
        first = _retry_errors(db_file)
        with engine.connect() as conn:
            database._migrate_scrub_legacy_retry_error(conn)
        assert _retry_errors(db_file) == first

        # The marker makes later startups skip the pass: a raw value written
        # after it ran (which f88y3.14 makes impossible) is not touched again.
        with engine.connect() as conn:
            conn.execute(text(
                "UPDATE profile_conflict_reviews SET retry_error=:v WHERE id=1"
            ), {"v": RAW})
            conn.commit()
            database._migrate_scrub_legacy_retry_error(conn)
        assert _retry_errors(db_file)[0] == RAW
        with engine.connect() as conn:
            markers = conn.execute(text(
                "SELECT COUNT(*) FROM ecm_oneshot_migrations WHERE name=:n"
            ), {"n": database._SCRUB_LEGACY_RETRY_ERROR_MARKER}).scalar()
        assert markers == 1
    finally:
        engine.dispose()


def test_retry_error_migration_defers_without_the_table(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _file_engine(db_file)
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_retry_error(conn)
            marker_table = conn.execute(text(
                "SELECT name FROM sqlite_master WHERE name='ecm_oneshot_migrations'"
            )).fetchone()
            applied = (
                conn.execute(text("SELECT COUNT(*) FROM ecm_oneshot_migrations")).scalar()
                if marker_table else 0
            )
        assert applied == 0
    finally:
        engine.dispose()


def test_run_migrations_wires_the_retry_error_scrub(tmp_path):
    """The startup path, not only the helper: ``_run_migrations`` on a real
    database with a legacy row leaves it scrubbed."""
    db_file = tmp_path / "journal.db"
    engine = _file_engine(db_file)
    database.Base.metadata.create_all(bind=engine)
    from sqlalchemy.orm import sessionmaker

    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        _seed_review(session)
    finally:
        session.close()
    try:
        database._run_migrations(engine)
    finally:
        engine.dispose()

    (legacy,) = _retry_errors(db_file)
    _assert_clean(legacy)
