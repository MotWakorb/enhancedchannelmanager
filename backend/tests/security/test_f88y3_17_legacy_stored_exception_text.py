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

    from routers.backup import _scrub_journal_db_to_temp, _unlink_sqlite_files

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
        _unlink_sqlite_files(scrubbed)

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


# ---------------------------------------------------------------------------
# Security review SEC-9 follow-ups
# ---------------------------------------------------------------------------


class _MarkerAlwaysAbsent:
    """A connection whose one-shot marker lookup always finds nothing: two
    startups that both passed the check before either wrote the marker."""

    def __init__(self, conn):
        self._conn = conn
        self.commits = 0

    def execute(self, statement, *args, **kwargs):
        if str(statement).startswith("SELECT 1 FROM ecm_oneshot_migrations"):
            return self._conn.execute(text("SELECT 1 WHERE 0"))
        return self._conn.execute(statement, *args, **kwargs)

    def commit(self):
        self.commits += 1
        return self._conn.commit()


def _seed_journal_file_db(db_file: Path, rows: list[dict]):
    from sqlalchemy.orm import sessionmaker

    engine = _file_engine(db_file)
    JournalEntry.__table__.create(bind=engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        for row in rows:
            session.add(JournalEntry(
                timestamp=datetime(2026, 10, 1), user_initiated=False, **row,
            ))
        session.commit()
    finally:
        session.close()
    return engine


ORACLE_URL = "http://alice:s3cr3tPW@prov.invalid/get.php"


def _oracle_recovers(session_factory, monkeypatch) -> str:
    """The reviewer's probe (sec9-probes/probe_oracle.py): extend a known
    prefix one character at a time while ``search`` still matches."""
    import string

    import journal

    monkeypatch.setattr(journal, "get_session", session_factory)
    known = "http://alice:"
    alphabet = string.ascii_letters + string.digits + "@._-%"
    while True:
        for ch in alphabet:
            if journal.get_entries(page=1, page_size=1, search=known + ch)["count"]:
                known += ch
                break
        else:
            return known
        if known.endswith("@") or len(known) > 60:
            return known


def test_s9_1_search_oracle_recovers_nothing_after_the_rewrite(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    db_file = tmp_path / "journal.db"
    engine = _seed_journal_file_db(db_file, [{
        "category": "task", "action_type": "error", "entity_name": "M3U Refresh",
        "description": f"Error in M3U Refresh: Refresh failed: {ORACLE_URL}",
        "after_value": json.dumps({"error": ORACLE_URL}),
    }])
    try:
        factory = sessionmaker(bind=engine)
        # The probe works on the unrewritten row: that is the finding.
        assert "s3cr3t" in _oracle_recovers(factory, monkeypatch)

        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(conn)

        import journal

        assert _oracle_recovers(factory, monkeypatch) == "http://alice:"
        for probe in ("alice", "s3cr3tPW", "prov.invalid"):
            assert journal.get_entries(page=1, page_size=5, search=probe)["count"] == 0
        with sqlite3.connect(db_file) as raw:
            stored = raw.execute(
                "SELECT description, after_value FROM journal_entries"
            ).fetchone()
        assert "s3cr3t" not in "".join(stored)
    finally:
        engine.dispose()


def test_s9_1_oracle_recovers_nothing_from_an_ordinary_row_after_the_rewrite(
    tmp_path, monkeypatch,
):
    """An ordinary (non-task) row takes the credential-only rewrite, which
    still removes the userinfo the oracle extracts."""
    from sqlalchemy.orm import sessionmaker

    db_file = tmp_path / "journal.db"
    engine = _seed_journal_file_db(db_file, [{
        "category": "m3u", "action_type": "update", "entity_name": "Main",
        "description": f"Updated M3U account 'Main': server_url {ORACLE_URL}",
    }])
    try:
        factory = sessionmaker(bind=engine)
        assert "s3cr3t" in _oracle_recovers(factory, monkeypatch)

        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(conn)

        import journal

        assert _oracle_recovers(factory, monkeypatch) == "http://alice:"
        for probe in ("alice", "s3cr3tPW"):
            assert journal.get_entries(page=1, page_size=5, search=probe)["count"] == 0
        with sqlite3.connect(db_file) as raw:
            (stored,) = raw.execute("SELECT description FROM journal_entries").fetchone()
        assert "alice" not in stored and "s3cr3t" not in stored
        # Credential-only: the host and path of the URL are kept.
        assert "prov.invalid/get.php" in stored
    finally:
        engine.dispose()


def test_s9_1_rewrite_keeps_clean_urls_and_length_of_ordinary_rows(tmp_path):
    long_description = "Bulk rename: " + ", ".join(f"Channel {i}" for i in range(800))
    assert len(long_description) > 4000
    db_file = tmp_path / "journal.db"
    engine = _seed_journal_file_db(db_file, [
        {"category": "channel", "action_type": "create", "entity_name": "ESPN",
         "description": CLEAN_LOGO},
        {"category": "settings", "action_type": "update", "entity_name": "Settings",
         "description": "Settings updated: dispatcharr_url=http://192.168.1.10:9191"},
        {"category": "channel", "action_type": "update", "entity_name": "Bulk",
         "description": long_description},
        {"category": "channel", "action_type": "create", "entity_name": "X",
         "description": TOKEN_LOGO},
        # Exception-derived rows still take the full scrub in storage.
        {"category": "task", "action_type": "error", "entity_name": "T",
         "description": f"Error in T: {CLEAN_LOGO}"},
        {"category": "backup_outbound", "action_type": "cloud_upload_failed",
         "entity_name": "Offsite", "description": "Upload failed: http://cdn.example.com/up"},
    ])
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(conn)
    finally:
        engine.dispose()
    with sqlite3.connect(db_file) as raw:
        stored = dict(raw.execute("SELECT entity_name, description FROM journal_entries"))

    assert stored["ESPN"] == CLEAN_LOGO
    assert stored["Settings"] == "Settings updated: dispatcharr_url=http://192.168.1.10:9191"
    assert stored["Bulk"] == long_description
    assert "http://provider.tv:8080/images/x.png?token=" in stored["X"]
    assert "tokf88y317secret" not in stored["X"]
    assert "cdn.example.com" not in stored["T"]
    assert "cdn.example.com" not in stored["Offsite"]


def test_s9_1_journal_rewrite_is_batched_and_idempotent(tmp_path):
    db_file = tmp_path / "journal.db"
    rows = [
        {
            "category": "task", "action_type": "error", "entity_name": f"T{i}",
            "description": f"Error in T{i}: {RAW}",
            "after_value": json.dumps({"task_id": f"t{i}", "error": RAW}),
            "before_value": json.dumps({"errors": [RAW]}),
        }
        for i in range(5)
    ]
    rows.append({
        "category": "channel", "action_type": "update", "entity_name": "ESPN",
        "description": "Renamed channel 'ESPN HD' to 'ESPN'",
        "after_value": json.dumps({"name": "ESPN"}),
    })
    engine = _seed_journal_file_db(db_file, rows)
    try:
        with engine.connect() as conn:
            counted = _MarkerAlwaysAbsent(conn)
            database._migrate_scrub_legacy_journal_entries(counted, batch_size=2)
        # Six rows in batches of two: three batch commits, then the marker's.
        assert counted.commits == 4

        with sqlite3.connect(db_file) as raw:
            first = raw.execute(
                "SELECT description, before_value, after_value FROM journal_entries ORDER BY id"
            ).fetchall()
        for row in first[:5]:
            _assert_clean("".join(value or "" for value in row))
            assert row[0].startswith("Error in T")
            assert json.loads(row[2])["task_id"].startswith("t")
        assert first[5] == (
            "Renamed channel 'ESPN HD' to 'ESPN'", None, json.dumps({"name": "ESPN"}),
        )

        # A concurrent startup that also passed the marker check re-runs the
        # pass: it changes nothing and its marker insert does not abort (S9-4).
        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(
                _MarkerAlwaysAbsent(conn), batch_size=2,
            )
        with sqlite3.connect(db_file) as raw:
            again = raw.execute(
                "SELECT description, before_value, after_value FROM journal_entries ORDER BY id"
            ).fetchall()
            markers = raw.execute(
                "SELECT COUNT(*) FROM ecm_oneshot_migrations WHERE name=?",
                (database._SCRUB_LEGACY_JOURNAL_MARKER,),
            ).fetchone()[0]
        assert again == first
        assert markers == 1
    finally:
        engine.dispose()


def test_s9_4_retry_error_marker_insert_tolerates_a_concurrent_startup(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _seed_migration_db(db_file)
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_retry_error(_MarkerAlwaysAbsent(conn))
            database._migrate_scrub_legacy_retry_error(_MarkerAlwaysAbsent(conn))
    finally:
        engine.dispose()
    _assert_clean(_retry_errors(db_file)[0])


def test_run_migrations_wires_the_journal_rewrite(tmp_path):
    db_file = tmp_path / "journal.db"
    engine = _file_engine(db_file)
    database.Base.metadata.create_all(bind=engine)
    from sqlalchemy.orm import sessionmaker

    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        _seed_journal(session)
    finally:
        session.close()
    try:
        database._run_migrations(engine)
    finally:
        engine.dispose()
    with sqlite3.connect(db_file) as raw:
        stored = raw.execute("SELECT description, after_value FROM journal_entries").fetchone()
    _assert_clean("".join(stored))


@pytest.mark.asyncio
async def test_s9_1_search_escapes_like_wildcards(async_client, test_session):
    for description in ("Done 100% of the run", "plain text", "snake_case_name"):
        test_session.add(JournalEntry(
            category="channel", action_type="update", entity_name="X",
            description=description,
        ))
    test_session.commit()

    async def count(term):
        response = await async_client.get("/api/journal", params={"search": term})
        assert response.status_code == 200, response.text
        return response.json()["count"]

    assert await count("%") == 1
    assert await count("_") == 1
    assert await count("100%") == 1
    assert await count("p%n") == 0
    assert await count("pl_in") == 0
    assert await count("plain") == 1


@pytest.mark.asyncio
async def test_s9_2_restore_report_and_upload_details_are_scrubbed(async_client, test_session):
    test_session.add(TaskExecution(
        task_id="dbas_restore", started_at=datetime(2026, 11, 3), status="failed",
        success=False, message="Restore finished with failures", error=None,
        details=json.dumps({
            "is_dry_run": False,
            "outcome": "partial",
            "restore_report": {
                "categories": [{
                    "category": "m3u_accounts",
                    "failure_details": [{"key": "acct-1", "message": RAW}],
                }],
            },
        }),
    ))
    test_session.add(TaskExecution(
        task_id="dbas_backup", started_at=datetime(2026, 11, 4), status="completed_with_warnings",
        success=True, message="Built DBAS backup", error=None,
        details=json.dumps({
            "upload": {
                "run_result": "partial", "succeeded": 0, "failed": 1,
                "results": [{"target": "Offsite", "ok": False, "reason": RAW}],
            },
        }),
    ))
    test_session.commit()

    response = await async_client.get("/api/tasks/history/all")

    assert response.status_code == 200, response.text
    _assert_clean(response.text)
    by_task = {row["task_id"]: row for row in response.json()["history"]}
    report = by_task["dbas_restore"]["details"]["restore_report"]
    assert report["categories"][0]["category"] == "m3u_accounts"
    assert report["categories"][0]["failure_details"][0]["key"] == "acct-1"
    upload = by_task["dbas_backup"]["details"]["upload"]
    assert upload["results"][0]["target"] == "Offsite"
    assert upload["failed"] == 1


CLEAN_LOGO = "Created logo 'ESPN' from https://cdn.example.com/logos/espn.png"
TOKEN_LOGO = "Created logo 'X' from http://provider.tv:8080/images/x.png?token=tokf88y317secret"


@pytest.mark.asyncio
async def test_s9_3_journal_policy_split(async_client, test_session):
    test_session.add(JournalEntry(
        timestamp=datetime(2026, 11, 1, 1), category="channel", action_type="create",
        entity_name="ESPN", description=CLEAN_LOGO,
    ))
    test_session.add(JournalEntry(
        timestamp=datetime(2026, 11, 1, 2), category="channel", action_type="create",
        entity_name="X", description=TOKEN_LOGO,
    ))
    test_session.add(JournalEntry(
        timestamp=datetime(2026, 11, 1, 3), category="channel", action_type="update",
        entity_name="Y", description=f"Logo '{REGISTERED} Network' created; host 192.168.1.50",
    ))
    # Exception-derived: full scrub, even of a clean URL.
    test_session.add(JournalEntry(
        timestamp=datetime(2026, 11, 1, 4), category="task", action_type="error",
        entity_name="Logo task", description=f"Error in Logo task: {CLEAN_LOGO}",
    ))
    test_session.add(JournalEntry(
        timestamp=datetime(2026, 11, 1, 5), category="backup_outbound",
        action_type="cloud_upload_failed", entity_name="Offsite",
        description="Upload to Offsite failed: http://cdn.example.com/up",
    ))
    test_session.commit()

    response = await async_client.get("/api/journal")
    assert response.status_code == 200, response.text
    by_entity = {row["entity_name"]: row["description"] for row in response.json()["results"]}

    assert by_entity["ESPN"] == CLEAN_LOGO
    assert "http://provider.tv:8080/images/x.png?token=" in by_entity["X"]
    assert "tokf88y317secret" not in by_entity["X"]
    assert REGISTERED not in by_entity["Y"]
    assert "192.168.1.50" in by_entity["Y"]
    assert "cdn.example.com" not in by_entity["Logo task"]
    assert "[URL omitted]" in by_entity["Logo task"]
    assert "cdn.example.com" not in by_entity["Offsite"]


@pytest.mark.asyncio
async def test_s9_3_notification_policy_split(async_client, test_session):
    test_session.add(Notification(
        type="info", source="system", message=CLEAN_LOGO,
        created_at=datetime(2026, 11, 1, 1),
    ))
    test_session.add(Notification(
        type="info", source="system", message=TOKEN_LOGO,
        created_at=datetime(2026, 11, 1, 2),
    ))
    test_session.add(Notification(
        type="error", source="task", message=f"Task failed with exception: {CLEAN_LOGO}",
        created_at=datetime(2026, 11, 1, 3),
    ))
    test_session.commit()

    response = await async_client.get("/api/notifications")
    assert response.status_code == 200, response.text
    messages = [row["message"] for row in response.json()["notifications"]]

    task_error, token, clean = messages
    assert clean == CLEAN_LOGO
    assert "http://provider.tv:8080/images/x.png?token=" in token
    assert "tokf88y317secret" not in token
    assert "cdn.example.com" not in task_error


@pytest.mark.asyncio
async def test_s9_5_probe_history_is_scrubbed(async_client):
    from unittest.mock import AsyncMock, patch

    from stream_prober import StreamProber

    prober = StreamProber(client=AsyncMock())
    prober._probe_history = [{
        "timestamp": "2026-11-01T00:00:00Z",
        "status": "failed",
        "error": RAW,
        "failed_streams": [{"id": 7, "name": "ESPN", "error": RAW}],
        "success_streams": [{"id": 8, "name": "CNN"}],
    }]

    _assert_clean(prober.get_probe_history())
    assert prober._probe_history[0]["error"] == RAW  # the stored copy is not mutated

    with patch("routers.stream_stats.ensure_prober", return_value=prober):
        response = await async_client.get("/api/stream-stats/probe/history")

    assert response.status_code == 200, response.text
    _assert_clean(response.text)
    history = response.json()
    assert history[0]["failed_streams"][0]["name"] == "ESPN"
    assert history[0]["success_streams"] == [{"id": 8, "name": "CNN"}]


# ---------------------------------------------------------------------------
# Confirmation review: S9-8 (write-time scrub), S9-10 (task_* notifications)
# ---------------------------------------------------------------------------


def _extract(journal_module, prefix: str, stop: str, limit: int = 12) -> str:
    """sec9-probes/probe_oracle2.py's extractor: extend ``prefix`` while the
    escaped literal search still matches."""
    import string

    alphabet = string.ascii_letters + string.digits + "@._-/"
    known = prefix
    for _ in range(limit):
        for ch in alphabet:
            if journal_module.get_entries(page=1, page_size=1, search=known + ch)["count"]:
                known += ch
                break
        else:
            break
        if known.endswith(stop):
            break
    return known


def test_s9_8_probe_oracle2_recovers_nothing_from_legacy_or_new_rows(monkeypatch):
    """probe_oracle2.py as a test: after the rewrite, legacy rows (credential
    query, scheme-less Xtream Codes path, task error) and a NEW ordinary row
    written through ``journal.log_entry`` yield nothing to the oracle."""
    from sqlalchemy.orm import sessionmaker

    import journal

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    JournalEntry.__table__.create(bind=engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    for name, category, action, description in (
        ("L1", "channel", "create", "Created logo 'A' from http://cdn.invalid/x.png?token=tok1ABC"),
        ("L2", "m3u", "update", "Imported from h:8080/series/acctusr/sEcReT77/9.mkv"),
        ("L3", "task", "error", "Error in M3U Refresh: http://alice:s3cr3tPW@prov.invalid/get.php"),
    ):
        session.add(JournalEntry(
            timestamp=datetime.utcnow(), category=category, action_type=action,
            entity_name=name, description=description, user_initiated=False,
        ))
    session.commit()
    session.close()
    try:
        with engine.connect() as conn:
            database._migrate_scrub_legacy_journal_entries(conn)
        monkeypatch.setattr(journal, "get_session", factory)

        # Written AFTER the rewrite, through the real writer.
        assert journal.log_entry(
            "channel", "create", "N1",
            "Created logo 'B' from http://cdn.invalid/y.png?token=newTOK9",
        ) is not None
        assert journal.log_entry("channel", "create", "N2", CLEAN_LOGO) is not None

        assert _extract(journal, "token=t", "C") == "token=t"
        assert _extract(journal, "series/acctusr/", "/") == "series/acctusr/"
        assert _extract(journal, "alice:", "@") == "alice:"
        assert _extract(journal, "token=n", "9") == "token=n"
        for secret in ("tok1ABC", "sEcReT77", "acctusr", "s3cr3tPW", "newTOK9"):
            assert journal.get_entries(page=1, page_size=5, search=secret)["count"] == 0

        with engine.connect() as conn:
            stored = dict(conn.execute(text(
                "SELECT entity_name, description FROM journal_entries"
            )).fetchall())
        assert stored["N1"] == (
            "Created logo 'B' from http://cdn.invalid/y.png?token=***REDACTED***"
        )
        # A clean logo URL is stored and served intact.
        assert stored["N2"] == CLEAN_LOGO
        served = journal.get_entries(page=1, page_size=10, search="N2")["results"]
        assert served[0]["description"] == CLEAN_LOGO
        # The legacy scheme-less path keeps its host and file, loses the pair.
        assert "h:8080/series/" in stored["L2"] and "9.mkv" in stored["L2"]
    finally:
        engine.dispose()


def test_s9_8_write_time_scrub_follows_the_split_policy(monkeypatch, test_engine):
    from sqlalchemy.orm import sessionmaker

    import journal

    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(journal, "get_session", factory)

    task_row = journal.log_entry("task", "error", "T", f"Error in T: {CLEAN_LOGO}")
    failed_row = journal.log_entry(
        "backup_outbound", "cloud_upload_failed", "Offsite", f"Upload failed: {RAW}",
    )
    ordinary = journal.log_entry("channel", "update", "Y", f"Logo '{REGISTERED} Net' at 192.168.1.50")
    assert journal.log_entries([{
        "category": "m3u", "action_type": "update", "entity_name": "Z",
        "description": f"Updated from {CREDENTIAL_URL}",
    }])

    session = factory()
    try:
        stored = {
            row.entity_name: row.description for row in session.query(JournalEntry).all()
        }
    finally:
        session.close()
    assert "[URL omitted]" in stored["T"] and "cdn.example.com" not in stored["T"]
    assert task_row is not None and failed_row is not None and ordinary is not None
    _assert_clean(stored["Offsite"])
    assert REGISTERED not in stored["Y"] and "192.168.1.50" in stored["Y"]
    # Credential-only: every credential goes, the host is kept by design.
    leaked = [s for s in SECRETS if s in stored["Z"] and s != "prov-f88y317.invalid"]
    assert leaked == [], stored["Z"]
    assert stored["Z"].startswith("Updated from http://")
    assert "prov-f88y317.invalid:8080" in stored["Z"]


@pytest.mark.parametrize("text_in, kept", [
    ("stream h:8080/series/usr/Q9secretVAL/9.mkv", "h:8080/series/"),
    ("stream provider.invalid/live/usr/Q9secretVAL/1.ts", "provider.invalid/live/"),
    ("stream http://h:8080/live/usr/Q9secretVAL/1.ts", "http://h:8080/live/"),
])
def test_s9_8_credential_only_scrub_catches_xtream_codes_paths(text_in, kept):
    from log_utils import redact_stored_credentials

    once = redact_stored_credentials(text_in)
    assert "Q9secretVAL" not in once
    assert kept in once
    assert redact_stored_credentials(once) == once


@pytest.mark.parametrize("tail", [
    "/live/a",            # trigger with no credential pair: the worst case
    "/live/usr/Q9secretVAL/1.ts",
    "/series/" + "x/" * 5,
    "",
])
def test_codeql_redos_credential_only_scrub_is_linear(tail):
    """CodeQL py/polynomial-redos (PR #1130): the scheme-less Xtream Codes
    rule ran ``[^\\s"'<>]*/(?:live|...)/...`` unanchored, quadratic on a long
    run of non-delimiters such as ``!``. 50,000 of them took seconds.

    Bead joe9v: checked as CPU-time growth (a quarter of the run against all
    of it), not a single 0.5 CPU s budget, which measured the host too."""
    from log_utils import redact_stored_credentials

    from tests._cpu_cost import assert_linear_growth

    adversarial = "!" * 50_000 + tail
    out = redact_stored_credentials(adversarial)

    def call(n):
        text = "!" * n + tail
        return lambda: redact_stored_credentials(text)

    assert_linear_growth(call, 50_000, label=tail)
    assert "Q9secretVAL" not in out
    assert out.startswith("!" * 1000)


def test_codeql_journal_query_log_line_carries_no_filter_values(monkeypatch, test_engine, caplog):
    """CodeQL py/clear-text-logging-sensitive-data (PR #1130): the journal
    query debug line logged the raw ``search`` term (and other filter values).
    A search term is caller input that can be a credential being probed for,
    so the line names the filters in use, never their values."""
    import logging

    from sqlalchemy.orm import sessionmaker

    import journal

    monkeypatch.setattr(journal, "get_session", sessionmaker(bind=test_engine))
    probe = "s3cr3tPW-f88y317-search"
    with caplog.at_level(logging.DEBUG, logger="journal"):
        journal.get_entries(
            page=1, page_size=5, search=probe, category="m3u", batch_id="batch-f88y317",
        )
    lines = [record.getMessage() for record in caplog.records if record.name == "journal"]
    assert any("Querying entries" in line for line in lines), lines
    joined = "\n".join(lines)
    assert probe not in joined
    assert "batch-f88y317" not in joined
    assert "search" in joined  # the filter is named, its value is not


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["task_dbas_backup", "task_dbas_sync", "task"])
async def test_s9_10_task_prefixed_notifications_take_the_full_scrub(
    async_client, test_session, source,
):
    from models import notification_is_exception_derived

    assert notification_is_exception_derived("warning", source)
    test_session.add(Notification(
        type="warning", source=source, message=f"Upload warning: {CLEAN_LOGO}",
    ))
    test_session.commit()

    response = await async_client.get("/api/notifications")
    assert response.status_code == 200, response.text
    message = response.json()["notifications"][0]["message"]
    assert "cdn.example.com" not in message
    assert "[URL omitted]" in message
