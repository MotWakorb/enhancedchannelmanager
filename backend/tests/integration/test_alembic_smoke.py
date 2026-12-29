"""Alembic baseline up/down round-trip smoke test (bd-mcnj0 / bd-z7bfj / bd-ax3uj).

Migration 0003/0004 idempotency regression tests (bd-ax3uj)
---------------------------------------------------------------------------
Migrations 0003 (``rule_lint_findings`` table + indexes) and 0004
(``idx_journal_batch_id`` + ``idx_journal_entity`` on ``journal_entries``)
both create artifacts that ``Base.metadata.create_all()`` also emits from
the ORM models. On a long-running install the create_all path beat the
migrations to it — leaving the table/indexes physically present while
``alembic_version`` lagged behind. The next start re-ran the migrations
and SQLite raised ``OperationalError: ... already exists``, aborting
boot (post-bd-zaaey, bootstrap loud-fails). ``TestMigration0003`` and
``TestMigration0004`` lock in the inspect-then-skip fix.

Migration 0005 batch_alter_table + idempotency regression tests (bd-z7bfj)
---------------------------------------------------------------------------
PR #229 / bead m2k7p fixed two bugs in migration 0005
(``auto_creation_quality_m3u_tie_break``):

1. ``CircularDependencyError`` raised by ``batch_alter_table`` when both
   ``quality_tie_break_order`` and ``quality_m3u_tie_break_enabled`` were added
   in a single batch context.  The fix splits the adds into separate
   ``batch_alter_table`` calls.

2. Idempotency bug: long-running installs where ``database._run_migrations``
   (``create_all()`` fallback) had already added those columns while
   ``alembic_version`` stayed at ``0004``.  Alembic would then attempt to add
   them again and fail.  The fix inspects existing columns before each batch
   add and skips columns that are already present.

CI did not catch either because the in-memory SQLite test setup uses
``Base.metadata.create_all()`` + ``alembic stamp`` instead of running
``alembic upgrade``, so ``batch_alter_table`` on ``auto_creation_rules`` is
never exercised.  The tests in ``TestMigration0005`` close that gap.

---

Purpose
-------
PR #81 (bd-c5wf5) landed the Alembic baseline revision 0001 with a hand-written
downgrade that drops every table + index. The landing tests
(`test_alembic_baseline.py`) cover the up path and FK enforcement, but NOT a
full round-trip. A silently-broken downgrade in the baseline would only
surface at the worst possible time — the first real rollback.

This integration test closes that gap with a first-usable-version smoke test
(not a framework): upgrade -> seed realistic FK-bearing data -> downgrade to
base -> re-upgrade -> assert schema identity and confirm re-seeding still
works on the regenerated schema.

Scope
-----
- SQLite only (the baseline is SQLite; PostgreSQL round-trip is out of scope
  until the engine changes).
- Realistic-shape data, not production-volume: >=100 rows spanning FK-bearing
  parent/child tables so ON DELETE CASCADE paths exist at downgrade time.
- No new migrations authored here. This test exercises the existing baseline
  only — if downgrade is broken, fail loudly; do NOT patch the baseline in
  this scope.

See ``docs/database_migrations.md`` for the migration authoring workflow.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

import database


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_alembic_config(db_url: str):
    """Build an Alembic Config pinned to the given SQLite URL.

    Mirrors the helper in ``tests/unit/test_alembic_baseline.py`` so the two
    files can diverge independently without shared-helper churn.
    """
    from alembic.config import Config

    ini_path = Path(database.ALEMBIC_INI_PATH)
    assert ini_path.exists(), f"alembic.ini missing at {ini_path}"
    cfg = Config(str(ini_path))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _snapshot_schema(engine) -> dict[str, Any]:
    """Capture a structural snapshot of the DB schema.

    We normalise to Alembic-level structure (tables, columns, indexes, FKs)
    rather than raw ``sqlite_master.sql`` strings because SQLite rewrites the
    CREATE TABLE text during ``op.batch_alter_table`` round-trips (quoting,
    column order in the serialised SQL, etc.) even when the logical schema
    is identical. Comparing at the Inspector level asserts semantic identity,
    which is what we actually care about.
    """
    inspector = inspect(engine)

    tables: dict[str, Any] = {}
    for table_name in sorted(inspector.get_table_names()):
        if table_name == "alembic_version":
            # Tracked separately — its presence/content is a cycle assertion.
            continue

        columns = [
            {
                "name": c["name"],
                "type": str(c["type"]),
                "nullable": c["nullable"],
                "primary_key": c.get("primary_key", 0),
                # default is intentionally omitted: SQLite renders server
                # defaults differently after a round-trip (e.g. "0" vs "'0'")
                # without changing semantics. The drift test in
                # tests/unit/test_alembic_baseline.py already guards defaults.
            }
            for c in inspector.get_columns(table_name)
        ]

        indexes = sorted(
            [
                {
                    "name": idx["name"],
                    "unique": idx["unique"],
                    "columns": list(idx["column_names"]),
                }
                for idx in inspector.get_indexes(table_name)
            ],
            key=lambda d: d["name"] or "",
        )

        foreign_keys = sorted(
            [
                {
                    "constrained_columns": list(fk["constrained_columns"]),
                    "referred_table": fk["referred_table"],
                    "referred_columns": list(fk["referred_columns"]),
                    "options": fk.get("options", {}),
                }
                for fk in inspector.get_foreign_keys(table_name)
            ],
            key=lambda d: (d["referred_table"], tuple(d["constrained_columns"])),
        )

        primary_key = inspector.get_pk_constraint(table_name)

        tables[table_name] = {
            "columns": columns,
            "indexes": indexes,
            "foreign_keys": foreign_keys,
            "primary_key_columns": list(primary_key.get("constrained_columns", [])),
        }

    return {"tables": tables}


def _count_app_tables(engine) -> int:
    """Return the number of non-alembic, non-sqlite-internal tables."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' "
                "AND name != 'alembic_version'"
            )
        ).fetchall()
    return len(rows)


def _seed_realistic_data(engine) -> dict[str, int]:
    """Seed >=100 rows across FK-bearing parent/child tables.

    Table mix chosen to exercise the baseline's ON DELETE CASCADE paths
    (TagGroup -> Tag, NormalizationRuleGroup -> NormalizationRule) plus a
    bulk of leaf-table rows (JournalEntry) to clear the >=100 row threshold
    without over-engineering the fixture.

    Returns row-counts-per-table so the test can assert inserts landed.
    """
    import models

    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()
    counts: dict[str, int] = {}

    try:
        # Parent: TagGroup. Child: Tag (ON DELETE CASCADE). 5 groups * 10 tags.
        tag_group_ids: list[int] = []
        for i in range(5):
            g = models.TagGroup(
                name=f"smoke-tag-group-{i}",
                description=f"Smoke test tag group {i}",
                is_builtin=False,
            )
            session.add(g)
            session.flush()
            tag_group_ids.append(g.id)

            for j in range(10):
                session.add(
                    models.Tag(
                        group_id=g.id,
                        value=f"TAG-{i}-{j}",
                        case_sensitive=False,
                        enabled=True,
                        is_builtin=False,
                    )
                )
        session.commit()
        counts["tag_groups"] = 5
        counts["tags"] = 50

        # Parent: NormalizationRuleGroup. Child: NormalizationRule.
        # 3 groups * 5 rules = 15 rows, exercises SET NULL + CASCADE paths
        # depending on column (see models.py:609,810 for FK definitions).
        for i in range(3):
            rg = models.NormalizationRuleGroup(
                name=f"smoke-norm-group-{i}",
                description=f"Smoke norm group {i}",
                is_builtin=False,
                enabled=True,
                priority=i,
            )
            session.add(rg)
            session.flush()

            # Link the group to one of the tag groups to populate the
            # nullable FK column (tag_group_id → tag_groups.id ON DELETE
            # SET NULL) for at least some rows.
            tag_group_id = tag_group_ids[i] if i < len(tag_group_ids) else None

            for j in range(5):
                session.add(
                    models.NormalizationRule(
                        group_id=rg.id,
                        tag_group_id=tag_group_id,
                        name=f"rule-{i}-{j}",
                        description=f"Smoke rule {i}-{j}",
                        enabled=True,
                        priority=j,
                        condition_type="regex",
                        condition_value=f"^prefix-{j}",
                        case_sensitive=False,
                        condition_logic="AND",
                        action_type="remove",
                        action_value=None,
                        stop_processing=False,
                        is_builtin=False,
                    )
                )
        session.commit()
        counts["normalization_rule_groups"] = 3
        counts["normalization_rules"] = 15

        # Bulk leaf rows: JournalEntry. 60 rows → puts total well over 100.
        for i in range(60):
            session.add(
                models.JournalEntry(
                    timestamp=datetime.utcnow() - timedelta(minutes=i),
                    category="channel",
                    action_type="create",
                    entity_id=i,
                    entity_name=f"smoke-entity-{i}",
                    description=f"Smoke journal entry {i}",
                    before_value=None,
                    after_value=json.dumps({"id": i}),
                    user_initiated=False,
                    batch_id="smoke-batch-1",
                )
            )
        session.commit()
        counts["journal_entries"] = 60

        # AlertMethod: 2 rows to exercise a table with many indexed columns.
        for i in range(2):
            session.add(
                models.AlertMethod(
                    name=f"smoke-alert-{i}",
                    method_type="webhook",
                    enabled=True,
                    config=json.dumps({"url": f"https://example.invalid/{i}"}),
                    notify_info=True,
                    notify_success=True,
                    notify_warning=True,
                    notify_error=True,
                    alert_sources=None,
                    last_sent_at=None,
                )
            )
        session.commit()
        counts["alert_methods"] = 2

        # BandwidthDaily: 10 date-keyed rows, exercises the idx_bandwidth_daily_date
        # index that the downgrade explicitly drops.
        today = date.today()
        for i in range(10):
            session.add(
                models.BandwidthDaily(
                    date=today - timedelta(days=i),
                    bytes_transferred=1024 * (i + 1),
                    peak_channels=i,
                    peak_clients=i * 2,
                )
            )
        session.commit()
        counts["bandwidth_daily"] = 10

    finally:
        session.close()

    total = sum(counts.values())
    # Guard: if someone trims the seed helper, fail loudly rather than silently
    # under-exercise the smoke test.
    assert total >= 100, f"Seed helper produced {total} rows; expected >=100"
    return counts


# ---------------------------------------------------------------------------
# The smoke test
# ---------------------------------------------------------------------------

@pytest.mark.integration
class TestAlembicRoundTrip:
    """upgrade -> seed -> downgrade -> upgrade -> re-seed, with schema identity."""

    def test_upgrade_downgrade_upgrade_preserves_schema(self, tmp_path):
        """Full round-trip: baseline down/up cycle must leave schema identical.

        If this test fails with a DB error during downgrade, STOP — file a
        P1 bug bead with the repro. Do not attempt to patch the baseline
        revision in the scope of this smoke test (see bd-mcnj0 scope).
        """
        from alembic import command

        db_file = tmp_path / "alembic_smoke.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)

        # ---- 1. upgrade head on a fresh DB ----
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            # Sanity: schema is populated, at head revision.
            assert _count_app_tables(engine) > 0, "No tables after initial upgrade"
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
                assert row is not None
                head_before = row[0]
                assert head_before == database.get_alembic_head_revision()

            # ---- 2. seed realistic FK-bearing data ----
            seeded_counts = _seed_realistic_data(engine)
            total_seeded = sum(seeded_counts.values())
            assert total_seeded >= 100, (
                f"Expected >=100 seed rows, got {total_seeded}: {seeded_counts}"
            )

            # ---- 3. snapshot schema pre-downgrade ----
            snapshot_before = _snapshot_schema(engine)
            assert snapshot_before["tables"], "Pre-downgrade snapshot is empty"

        finally:
            engine.dispose()

        # ---- 4. downgrade to base (fully unwinds the baseline) ----
        # If this raises, the baseline downgrade is broken — let the
        # exception propagate so the test fails loudly with the traceback,
        # which is the repro for the follow-up bug bead.
        command.downgrade(cfg, "base")

        engine = create_engine(db_url, future=True)
        try:
            # After downgrade to base the app tables must be gone.
            remaining = _count_app_tables(engine)
            assert remaining == 0, (
                f"After downgrade to base, {remaining} app tables remain. "
                "Baseline downgrade is incomplete — file a P1 bug bead with "
                "this test as the repro and do NOT patch in this scope."
            )
        finally:
            engine.dispose()

        # ---- 5. re-upgrade to head ----
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
                assert row is not None
                head_after = row[0]
                assert head_after == head_before, (
                    f"Head revision changed across cycle: {head_before} -> {head_after}"
                )

            # ---- 6. snapshot schema post-re-upgrade ----
            snapshot_after = _snapshot_schema(engine)

            # ---- 7. assert schema identity ----
            # Tables present.
            tables_before = set(snapshot_before["tables"].keys())
            tables_after = set(snapshot_after["tables"].keys())
            assert tables_before == tables_after, (
                "Tables differ across round-trip:\n"
                f"  missing after:  {sorted(tables_before - tables_after)}\n"
                f"  extra after:    {sorted(tables_after - tables_before)}"
            )

            # Per-table structure.
            for tname in sorted(tables_before):
                before = snapshot_before["tables"][tname]
                after = snapshot_after["tables"][tname]
                assert before == after, (
                    f"Schema for table {tname!r} differs across round-trip.\n"
                    f"  before: {before}\n"
                    f"  after:  {after}"
                )

            # ---- 8. re-seed a subset; inserts must still succeed on the
            # regenerated schema (catches the case where FK/index metadata
            # regenerates but column semantics drift). We reuse the same
            # helper — if the schema is truly identical, it will succeed
            # cleanly against the fresh post-downgrade DB.
            reseeded_counts = _seed_realistic_data(engine)
            assert reseeded_counts == seeded_counts, (
                f"Re-seed produced different counts: {reseeded_counts} vs {seeded_counts}"
            )
        finally:
            engine.dispose()

    def test_cascade_delete_survives_round_trip(self, tmp_path):
        """ON DELETE CASCADE must still fire on tables regenerated post-downgrade.

        Guards against the baseline downgrade dropping a FK constraint and
        the re-upgrade restoring the column without the ``ON DELETE CASCADE``
        clause — a silent data-integrity regression that schema-shape
        identity alone can miss.
        """
        from alembic import command

        db_file = tmp_path / "alembic_smoke_cascade.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)

        # Round-trip the schema first so we're testing cascade behaviour on
        # the re-upgraded DB, not the pristine one.
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            # Re-attach the ``PRAGMA foreign_keys=ON`` listener. The
            # database module registers a global Engine connect listener,
            # but to keep this test self-contained we also set it on each
            # connection we open here — belt-and-braces.
            with engine.connect() as conn:
                conn.execute(text("PRAGMA foreign_keys=ON"))
                conn.commit()

            import models

            SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
            session = SessionLocal()
            try:
                # Parent + child.
                group = models.TagGroup(
                    name="cascade-smoke",
                    description="Round-trip cascade test",
                    is_builtin=False,
                )
                session.add(group)
                session.flush()

                tag = models.Tag(
                    group_id=group.id,
                    value="cascade-child",
                    case_sensitive=False,
                    enabled=True,
                    is_builtin=False,
                )
                session.add(tag)
                session.commit()
                child_id = tag.id
                assert child_id is not None

                # Ensure the connection this session is about to use for
                # DELETE has FK enforcement on. SQLAlchemy pools connections,
                # so set it on the session's bind before the cascade fires.
                session.execute(text("PRAGMA foreign_keys=ON"))
                session.commit()

                session.delete(group)
                session.commit()

                from sqlalchemy import select

                remaining = session.execute(
                    select(models.Tag).where(models.Tag.id == child_id)
                ).first()
                assert remaining is None, (
                    "ON DELETE CASCADE did not fire on the regenerated schema — "
                    "the baseline downgrade/re-upgrade cycle dropped the "
                    "cascade clause. File a P1 bug bead."
                )
            finally:
                session.close()
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0005 — batch_alter_table + idempotency regression tests (bd-z7bfj)
# ---------------------------------------------------------------------------

def _column_names(engine, table_name: str) -> set[str]:
    """Return the set of column names for *table_name* using the given engine."""
    inspector = inspect(engine)
    return {c["name"] for c in inspector.get_columns(table_name)}


def _index_names(engine, table_name: str) -> set[str]:
    """Return the set of index names for *table_name* using the given engine."""
    inspector = inspect(engine)
    if not inspector.has_table(table_name):
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


# ---------------------------------------------------------------------------
# Migration 0003 — rule_lint_findings idempotency (bd-ax3uj)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0003:
    """Regression lock for bd-ax3uj fix in migration 0003.

    A user reported ``sqlite3.OperationalError: table rule_lint_findings
    already exists`` during ``Running upgrade 0002 -> 0003``. Container
    startup aborted (post-bd-zaaey, bootstrap loud-fails), taking the
    prober and everything else with it.

    Root cause: ``init_db`` runs ``Base.metadata.create_all()`` after
    ``_bootstrap_alembic`` (and the older code path also ran it on the
    bootstrap-failure fallback). On a long-running install that path
    materialised the ``rule_lint_findings`` table from the
    ``RuleLintFinding`` ORM model — but ``alembic_version`` was still at
    ``0002``. The next start re-ran 0003's ``op.create_table`` over the
    existing table and exploded.

    The 0003 fix mirrors the 0005 pattern (bd-m2k7p / bd-z7bfj):
    inspect existing schema and skip ``create_table`` / ``create_index``
    for artifacts already present.
    """

    def test_fresh_sqlite_upgrade_through_0003(self, tmp_path):
        """Fresh empty DB: ``alembic upgrade 0003`` creates the table + indexes."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0003_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0003")

        engine = create_engine(db_url, future=True)
        try:
            inspector = inspect(engine)
            assert inspector.has_table("rule_lint_findings"), (
                "rule_lint_findings missing after upgrade 0003 — "
                "migration 0003 did not run correctly."
            )
            idx_names = _index_names(engine, "rule_lint_findings")
            assert "idx_rule_lint_finding_rule" in idx_names, (
                "idx_rule_lint_finding_rule missing after upgrade 0003"
            )
            assert "idx_rule_lint_finding_code" in idx_names, (
                "idx_rule_lint_finding_code missing after upgrade 0003"
            )
        finally:
            engine.dispose()

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: upgrade head is idempotent when 0003 artifacts exist.

        Reproduces the user's scenario:
          - ``alembic upgrade 0002`` brings the schema through 0002.
          - ``Base.metadata.create_all()`` then materialises the
            ``rule_lint_findings`` table + both 0003 indexes from the ORM
            (same effect as the historical create_all-fallback path).
          - ``alembic_version`` stays at 0002.

        ``alembic upgrade head`` must NOT raise
        ``OperationalError: table rule_lint_findings already exists`` and
        must reach head with the table + indexes still present.
        """
        from alembic import command
        from models import Base, RuleLintFinding  # noqa: F401  (registers table)

        db_url = f"sqlite:///{tmp_path / 'mig0003_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        # 1. Bring schema through 0002.
        command.upgrade(cfg, "0002")

        engine = create_engine(db_url, future=True)
        try:
            # Sanity: table must NOT exist yet at 0002.
            assert not inspect(engine).has_table("rule_lint_findings"), (
                "rule_lint_findings already present at 0002 — test setup is wrong."
            )

            # 2. Simulate create_all() drift: build the rule_lint_findings
            # table from the ORM only. ``checkfirst=True`` (default) means
            # other tables created by 0001/0002 are not touched.
            RuleLintFinding.__table__.create(bind=engine, checkfirst=True)

            # Confirm both the table AND its declared indexes landed —
            # SQLAlchemy create() emits the indexes from __table_args__.
            assert inspect(engine).has_table("rule_lint_findings")
            idx_names = _index_names(engine, "rule_lint_findings")
            assert "idx_rule_lint_finding_rule" in idx_names
            assert "idx_rule_lint_finding_code" in idx_names

            # alembic_version still at 0002.
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0002", (
                f"Expected alembic_version=0002 after drift setup, got {row}"
            )
        finally:
            engine.dispose()

        # 3. Upgrade to head — must be idempotent.
        # Pre-fix this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   table rule_lint_findings already exists
        command.upgrade(cfg, "head")

        # 4. Assert head was reached and table/indexes survived.
        engine = create_engine(db_url, future=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision(), (
                f"Expected head revision after idempotent upgrade, got {row}"
            )
            assert inspect(engine).has_table("rule_lint_findings"), (
                "rule_lint_findings dropped during idempotent upgrade — "
                "migration 0003 should be a no-op when the table exists."
            )
            idx_names = _index_names(engine, "rule_lint_findings")
            assert "idx_rule_lint_finding_rule" in idx_names
            assert "idx_rule_lint_finding_code" in idx_names
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0004 — journal_entries index idempotency (bd-ax3uj)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0004:
    """Regression lock for bd-ax3uj fix in migration 0004.

    Same disease vector as 0003: ``JournalEntry.__table_args__`` declares
    ``idx_journal_batch_id`` and ``idx_journal_entity`` in ``models.py``,
    so ``Base.metadata.create_all()`` materialises both indexes on the
    baseline ``journal_entries`` table. Migration 0004 then re-creates
    them and SQLite raises ``index ... already exists``.

    The 0004 fix inspects existing indexes and skips any already present.
    """

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: upgrade head is idempotent when 0004 indexes exist.

        Setup: upgrade through 0003, then manually CREATE INDEX both 0004
        indexes (matching what create_all() does), leave alembic_version at
        0003, run upgrade head — must not raise "index already exists".
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0004_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        # 1. Upgrade through 0003.
        command.upgrade(cfg, "0003")

        engine = create_engine(db_url, future=True)
        try:
            existing = _index_names(engine, "journal_entries")
            assert "idx_journal_batch_id" not in existing, (
                "idx_journal_batch_id already present after 0003 — test setup wrong."
            )
            assert "idx_journal_entity" not in existing, (
                "idx_journal_entity already present after 0003 — test setup wrong."
            )

            # 2. Inject both indexes via raw SQL — matches what
            # create_all() emits from JournalEntry.__table_args__.
            with engine.begin() as conn:
                conn.execute(text(
                    "CREATE INDEX idx_journal_batch_id "
                    "ON journal_entries (batch_id)"
                ))
                conn.execute(text(
                    "CREATE INDEX idx_journal_entity "
                    "ON journal_entries (category, entity_id, timestamp DESC)"
                ))

            # alembic_version still at 0003.
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0003", (
                f"Expected alembic_version=0003 after drift setup, got {row}"
            )
        finally:
            engine.dispose()

        # 3. Upgrade to head — must be idempotent.
        # Pre-fix this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   index idx_journal_batch_id already exists
        command.upgrade(cfg, "head")

        # 4. Both indexes present, alembic at head.
        engine = create_engine(db_url, future=True)
        try:
            existing = _index_names(engine, "journal_entries")
            assert "idx_journal_batch_id" in existing
            assert "idx_journal_entity" in existing
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0005:
    """Regression lock for PR #229 / bead m2k7p fixes in migration 0005.

    Two paths are exercised:

    1. **Fresh SQLite** — ``alembic upgrade head`` on a brand-new empty database
       must complete without raising ``CircularDependencyError`` from SQLite's
       ``batch_alter_table``.  The fix splits the two ``add_column`` calls into
       separate ``batch_alter_table`` contexts; one context per column prevents
       the circular-dependency in SQLAlchemy's column-reordering logic.

    2. **Drifted SQLite** — simulates a long-running install where
       ``database._run_migrations`` (the ``create_all()`` fallback path) had
       already added ``quality_tie_break_order`` and
       ``quality_m3u_tie_break_enabled`` to ``auto_creation_rules`` while
       ``alembic_version`` was still stamped at ``0004``.  ``alembic upgrade
       head`` must be idempotent — it must NOT raise a "duplicate column" error,
       and must stamp ``0005`` (and continue to head if 0005 is not yet head).
    """

    def test_fresh_sqlite_upgrade_head_completes(self, tmp_path):
        """Fresh empty DB: ``alembic upgrade head`` must reach 0005 without error.

        Specifically guards against ``CircularDependencyError`` in
        ``_adjust_self_columns_for_partial_reordering`` when both
        ``quality_tie_break_order`` and ``quality_m3u_tie_break_enabled`` are
        added inside a single ``batch_alter_table`` context (the pre-fix state).
        """
        from alembic import command

        db_file = tmp_path / "migration0005_fresh.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)

        # Upgrade must complete without any exception.  If the CircularDependency
        # bug is present this will raise before reaching 0005.
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            # Both columns must exist in auto_creation_rules after 0005.
            col_names = _column_names(engine, "auto_creation_rules")
            assert "quality_tie_break_order" in col_names, (
                "quality_tie_break_order missing from auto_creation_rules after "
                "upgrade head — migration 0005 did not run correctly."
            )
            assert "quality_m3u_tie_break_enabled" in col_names, (
                "quality_m3u_tie_break_enabled missing from auto_creation_rules after "
                "upgrade head — migration 0005 did not run correctly."
            )

            # alembic_version must be at head.
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None, "alembic_version row missing after upgrade head"
            assert row[0] == database.get_alembic_head_revision(), (
                f"Expected head revision {database.get_alembic_head_revision()!r}, "
                f"got {row[0]!r}"
            )
        finally:
            engine.dispose()

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: upgrade head is idempotent when 0005 columns already exist.

        Reproduces the scenario where ``database._run_migrations`` (the
        ``create_all()`` / pre-Alembic fallback) had already added the two
        tie-break columns to ``auto_creation_rules`` while ``alembic_version``
        remained at ``0004``.

        Setup:
          - Run ``alembic upgrade 0004`` to populate the schema through
            revision 0004 (all real tables, all columns up to but not including
            those added by 0005).
          - Manually ``ALTER TABLE auto_creation_rules ADD COLUMN ...`` to inject
            the two 0005 columns — exactly as ``_run_migrations`` would have done
            via direct SQL (``VARCHAR(4) DEFAULT 'desc'`` and
            ``BOOLEAN DEFAULT 1 NOT NULL``).
          - Leave ``alembic_version`` at ``0004`` (do NOT stamp).

        Assertion:
          - ``alembic upgrade head`` must complete without raising
            ``OperationalError: duplicate column name``.
          - After upgrade, ``alembic_version`` must be at head (0005 was applied
            idempotently — it detected the columns were already present and
            skipped the adds).
          - The columns must have been present throughout (not dropped and
            re-added), validated by checking their values survive the upgrade.
        """
        from alembic import command

        db_file = tmp_path / "migration0005_drifted.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)

        # ---- 1. Bring the schema up through revision 0004 ----
        command.upgrade(cfg, "0004")

        engine = create_engine(db_url, future=True)
        try:
            # Sanity: 0005 columns must NOT exist yet (they come in 0005).
            col_names = _column_names(engine, "auto_creation_rules")
            assert "quality_tie_break_order" not in col_names, (
                "quality_tie_break_order already present after 0004 — "
                "test setup assumption is wrong."
            )
            assert "quality_m3u_tie_break_enabled" not in col_names, (
                "quality_m3u_tie_break_enabled already present after 0004 — "
                "test setup assumption is wrong."
            )

            # ---- 2. Simulate create_all() drift: inject the columns via raw
            # SQL exactly as database._run_migrations would have done. ----
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN quality_tie_break_order VARCHAR(4) DEFAULT 'desc'"
                ))
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN quality_m3u_tie_break_enabled BOOLEAN DEFAULT 1 NOT NULL"
                ))

                # Insert a minimal valid row to prove the column values survive
                # the upgrade unmodified.  All NOT NULL columns without
                # server defaults must be supplied; see baseline migration 0001
                # for the full constraint list.
                conn.execute(text(
                    "INSERT INTO auto_creation_rules "
                    "(name, enabled, priority, conditions, actions, "
                    " run_on_refresh, stop_on_first_match, probe_on_sort, "
                    " skip_struck_streams, orphan_action, created_at, "
                    " updated_at, match_scope_target_group, "
                    " quality_tie_break_order, quality_m3u_tie_break_enabled) "
                    "VALUES ('drift-test-rule', 1, 0, '[]', '[]', "
                    "        0, 0, 0, 0, 'orphan', "
                    "        '2026-01-01T00:00:00', '2026-01-01T00:00:00', 0, "
                    "        'asc', 0)"
                ))

            # Verify alembic_version is still at 0004 (not yet 0005).
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0004", (
                f"Expected alembic_version=0004 after drift setup, got {row}"
            )

        finally:
            engine.dispose()

        # ---- 3. Upgrade to head — must be idempotent (no OperationalError) ----
        # If the idempotency fix is missing, SQLite raises:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   duplicate column name: quality_tie_break_order
        command.upgrade(cfg, "head")

        # ---- 4. Assert 0005 was stamped and columns are still present ----
        engine = create_engine(db_url, future=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None, "alembic_version row missing after upgrade head"
            assert row[0] == database.get_alembic_head_revision(), (
                f"Expected head revision {database.get_alembic_head_revision()!r} "
                f"after idempotent upgrade, got {row[0]!r}"
            )

            col_names = _column_names(engine, "auto_creation_rules")
            assert "quality_tie_break_order" in col_names, (
                "quality_tie_break_order missing after idempotent upgrade — "
                "migration 0005 may have dropped and failed to re-add the column."
            )
            assert "quality_m3u_tie_break_enabled" in col_names, (
                "quality_m3u_tie_break_enabled missing after idempotent upgrade — "
                "migration 0005 may have dropped and failed to re-add the column."
            )

            # The pre-existing row's values must be preserved: the upgrade must
            # not wipe data by dropping and re-adding the column.
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT quality_tie_break_order, quality_m3u_tie_break_enabled "
                        "FROM auto_creation_rules WHERE name='drift-test-rule'"
                    )
                ).fetchone()
            assert row is not None, (
                "drift-test-rule row missing after upgrade — "
                "migration 0005 may have dropped the table or truncated data."
            )
            assert row[0] == "asc", (
                f"quality_tie_break_order changed across idempotent upgrade: "
                f"expected 'asc', got {row[0]!r}"
            )
            # SQLite stores BOOLEAN as integer; 0 == False.
            assert int(row[1]) == 0, (
                f"quality_m3u_tie_break_enabled changed across idempotent upgrade: "
                f"expected 0, got {row[1]!r}"
            )
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0008 — channel_watch_stats_v view up/down (bd-skqln.3 step (b))
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0008:
    """Up/down round-trip for the ``channel_watch_stats_v`` SQL view.

    The view itself has no row data — it is a saved query over
    ``session_telemetry``. The semantic-equivalence regression test
    (matched-data view-vs-legacy comparison) lives in
    ``test_channel_watch_stats_view.py``; this class is the smoke test
    that the view exists at head, vanishes at the prior revision, and
    survives a round-trip with identical DDL.

    Bead: ``enhancedchannelmanager-skqln.3`` step (b).
    """

    VIEW_NAME = "channel_watch_stats_v"

    def _view_sql(self, engine) -> str | None:
        """Return the stored ``CREATE VIEW`` text for the view, or None."""
        with engine.connect() as conn:
            return conn.execute(text(
                "SELECT sql FROM sqlite_master "
                f"WHERE type='view' AND name='{self.VIEW_NAME}'"
            )).scalar()

    def test_view_exists_at_head(self, tmp_path):
        """``alembic upgrade head`` creates the view."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0008_head.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self._view_sql(engine) is not None, (
                f"View {self.VIEW_NAME} missing after upgrade head — "
                "migration 0008 did not run correctly."
            )
        finally:
            engine.dispose()

    def test_view_gone_at_prior_revision(self, tmp_path):
        """Downgrading to 0007 drops the view."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0008_down.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "head")
        command.downgrade(cfg, "0007")

        engine = create_engine(db_url, future=True)
        try:
            assert self._view_sql(engine) is None, (
                f"View {self.VIEW_NAME} still present after downgrade to 0007 — "
                "migration 0008's downgrade() did not drop it."
            )
        finally:
            engine.dispose()

    def test_view_round_trip_ddl_is_stable(self, tmp_path):
        """Down → up cycle produces byte-identical ``CREATE VIEW`` SQL.

        SQLite preserves the exact CREATE statement in ``sqlite_master.sql``
        — if the migration recreates the view with semantically-identical
        but textually-different DDL, this test catches that drift.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0008_roundtrip.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "head")
        engine = create_engine(db_url, future=True)
        try:
            pre_sql = self._view_sql(engine)
            assert pre_sql is not None
        finally:
            engine.dispose()

        command.downgrade(cfg, "0007")
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            post_sql = self._view_sql(engine)
            assert post_sql == pre_sql, (
                "channel_watch_stats_v DDL changed across down/up cycle:\n"
                f"  before: {pre_sql!r}\n  after:  {post_sql!r}"
            )
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0010 — session_telemetry.stream_id + stream_name (bd-kh23e)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0010:
    """Up/down round-trip for the ``session_telemetry.stream_id`` /
    ``stream_name`` column additions (bead ``enhancedchannelmanager-kh23e``).

    These two columns capture the active stream identity per poll row, so
    the read APIs (skqln.5 / skqln.16) can surface "which stream within the
    channel" on the UI — see PO directive 2026-05-14. Both are NULLABLE
    (consistent with ``provider_id`` design — resolution failures land NULL).

    Bead: ``enhancedchannelmanager-kh23e``.
    """

    TABLE = "session_telemetry"
    NEW_COLUMNS = {"stream_id", "stream_name"}

    def _column_map(self, engine) -> dict[str, dict]:
        """Return {column_name: SQLAlchemy inspector dict} for the table."""
        return {c["name"]: c for c in inspect(engine).get_columns(self.TABLE)}

    def test_columns_present_at_head(self, tmp_path):
        """``alembic upgrade head`` adds ``stream_id`` + ``stream_name``."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0010_head.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = self._column_map(engine)
            for col in self.NEW_COLUMNS:
                assert col in cols, (
                    f"Column {col} missing on {self.TABLE} after upgrade head — "
                    "migration 0010 did not run correctly."
                )
            # stream_id is INTEGER NULL (no FK — consistent with provider_id
            # per skqln.2 docstring).
            assert "INT" in str(cols["stream_id"]["type"]).upper(), cols["stream_id"]["type"]
            assert cols["stream_id"]["nullable"] is True
            # stream_name is TEXT NULL.
            assert "TEXT" in str(cols["stream_name"]["type"]).upper(), cols["stream_name"]["type"]
            assert cols["stream_name"]["nullable"] is True
        finally:
            engine.dispose()

    def test_columns_gone_at_prior_revision(self, tmp_path):
        """Downgrading to 0009 drops both columns."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0010_down.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "head")
        command.downgrade(cfg, "0009")

        engine = create_engine(db_url, future=True)
        try:
            cols = self._column_map(engine)
            for col in self.NEW_COLUMNS:
                assert col not in cols, (
                    f"Column {col} still present after downgrade to 0009 — "
                    "migration 0010's downgrade() did not drop it."
                )
        finally:
            engine.dispose()

    def test_columns_round_trip_up_down_up(self, tmp_path):
        """Down → up cycle leaves the same columns present with the same types."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0010_roundtrip.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "head")
        engine = create_engine(db_url, future=True)
        try:
            pre_cols = self._column_map(engine)
        finally:
            engine.dispose()

        command.downgrade(cfg, "0009")
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            post_cols = self._column_map(engine)
            for col in self.NEW_COLUMNS:
                assert col in post_cols, f"{col} missing after round-trip"
                # Types stay equivalent across the cycle.
                assert str(post_cols[col]["type"]) == str(pre_cols[col]["type"]), (
                    f"{col} type drifted: before={pre_cols[col]['type']!r} "
                    f"after={post_cols[col]['type']!r}"
                )
                assert post_cols[col]["nullable"] == pre_cols[col]["nullable"]
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migrations 0006-0010 — bd-5w6jz idempotency regression tests
# ---------------------------------------------------------------------------
#
# Same disease vector as bd-ax3uj (which fixed 0003/0004): on a long-running
# install ``init_db``'s ``Base.metadata.create_all()`` materialises ORM-
# declared tables/columns/indexes from ``models.py`` ahead of the migrations.
# Post-bd-zaaey the bootstrap loud-fails on ``OperationalError: ... already
# exists`` so any unguarded ``op.create_*`` / ``op.add_column`` aborts
# startup. Each class below reproduces the drift state for one migration and
# asserts ``alembic upgrade head`` is idempotent.


@pytest.mark.integration
class TestMigration0006Idempotent:
    """Regression lock for bd-5w6jz fix in migration 0006.

    User reported ``sqlite3.OperationalError: table session_telemetry
    already exists`` during ``Running upgrade 0005 -> 0006``. Container
    startup aborted (post-bd-zaaey, bootstrap loud-fails). Root cause is the
    bd-ax3uj class on a different migration: ``SessionTelemetry`` and its 5
    indexes are declared on the ORM model in ``models.py``, so a long-
    running install where ``create_all()`` ran before Alembic caught up has
    the table physically present while ``alembic_version`` lagged at 0005.
    """

    TABLE = "session_telemetry"
    INDEXES = (
        "idx_session_telemetry_observed_at",
        "idx_session_telemetry_user_observed",
        "idx_session_telemetry_provider_observed",
        "idx_session_telemetry_session_id",
        "idx_session_telemetry_provider_channel_observed_bytes",
    )

    def test_fresh_sqlite_upgrade_through_0006(self, tmp_path):
        """Fresh empty DB: ``alembic upgrade 0006`` creates the table + 5 indexes."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0006_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0006")

        engine = create_engine(db_url, future=True)
        try:
            assert inspect(engine).has_table(self.TABLE), (
                f"{self.TABLE} missing after upgrade 0006 — "
                "migration 0006 did not run correctly."
            )
            idx_names = _index_names(engine, self.TABLE)
            for idx in self.INDEXES:
                assert idx in idx_names, (
                    f"{idx} missing after upgrade 0006 — "
                    "migration 0006 did not run correctly."
                )
        finally:
            engine.dispose()

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: upgrade head is idempotent when 0006 artifacts exist.

        Reproduces the user's scenario:
          - ``alembic upgrade 0005`` brings the schema through 0005.
          - ``Base.metadata.create_all(tables=[SessionTelemetry.__table__])``
            materialises ``session_telemetry`` + all 5 indexes from the ORM.
          - ``alembic_version`` stays at 0005.

        ``alembic upgrade head`` must NOT raise
        ``OperationalError: table session_telemetry already exists`` and
        must reach head with the table + indexes still present.
        """
        from alembic import command
        from models import SessionTelemetry  # noqa: F401  (registers table)

        db_url = f"sqlite:///{tmp_path / 'mig0006_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0005")

        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE), (
                f"{self.TABLE} already present at 0005 — test setup is wrong."
            )

            # Materialise the table + its indexes from the ORM. ``checkfirst``
            # default keeps other tables created by 0001-0005 untouched.
            SessionTelemetry.__table__.create(bind=engine, checkfirst=True)

            assert inspect(engine).has_table(self.TABLE)
            idx_names = _index_names(engine, self.TABLE)
            for idx in self.INDEXES:
                assert idx in idx_names

            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0005", (
                f"Expected alembic_version=0005 after drift setup, got {row}"
            )
        finally:
            engine.dispose()

        # Pre-fix this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   table session_telemetry already exists
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
            assert inspect(engine).has_table(self.TABLE)
            idx_names = _index_names(engine, self.TABLE)
            for idx in self.INDEXES:
                assert idx in idx_names
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0007Idempotent:
    """Regression lock for bd-5w6jz fix in migration 0007.

    Migration 0007 alters ``session_telemetry.channel_id`` from INTEGER NULL
    to VARCHAR(64) NOT NULL. On a drift install where ``create_all()``
    materialised the post-0007 ORM shape (``String(64) NOT NULL``) ahead of
    Alembic, the alter is unnecessary — and worse, in some SQLite batch-mode
    rebuild paths an alter that targets the column's existing shape can
    still trigger an expensive table-copy (or, with bad luck and a partially
    drifted FK / check-constraint, fail outright).

    The fix inspects ``channel_id`` and skips the alter if the column is
    already at the target shape.
    """

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: 0007 is a no-op when channel_id is already String(64) NOT NULL.

        Setup:
          - upgrade through 0006 (creates session_telemetry with
            channel_id INTEGER NULL).
          - drop the table and recreate it with the post-0007 shape
            (channel_id VARCHAR(64) NOT NULL) — same effect as create_all()
            running against the post-0007 ORM model on a drift install.
          - leave alembic_version at 0006.

        ``alembic upgrade head`` must reach head without raising. Verify
        ``channel_id`` is still the target type after upgrade.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0007_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0006")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                # Drop and recreate session_telemetry with the post-0007
                # ORM shape directly. SQLite has no "DROP COLUMN" before
                # recent versions; we drop the whole table since 0006 just
                # created it and there's no row data to preserve.
                conn.execute(text("DROP TABLE session_telemetry"))
                conn.execute(text(
                    "CREATE TABLE session_telemetry ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "session_id TEXT NOT NULL, "
                    "observed_at INTEGER NOT NULL, "
                    "user_id INTEGER, "
                    "provider_id INTEGER, "
                    "channel_id VARCHAR(64) NOT NULL, "
                    "bytes_delta BIGINT NOT NULL, "
                    "buffer_event_count INTEGER NOT NULL DEFAULT 0, "
                    "poll_interval_ms INTEGER NOT NULL, "
                    "CONSTRAINT ck_session_telemetry_bytes_delta_non_negative "
                    "CHECK (bytes_delta >= 0), "
                    "FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL"
                    ")"
                ))

            # Sanity: channel_id is already VARCHAR(64) NOT NULL.
            cols = {c["name"]: c for c in inspect(engine).get_columns("session_telemetry")}
            assert "VARCHAR" in str(cols["channel_id"]["type"]).upper() or \
                   "STRING" in str(cols["channel_id"]["type"]).upper(), (
                f"channel_id type unexpected: {cols['channel_id']['type']!r}"
            )
            assert cols["channel_id"]["nullable"] is False
        finally:
            engine.dispose()

        # Pre-fix this would either raise (CHECK constraint name conflict on
        # SQLite versions that derive batch-mode names from existing DDL) or
        # silently incur a full table-copy. With the bd-5w6jz guard in place
        # 0007 is a no-op.
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = {c["name"]: c for c in inspect(engine).get_columns("session_telemetry")}
            # Column still at the target shape after upgrade — both the
            # NOT NULL constraint AND the VARCHAR(64) type. A regression that
            # silently changed the column type (e.g. degraded to TEXT or to
            # a different length) would slip past a nullability-only check.
            assert cols["channel_id"]["nullable"] is False
            channel_id_type = cols["channel_id"]["type"]
            type_str = str(channel_id_type).upper()
            assert "VARCHAR" in type_str or "STRING" in type_str, (
                f"channel_id type changed shape after upgrade: {channel_id_type!r}"
            )
            assert getattr(channel_id_type, "length", None) == 64, (
                f"channel_id length changed after upgrade: "
                f"{getattr(channel_id_type, 'length', None)!r}"
            )
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0009Idempotent:
    """Regression lock for bd-5w6jz fix in migration 0009.

    Migration 0009 creates 3 rollup tables (``session_telemetry_user_daily``,
    ``session_telemetry_provider_daily``, ``telemetry_rollup_state``) plus 3
    indexes. All three tables are declared on ORM models in ``models.py``, so
    a long-running install with ``create_all()`` drift has them physically
    present while ``alembic_version`` lagged at 0008.
    """

    TABLES = (
        "session_telemetry_user_daily",
        "session_telemetry_provider_daily",
        "telemetry_rollup_state",
    )
    INDEXES = (
        ("session_telemetry_user_daily", "idx_session_telemetry_user_daily_day"),
        ("session_telemetry_provider_daily", "idx_session_telemetry_provider_daily_provider_day"),
        ("session_telemetry_provider_daily", "idx_session_telemetry_provider_daily_day"),
    )

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: upgrade head is idempotent when all 3 rollup tables exist."""
        from alembic import command
        from models import (  # noqa: F401  (registers tables)
            SessionTelemetryUserDaily,
            SessionTelemetryProviderDaily,
            TelemetryRollupState,
        )

        db_url = f"sqlite:///{tmp_path / 'mig0009_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0008")

        engine = create_engine(db_url, future=True)
        try:
            for table in self.TABLES:
                assert not inspect(engine).has_table(table), (
                    f"{table} already present at 0008 — test setup is wrong."
                )

            # Materialise all three tables (and their indexes) from the ORM.
            SessionTelemetryUserDaily.__table__.create(bind=engine, checkfirst=True)
            SessionTelemetryProviderDaily.__table__.create(bind=engine, checkfirst=True)
            TelemetryRollupState.__table__.create(bind=engine, checkfirst=True)

            for table in self.TABLES:
                assert inspect(engine).has_table(table)
            for table, idx in self.INDEXES:
                assert idx in _index_names(engine, table)

            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0008"
        finally:
            engine.dispose()

        # Pre-fix this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   table session_telemetry_user_daily already exists
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
            for table in self.TABLES:
                assert inspect(engine).has_table(table)
            for table, idx in self.INDEXES:
                assert idx in _index_names(engine, table)
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0010Idempotent:
    """Regression lock for bd-5w6jz fix in migration 0010.

    Migration 0010 adds ``stream_id`` and ``stream_name`` to
    ``session_telemetry``. Both columns are declared on the
    ``SessionTelemetry`` ORM model in ``models.py``, so a long-running
    install where ``create_all()`` materialised the post-0010 column shape
    ahead of Alembic has both columns physically present while
    ``alembic_version`` lagged at 0009.
    """

    NEW_COLUMNS = ("stream_id", "stream_name")

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: 0010 is a no-op when stream_id + stream_name already exist."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0010_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0009")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            assert "stream_id" not in cols
            assert "stream_name" not in cols

            # Inject both columns via raw SQL — matches what create_all()
            # would emit from the ``SessionTelemetry`` ORM model.
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN stream_id INTEGER"
                ))
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN stream_name TEXT"
                ))

            cols = _column_names(engine, "session_telemetry")
            assert "stream_id" in cols
            assert "stream_name" in cols

            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0009"
        finally:
            engine.dispose()

        # Pre-fix this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   duplicate column name: stream_id
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            assert "stream_id" in cols
            assert "stream_name" in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0008IfNotExists:
    """Regression lock for bd-5w6jz fix in migration 0008.

    Migration 0008 creates the ``channel_watch_stats_v`` SQL view.
    ``CREATE VIEW`` (without ``IF NOT EXISTS``) raises on a partial-rerun
    where the view was already committed by a prior aborted upgrade. The
    fix changes the DDL to ``CREATE VIEW IF NOT EXISTS``.
    """

    VIEW_NAME = "channel_watch_stats_v"

    def _view_exists(self, engine) -> bool:
        with engine.connect() as conn:
            return conn.execute(text(
                "SELECT 1 FROM sqlite_master "
                f"WHERE type='view' AND name='{self.VIEW_NAME}'"
            )).scalar() is not None

    def test_drifted_sqlite_upgrade_is_idempotent(self, tmp_path):
        """Drifted DB: 0008 is a no-op when the view already exists.

        Setup:
          - upgrade through 0007.
          - manually CREATE the view (matching what a partial-rerun
            committed before aborting on a later step).
          - leave alembic_version at 0007.

        ``alembic upgrade head`` must reach head without raising
        ``OperationalError: view channel_watch_stats_v already exists``.
        """
        import importlib.util

        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0008_drifted.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0007")

        engine = create_engine(db_url, future=True)
        try:
            assert not self._view_exists(engine)

            # Read the view DDL from the migration module itself — keeps
            # the test in lock-step with the source of truth (no risk of
            # the test SQL drifting from the migration's SQL).
            mig_path = (
                Path(database.__file__).resolve().parent
                / "alembic" / "versions"
                / "20260513_1130_0008_channel_watch_stats_v.py"
            )
            spec = importlib.util.spec_from_file_location("mig_0008", mig_path)
            mig_module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mig_module)
            view_sql = mig_module.CHANNEL_WATCH_STATS_V_SQL

            with engine.begin() as conn:
                conn.execute(text(view_sql))
            assert self._view_exists(engine)

            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0007"
        finally:
            engine.dispose()

        # Pre-fix (without ``IF NOT EXISTS``) this raised:
        #   sqlalchemy.exc.OperationalError: (sqlite3.OperationalError)
        #   view channel_watch_stats_v already exists
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self._view_exists(engine)
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# bd-5w6jz smart-bootstrap fast-path
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestSmartBootstrapFastPath:
    """Regression lock for the bd-5w6jz smart-bootstrap fast-path.

    The strategic half of the bd-5w6jz fix: when ``alembic_version`` lags
    head but ``Base.metadata.create_all()`` has already materialised every
    table + column the model declares, ``_bootstrap_alembic`` stamps forward
    instead of running ``upgrade head``. This ends the whack-a-mole
    architecturally — the per-migration idempotency guards on 0003/0004 +
    0006-0010 cover the next-rev case, and the fast-path covers the steady-
    state case where every future migration has columns/tables/indexes
    declared on the ORM that ``create_all()`` will keep racing into the DB
    ahead of the migration timeline.

    Three key invariants:

    1. The fast-path MUST trigger when alembic lags head AND schema matches.
       Without it, the lone unguarded migration in any future release crashes
       startup again.

    2. The fast-path MUST NOT trigger on fresh installs (``current_rev`` is
       unset). A fresh DB needs the actual ``upgrade head`` to create
       everything; stamping at head without running migrations would leave a
       0-table install marked as up-to-date.

    3. (enhancedchannelmanager-nywpw) The fast-path MUST NOT stamp across a
       pending revision that REMOVES a schema object or rows.
       ``_schema_matches_head`` is a subset check and is structurally blind to
       such a revision. Those revisions are replayed individually; everything
       else is still stamped over, so invariant 1 survives for the
       non-destructive majority.
    """

    def test_fast_path_stamps_forward_when_schema_matches(self, tmp_path):
        """alembic at 0005 + schema fully materialised → stamp over the
        non-destructive pending revisions, replay only the destructive ones."""
        from unittest.mock import patch

        from alembic import command

        db_file = tmp_path / "fast_path.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)

        # 1. Fresh upgrade partway through — alembic_version=0005.
        command.upgrade(cfg, "0005")

        # 2. Bring the DB to full head shape via Base.metadata.create_all() —
        # mirrors what init_db's create_all() does on a long-running install
        # where the ORM model has run ahead of the migration timeline.
        engine = create_engine(db_url, future=True)
        try:
            Base = database.Base
            Base.metadata.create_all(bind=engine)

            # create_all() materialises missing TABLES and their columns, but it
            # cannot add a column to a table that already exists at 0005. Post-
            # 0005 migrations that ADD COLUMN to a pre-0005 table (e.g. 0019's
            # auto_creation_rules.match_scope_group_id, GH #298; 0020's
            # normalization_rules.require_delimiter, bd-0emgo.2; 0021's
            # auto_creation_executions.channels_touched, bd-0emgo.4) therefore
            # stay absent after create_all(). To simulate the true "ORM fully
            # ahead of the migration timeline" state this test asserts on, add
            # those columns by hand so the live schema genuinely matches head —
            # exactly what _schema_matches_head must see for the fast-path to
            # engage.
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN match_scope_group_id INTEGER"
                ))
                # 0025 (enhancedchannelmanager-orzck / W1): manual-channel
                # isolation flag on auto_creation_rules — create_all() can't add
                # a column to an already-existing table, so add it by hand so the
                # live schema genuinely matches head for the fast-path.
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN allow_manual_channel_merge BOOLEAN NOT NULL DEFAULT 0"
                ))
                conn.execute(text(
                    "ALTER TABLE normalization_rules "
                    "ADD COLUMN require_delimiter BOOLEAN NOT NULL DEFAULT 0"
                ))
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN channels_touched INTEGER NOT NULL DEFAULT 0"
                ))
                # 0028 (enhancedchannelmanager-e8p1h): advisory run warnings
                # (e.g. disabled normalization groups) on the pre-0005
                # auto_creation_executions table — create_all() can't add a
                # column to an already-existing table, so add it by hand so the
                # live schema genuinely matches head for the fast-path.
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN warnings TEXT"
                ))
                # 0023 (bd-0i2vt.4): credential-freshness + insecure flag on the
                # pre-0005 cloud_storage_targets table — create_all() can't add
                # columns to an existing table, so add them by hand here too.
                conn.execute(text(
                    "ALTER TABLE cloud_storage_targets "
                    "ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 1"
                ))
                conn.execute(text(
                    "ALTER TABLE cloud_storage_targets "
                    "ADD COLUMN token_revoked_at DATETIME"
                ))
                conn.execute(text(
                    "ALTER TABLE cloud_storage_targets "
                    "ADD COLUMN insecure BOOLEAN NOT NULL DEFAULT 0"
                ))
                # 0027 (enhancedchannelmanager-vp1rx / W3): AI-mutation audit
                # actor on the pre-0005 journal_entries table — create_all()
                # can't add a column to an already-existing table, so add it by
                # hand so the live schema genuinely matches head for the
                # fast-path. (_schema_matches_head is column-only, so the
                # accompanying idx_journal_mutation_source index is not required
                # for the match.)
                conn.execute(text(
                    "ALTER TABLE journal_entries "
                    "ADD COLUMN mutation_source VARCHAR(20)"
                ))
                # 0037 (enhancedchannelmanager-uliyr): journal automation
                # marker on the pre-0005 journal_entries table — same
                # create_all() limitation, add the nullable column by hand.
                conn.execute(text(
                    "ALTER TABLE journal_entries "
                    "ADD COLUMN automated_client BOOLEAN"
                ))
                # 0030 (bd-x67qe): refresh-token rotation grace window on the
                # pre-0005 user_sessions table — same create_all() limitation,
                # add both nullable columns by hand.
                conn.execute(text(
                    "ALTER TABLE user_sessions "
                    "ADD COLUMN prior_refresh_token_hash VARCHAR(255)"
                ))
                conn.execute(text(
                    "ALTER TABLE user_sessions "
                    "ADD COLUMN rotated_at DATETIME"
                ))
                # 0031 (enhancedchannelmanager-ti939.1.3): event_sync rule
                # config on the pre-0005 auto_creation_rules table — same
                # create_all() limitation, add the nullable column by hand.
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN event_sync_config TEXT"
                ))
                # 0034 (GH #645 / bead 0vao3): opt-in fold-match-key flag on
                # the pre-0005 auto_creation_rules table — same create_all()
                # limitation, add the NOT NULL boolean by hand.
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN fold_match_key BOOLEAN NOT NULL DEFAULT 0"
                ))
                # 0038 (GH #646 / enhancedchannelmanager-6lhmb): optional
                # inclusive UTC date bounds on rules.
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules ADD COLUMN active_from DATE"
                ))
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules ADD COLUMN active_until DATE"
                ))
                # 0033 (enhancedchannelmanager-7wuhd): persisted event_sync run
                # summary + pure-event_sync kind flag on the pre-0005
                # auto_creation_executions table — create_all() can't add
                # columns to an already-existing table, so add both by hand so
                # the live schema genuinely matches head for the fast-path.
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN event_sync_summary TEXT"
                ))
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN is_event_sync BOOLEAN NOT NULL DEFAULT 0"
                ))
                # 0035 (GH #496 / bead enhancedchannelmanager-wwovg): digest
                # notification account scoping on the pre-0005 (baseline 0001)
                # m3u_digest_settings table — same create_all() limitation,
                # add the nullable column by hand.
                conn.execute(text(
                    "ALTER TABLE m3u_digest_settings "
                    "ADD COLUMN account_ids TEXT"
                ))
                # 0044 (enhancedchannelmanager-04c0u.2): persistent attempt
                # budget on the baseline password-reset table.
                conn.execute(text(
                    "ALTER TABLE password_reset_tokens "
                    "ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
                ))
                # 0045 (enhancedchannelmanager-04c0u.2): account-wide access
                # token invalidation epoch on the baseline users table.
                conn.execute(text(
                    "ALTER TABLE users "
                    "ADD COLUMN auth_epoch INTEGER NOT NULL DEFAULT 0"
                ))
                # 0051 (enhancedchannelmanager-rtst2.4): auditable per-rule
                # outcomes for selected Channel Pipeline executions.
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN selected_rule_outcomes TEXT"
                ))
                # 0053 (enhancedchannelmanager-rtst2.3): optional provider
                # coverage gate on Channel Pipeline rules.
                conn.execute(text(
                    "ALTER TABLE auto_creation_rules "
                    "ADD COLUMN required_provider_ids TEXT"
                ))
                # 0056: create_all() cannot add the classification column to
                # the baseline stream_stats table either.
                conn.execute(text(
                    "ALTER TABLE stream_stats "
                    "ADD COLUMN is_low_bitrate BOOLEAN NOT NULL DEFAULT 0"
                ))
                # 0058 (enhancedchannelmanager-0m06f.6.4): probe download
                # throughput, separate from the media-time bitrate columns.
                conn.execute(text(
                    "ALTER TABLE stream_stats "
                    "ADD COLUMN download_throughput_bps BIGINT"
                ))
                conn.execute(text(
                    "ALTER TABLE stream_stats "
                    "ADD COLUMN bitrate_media_seconds FLOAT"
                ))
                # 0059 (enhancedchannelmanager-0m06f.7.1): per-task
                # generic webhook toggle on the baseline scheduled_tasks.
                conn.execute(text(
                    "ALTER TABLE scheduled_tasks "
                    "ADD COLUMN send_to_webhook BOOLEAN NOT NULL DEFAULT 1"
                ))
                # 0060 (enhancedchannelmanager-0m06f.7.2): M3U digest
                # delivery to generic webhooks.
                conn.execute(text(
                    "ALTER TABLE m3u_digest_settings "
                    "ADD COLUMN send_to_webhook BOOLEAN NOT NULL DEFAULT 0"
                ))
                # 0061 (enhancedchannelmanager-0m06f.6.5): Playback Probe
                # window columns on stream_stats.
                for column_ddl in (
                    "playback_samples TEXT",
                    "playback_seconds INTEGER NOT NULL DEFAULT 0",
                    "playback_discontinuities INTEGER NOT NULL DEFAULT 0",
                    "playback_reconnects INTEGER NOT NULL DEFAULT 0",
                    "playback_start_failures INTEGER NOT NULL DEFAULT 0",
                    "last_playback_probed DATETIME",
                    # 0062: nullable playback-stability flag.
                    "is_unstable BOOLEAN",
                    # 0064 (enhancedchannelmanager-c1r3h, GH #1056): bitrate
                    # sample stall verdict.
                    "is_stalled BOOLEAN NOT NULL DEFAULT 0",
                ):
                    conn.execute(text(
                        f"ALTER TABLE stream_stats ADD COLUMN {column_ddl}"
                    ))
                # 0063 (enhancedchannelmanager-w17a3, GH #1069): M3U digest
                # include patterns, two nullable JSON-text columns.
                conn.execute(text(
                    "ALTER TABLE m3u_digest_settings "
                    "ADD COLUMN include_group_patterns TEXT"
                ))
                conn.execute(text(
                    "ALTER TABLE m3u_digest_settings "
                    "ADD COLUMN include_stream_patterns TEXT"
                ))
                # 0065 (enhancedchannelmanager-hjtln.19): the
                # incomplete-rollback record on the baseline
                # auto_creation_executions table.
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN rollback_incomplete BOOLEAN NOT NULL DEFAULT 0"
                ))
                conn.execute(text(
                    "ALTER TABLE auto_creation_executions "
                    "ADD COLUMN rollback_not_reverted TEXT"
                ))

            # Sanity: alembic_version is still at 0005 (create_all does not
            # touch the version row), but every model table is now present.
            with engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()[0]
            assert rev == "0005"
            assert database._schema_matches_head(engine) is True

            head = database.get_alembic_head_revision()
            assert head != "0005", "test premise: head must be > 0005"

            # 3. Call _bootstrap_alembic. Spy on (but still execute)
            # alembic.command.upgrade so we can see exactly which revisions
            # were run for real versus stamped over.
            import alembic.command as alembic_command

            with patch(
                "alembic.command.upgrade", wraps=alembic_command.upgrade
            ) as mock_upgrade:
                database._bootstrap_alembic(engine)

            # 4a. Only the destructive revisions ran, each targeted by id.
            # A blanket ``upgrade head`` would reopen bd-ax3uj / bd-5w6jz.
            targets = [call.args[1] for call in mock_upgrade.call_args_list]
            # 0047 drops the two sync-target provisioning marker columns. 0052
            # 0066 and 0067 explicitly opt into replay because the schema predicate
            # cannot observe their index-only changes; 0068 does so that its
            # backfill runs when create_all() already built its table.
            assert targets == [
                "0010", "0011", "0012", "0029", "0041", "0044", "0047",
                "0052", "0066", "0067", "0068",
            ], targets
            assert "head" not in targets, (
                "a blanket `upgrade head` re-runs every pending migration — "
                "that is the whack-a-mole the fast-path exists to prevent."
            )

            # 4b. The remaining ~30 pending revisions were stamped over, not
            # run — that is invariant 1 surviving the nywpw narrowing.
            pending_count = len(database._pending_revisions(
                __import__("alembic.script", fromlist=["ScriptDirectory"])
                .ScriptDirectory.from_config(_make_alembic_config(db_url)),
                head, "0005",
            ))
            assert pending_count - len(targets) >= 25, (
                f"only {pending_count - len(targets)} revisions were stamped "
                "over — the fast-path has been narrowed into uselessness."
            )

            with engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()[0]
            assert rev == head, (
                f"alembic_version not stamped to head after fast-path: {rev}"
            )

            # 4c. The destructive revisions genuinely did their work.
            live_tables = set(inspect(engine).get_table_names())
            assert "lookup_tables" not in live_tables, "0041 did not drop"
            assert "ffmpeg_saved_configs" not in live_tables, "0029 did not drop"
        finally:
            engine.dispose()

    def test_fast_path_does_not_trigger_on_fresh_install(self, tmp_path):
        """Empty DB (current_rev=None) → fast-path skipped, upgrade head runs.

        Guards the "stamping a fresh install at head leaves it 0-table"
        regression. The fast-path's ``current_rev and current_rev != head``
        guard must hold.
        """
        from unittest.mock import patch

        db_file = tmp_path / "fresh_install.db"
        db_url = f"sqlite:///{db_file}"
        engine = create_engine(db_url, future=True)
        try:
            # Spy on command.upgrade to verify it WAS called (the fresh path
            # needs it; the fast-path must not steal that call).
            with patch(
                "alembic.command.upgrade",
                wraps=__import__("alembic.command", fromlist=["upgrade"]).upgrade,
            ) as mock_upgrade:
                database._bootstrap_alembic(engine)

            assert mock_upgrade.call_count >= 1, (
                "upgrade head was not called on a fresh install — the "
                "fast-path incorrectly triggered when current_rev was None."
            )

            head = database.get_alembic_head_revision()
            with engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()[0]
            assert rev == head
            # Spot-check a head-revision artifact lands on disk.
            assert inspect(engine).has_table("session_telemetry"), (
                "session_telemetry missing on fresh install — fast-path "
                "stamped without running upgrade head."
            )
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# bd-gsn3r — migration 0011: dispatcharr_username + drop ECM users FK
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0011:
    """Migration 0011 — denormalize Dispatcharr username + drop ECM users FK.

    Stats v2 architectural fix for the namespace-collision bug bd-uqbob
    worked around with an env-var exclude filter. Migration 0011 adds
    ``dispatcharr_username TEXT NULL`` to ``session_telemetry`` and drops
    the FK constraint on ``user_id`` → ``users.id``. Both changes ride
    in one migration because they touch the same column space and SQLite
    batch-mode rebuilds the entire table either way.

    Coverage:
      - Fresh upgrade through 0011 — column exists, FK is gone.
      - Fresh downgrade — column is gone, FK is back.
      - Idempotency on the column-add path (mirrors bd-5w6jz pattern):
        long-running install with ``create_all()`` already added the
        column from the post-0011 ORM model.
      - Idempotency on the FK-drop path: long-running install where the
        smart-bootstrap fast-path stamped through 0011 without dropping
        the FK; re-running the migration must not raise.
    """

    NEW_COLUMN = "dispatcharr_username"

    @staticmethod
    def _user_id_fk(engine) -> list[dict]:
        """Return the FK descriptors on ``session_telemetry.user_id``."""
        fks = inspect(engine).get_foreign_keys("session_telemetry")
        return [
            fk
            for fk in fks
            if "user_id" in (fk.get("constrained_columns") or [])
        ]

    def test_fresh_sqlite_upgrade_through_0011(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0011`` adds the column and drops the FK."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0011_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0011")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            assert self.NEW_COLUMN in cols, (
                f"{self.NEW_COLUMN} missing after upgrade 0011"
            )
            assert self._user_id_fk(engine) == [], (
                "session_telemetry.user_id still has a FK after upgrade 0011 — "
                "the namespace-collision fix did not drop the FK as expected."
            )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0011(self, tmp_path):
        """Downgrade 0011 -> 0010: column gone, FK restored."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0011_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0011")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "session_telemetry")
            assert self._user_id_fk(engine) == []
        finally:
            engine.dispose()

        command.downgrade(cfg, "0010")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            assert self.NEW_COLUMN not in cols, (
                f"{self.NEW_COLUMN} still present after downgrade — "
                "0011's downgrade() did not drop the column."
            )
            fks = self._user_id_fk(engine)
            assert len(fks) == 1, (
                "Downgrade did not restore the user_id FK — "
                f"expected exactly one FK on user_id, got {fks!r}."
            )
            # Also verify the FK target is users.id (not some other
            # accidental reference).
            assert fks[0].get("referred_table") == "users"
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0011Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0011.

    Two drift scenarios:

    1. ``dispatcharr_username`` already added by ``create_all()`` from the
       post-0011 ORM model (long-running install, alembic_version still at
       0010). The column-add half must skip rather than raise
       ``OperationalError: duplicate column name: dispatcharr_username``.

    2. The smart-bootstrap fast-path stamped past 0011 without ever
       running the FK drop (because every model column was already
       present and ``_schema_matches_head`` only checks columns, not
       constraints). A subsequent forced re-run of 0011 must skip the
       column-add but still drop the FK. Conversely if 0011 is re-run
       on a DB where the FK is already absent (e.g. from a previous
       successful run that the alembic_version row didn't capture due
       to a crash mid-stamp), the FK-drop half must skip.

    The migration is structured so that re-running it is safe in any of
    these states — column add and FK drop are independently guarded.
    """

    NEW_COLUMN = "dispatcharr_username"

    def test_drifted_column_already_added(self, tmp_path):
        """create_all()-style drift: column already present pre-0011."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0011_col_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0010")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            assert self.NEW_COLUMN not in cols, (
                "test setup is wrong — dispatcharr_username already at 0010"
            )
            # Inject the column via raw SQL — matches what create_all()
            # would emit from the post-0011 ORM model.
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "dispatcharr_username TEXT"
                ))
            assert self.NEW_COLUMN in _column_names(engine, "session_telemetry")
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0010"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: dispatcharr_username
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "session_telemetry")
            # Even on the drift path the FK must be dropped — that's the
            # second half of the migration and it doesn't depend on the
            # column-add half.
            fks = inspect(engine).get_foreign_keys("session_telemetry")
            user_id_fks = [
                fk
                for fk in fks
                if "user_id" in (fk.get("constrained_columns") or [])
            ]
            assert user_id_fks == [], (
                "user_id FK still present after upgrade head — the FK-drop "
                "half must run even when the column-add half is a no-op."
            )
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_drifted_fk_already_dropped(self, tmp_path):
        """Re-running 0011 against a DB where the FK is already absent.

        Reproduces the smart-bootstrap fast-path stamping past 0011 and
        then a subsequent forced re-run of the migration. The migration
        must skip both halves cleanly without raising.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0011_fk_drift.db'}"
        cfg = _make_alembic_config(db_url)
        # Run all the way through 0011 to drop the FK + add the column.
        command.upgrade(cfg, "0011")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "session_telemetry")
            fks = inspect(engine).get_foreign_keys("session_telemetry")
            user_id_fks = [
                fk
                for fk in fks
                if "user_id" in (fk.get("constrained_columns") or [])
            ]
            assert user_id_fks == [], "test setup is wrong — FK still present"
            # Roll the alembic_version row back to 0010 to simulate the
            # version-row-out-of-sync-with-schema state. Schema stays as
            # it is (column present, FK absent).
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE alembic_version SET version_num = '0010'"
                ))
        finally:
            engine.dispose()

        # Re-run the migration. Both halves must no-op cleanly.
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "session_telemetry")
            fks = inspect(engine).get_foreign_keys("session_telemetry")
            user_id_fks = [
                fk
                for fk in fks
                if "user_id" in (fk.get("constrained_columns") or [])
            ]
            assert user_id_fks == [], (
                "FK reappeared on re-run of 0011 — the FK-drop guard "
                "should have detected the FK is already absent and "
                "skipped the batch rebuild."
            )
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0012 — task_schedules CHECK ck_task_schedules_interval_positive (bd-lbkck)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0012:
    """Migration 0012 — CHECK constraint preventing task_schedules interval/0.

    Defense in depth for the bd-p5b8i scheduling subsystem regression.
    The placeholder bug Bundle H (bd-1weac) fixes wrote ``task_schedules``
    rows with ``schedule_type='interval'`` and ``interval_seconds=0``/``NULL``;
    this migration adds ``ck_task_schedules_interval_positive`` so SQLite
    rejects the bad shape at write time and the bug cannot recur via
    backup-restore or a future code path.

    Coverage:
      - Fresh upgrade through 0012 — constraint exists in the DDL and
        rejects interval/0 INSERTs with IntegrityError.
      - Drift (pre-existing interval/0 rows): the migration's pre-flight
        DELETE repairs the violating rows before the constraint is
        added, so the batch rebuild doesn't fail with IntegrityError on
        bad data.
      - Idempotency (bd-5w6jz pattern): re-running the migration is a
        no-op when the constraint is already present.
    """

    CONSTRAINT_NAME = "ck_task_schedules_interval_positive"

    @staticmethod
    def _constraint_in_ddl(engine) -> bool:
        """True if the constraint name appears in task_schedules' DDL."""
        with engine.connect() as conn:
            ddl = conn.execute(text(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='task_schedules'"
            )).scalar()
        return "ck_task_schedules_interval_positive" in (ddl or "")

    def test_fresh_sqlite_upgrade_through_0012(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0012`` adds the constraint."""
        from alembic import command
        from sqlalchemy.exc import IntegrityError

        db_url = f"sqlite:///{tmp_path / 'mig0012_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            assert self._constraint_in_ddl(engine), (
                "ck_task_schedules_interval_positive missing from DDL "
                "after upgrade 0012 — migration did not add the constraint."
            )
            # SQLite must enforce the constraint at write time. We use a
            # raw connection to bypass ORM defaults and inject the
            # placeholder shape directly.
            with engine.begin() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(text(
                        "INSERT INTO task_schedules "
                        "(task_id, enabled, schedule_type, interval_seconds, "
                        " timezone, created_at, updated_at) "
                        "VALUES ('cleanup', 1, 'interval', 0, 'UTC', "
                        " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                    ))
            # NULL interval_seconds with interval type also blocked.
            with engine.begin() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(text(
                        "INSERT INTO task_schedules "
                        "(task_id, enabled, schedule_type, interval_seconds, "
                        " timezone, created_at, updated_at) "
                        "VALUES ('cleanup', 1, 'interval', NULL, 'UTC', "
                        " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                    ))
            # daily/weekly rows with NULL interval_seconds MUST succeed —
            # the constraint scopes the check to schedule_type='interval'.
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " schedule_time, timezone, created_at, updated_at) "
                    "VALUES ('cleanup', 1, 'daily', NULL, '02:00', 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
            # interval rows with positive interval_seconds MUST succeed.
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " timezone, created_at, updated_at) "
                    "VALUES ('cleanup', 1, 'interval', 3600, 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
        finally:
            engine.dispose()

    def test_drifted_preexisting_interval_zero_row_is_repaired(self, tmp_path):
        """Drift path: pre-existing interval/0 rows repaired pre-add.

        Reproduces the bd-p5b8i scenario where the placeholder bug Bundle H
        is fixing has already written the bad shape into the DB. The
        migration's pre-flight DELETE must remove the violating rows before
        the constraint is added; otherwise the batch rebuild fails with
        IntegrityError on the copy-rows step.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0012_drift.db'}"
        cfg = _make_alembic_config(db_url)
        # Upgrade to 0011 — task_schedules exists, no constraint yet.
        command.upgrade(cfg, "0011")

        engine = create_engine(db_url, future=True)
        try:
            assert not self._constraint_in_ddl(engine), (
                "test setup is wrong — constraint already present at 0011"
            )
            # Inject the placeholder bug rows directly via raw SQL —
            # matches what the pre-Bundle-H code wrote.
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " timezone, created_at, updated_at) "
                    "VALUES ('cleanup', 1, 'interval', 0, 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
                # Also a NULL variant — same bug, slightly different shape.
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " timezone, created_at, updated_at) "
                    "VALUES ('stream_probe', 1, 'interval', NULL, 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
                # A good interval row that MUST survive — defense against
                # an over-aggressive WHERE clause in the pre-flight DELETE.
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " timezone, created_at, updated_at) "
                    "VALUES ('m3u_refresh', 1, 'interval', 3600, 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
                # A daily row with NULL interval_seconds — also MUST
                # survive (the constraint scopes the check to interval).
                conn.execute(text(
                    "INSERT INTO task_schedules "
                    "(task_id, enabled, schedule_type, interval_seconds, "
                    " schedule_time, timezone, created_at, updated_at) "
                    "VALUES ('epg_refresh', 1, 'daily', NULL, '02:00', 'UTC', "
                    " '2026-05-15 19:00:00', '2026-05-15 19:00:00')"
                ))
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0011"
        finally:
            engine.dispose()

        # Pre-fix this would raise IntegrityError on the batch rebuild's
        # row-copy step. The pre-flight DELETE in 0012's upgrade() must
        # remove the two violating rows first.
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self._constraint_in_ddl(engine), (
                "constraint missing after upgrade head on drifted DB — "
                "the migration did not run correctly."
            )
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "SELECT task_id, schedule_type, interval_seconds "
                    "FROM task_schedules ORDER BY task_id"
                )).fetchall()
            # Survivors: m3u_refresh interval/3600 + epg_refresh daily/NULL.
            # Casualties: cleanup interval/0 + stream_probe interval/NULL.
            surviving_ids = {r[0] for r in rows}
            assert surviving_ids == {"epg_refresh", "m3u_refresh"}, (
                f"unexpected surviving rows: {rows!r} — the pre-flight "
                "DELETE should have removed only the two interval/0|NULL "
                "rows and left the good rows alone."
            )
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0012Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0012.

    Re-running the migration against a DB where the constraint is
    already present must be a no-op rather than raising or silently
    duplicating the CHECK in the rebuilt table DDL. Reproduces the
    smart-bootstrap fast-path scenario where the alembic_version row
    gets rolled back but the schema state survives.
    """

    def test_idempotent_when_constraint_already_present(self, tmp_path):
        """Re-running 0012 against an already-constrained DB is a no-op."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0012_idemp.db'}"
        cfg = _make_alembic_config(db_url)
        # Bring schema all the way through 0012 — constraint is now present.
        command.upgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            assert TestMigration0012._constraint_in_ddl(engine), (
                "test setup is wrong — constraint missing after upgrade 0012"
            )
            # Roll alembic_version back to 0011 to simulate the
            # version-row-out-of-sync-with-schema state (smart-bootstrap
            # fast-path crashed mid-stamp, partial rollback, etc.).
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE alembic_version SET version_num = '0011'"
                ))
        finally:
            engine.dispose()

        # Re-run the migration. Must no-op cleanly.
        # Pre-fix the batch rebuild would either raise or duplicate the
        # constraint silently in the rebuilt table definition.
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert TestMigration0012._constraint_in_ddl(engine), (
                "constraint disappeared after re-running 0012 — "
                "the idempotency guard should have skipped the batch "
                "rebuild entirely, leaving the existing constraint intact."
            )
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
            # And the constraint must appear EXACTLY ONCE in the DDL —
            # a buggy re-run that duplicates the constraint via the
            # rebuild would have it appearing twice.
            with engine.connect() as conn:
                ddl = conn.execute(text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='table' AND name='task_schedules'"
                )).scalar()
            assert (ddl or "").count("ck_task_schedules_interval_positive") == 1, (
                "constraint appears more than once in the DDL after "
                "re-running 0012 — the idempotency guard let the batch "
                "rebuild add a duplicate constraint."
            )
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0013 — session_telemetry per-type channel-event counters (bd-ov5vb)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestMigration0013:
    """Migration 0013 — per-type channel-event counters on session_telemetry.

    bd-ov5vb broadens the Stats v2 channel-event ingest to cover every
    event type Dispatcharr emits for channel health (not just
    ``channel_buffering``). The migration adds three INTEGER NOT NULL
    DEFAULT 0 columns:

      - ``reconnect_event_count``
      - ``error_event_count``
      - ``switch_event_count``

    Pre-existing ``buffer_event_count`` is preserved verbatim — pre-bd-ov5vb
    read paths keep working unchanged (the column collapses to 0 on
    installs whose Dispatcharr does not emit ``channel_buffering``,
    which is the truthful posture; that event is rare on real installs).

    Coverage:
      - Fresh upgrade through 0013 — all three new columns exist with
        DEFAULT 0; ``buffer_event_count`` is untouched.
      - Fresh downgrade — the three new columns are gone;
        ``buffer_event_count`` is still present.

    Revision-id history: this migration was originally drafted as 0012
    but bumped to 0013 after rebase to avoid colliding with the
    bd-lbkck ``task_schedules_interval_positive`` migration that landed
    on dev concurrently (also 0012).
    """

    NEW_COLUMNS = ("reconnect_event_count", "error_event_count", "switch_event_count")

    def test_fresh_sqlite_upgrade_through_0013(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0013`` adds the three new columns."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0013_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after upgrade 0013 — migration "
                    f"0013 did not run correctly."
                )
            # buffer_event_count is preserved — pre-bd-ov5vb back-compat.
            assert "buffer_event_count" in cols, (
                "buffer_event_count must be preserved by 0013 for "
                "pre-bd-ov5vb read-path back-compat."
            )
            # Verify NOT NULL DEFAULT 0 via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, _type, notnull, dflt, _pk = col_info[new_col]
                assert notnull == 1, (
                    f"{name} must be NOT NULL; got notnull={notnull}"
                )
                # SQLite returns DEFAULT as a string literal "0".
                assert dflt == "0", (
                    f"{name} must have DEFAULT 0; got dflt={dflt!r}"
                )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0013(self, tmp_path):
        """Downgrade 0013 -> 0012: the three new columns are dropped."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0013_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"test setup is wrong — {new_col} missing post-upgrade"
                )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"{new_col} still present after downgrade — 0013's "
                    f"downgrade() did not drop the column."
                )
            # buffer_event_count must survive the downgrade.
            assert "buffer_event_count" in cols, (
                "buffer_event_count must survive downgrade — it was never "
                "added or dropped by 0013."
            )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0013Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0013.

    Three drift scenarios:

    1. All three new columns already present via ``create_all()`` from
       the post-0013 ORM model (long-running install, alembic_version
       still at 0012). The upgrade must early-return without raising
       ``OperationalError: duplicate column name``.

    2. ONE of the three columns already present (partial drift —
       e.g. the migration crashed mid-run after one ADD COLUMN
       succeeded). The upgrade must add the remaining two without
       raising on the already-present one.

    3. TWO of the three columns already present (alternate partial
       drift). The upgrade must add the third without raising on the
       other two.

    Each column's ADD is independently guarded so any subset of
    drifted columns is safe to re-encounter.
    """

    NEW_COLUMNS = ("reconnect_event_count", "error_event_count", "switch_event_count")

    def test_drifted_all_three_columns_already_added(self, tmp_path):
        """create_all()-style drift: all three columns present pre-0013."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0013_full_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"test setup is wrong — {new_col} already at 0012"
                )
            # Inject all three columns via raw SQL — matches what
            # create_all() would emit from the post-0013 ORM model.
            with engine.begin() as conn:
                for new_col in self.NEW_COLUMNS:
                    conn.execute(text(
                        f"ALTER TABLE session_telemetry ADD COLUMN "
                        f"{new_col} INTEGER NOT NULL DEFAULT 0"
                    ))
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0012"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: reconnect_event_count
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_drifted_partial_one_column_present(self, tmp_path):
        """Partial drift: only ``reconnect_event_count`` already present."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0013_partial_one.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "reconnect_event_count INTEGER NOT NULL DEFAULT 0"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns even "
                    f"when other targets are already present."
                )
        finally:
            engine.dispose()

    def test_drifted_partial_two_columns_present(self, tmp_path):
        """Partial drift: ``error_event_count`` and ``switch_event_count``
        already present; only ``reconnect_event_count`` is missing.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0013_partial_two.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0012")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "error_event_count INTEGER NOT NULL DEFAULT 0"
                ))
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "switch_event_count INTEGER NOT NULL DEFAULT 0"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade"
                )
        finally:
            engine.dispose()


# Migration 0015 — session_telemetry_provider_daily event counter columns (bd-d0ha9)

@pytest.mark.integration
class TestMigration0015:
    """Migration 0015 — reconnect/error/switch event counters on the rollup table.

    bd-d0ha9 extends the nightly rollup to surface the three per-type
    channel-event counters that migration 0013 (bd-ov5vb) added to
    ``session_telemetry`` but did not carry forward into the rollup table
    ``session_telemetry_provider_daily``.

    Three new INTEGER NOT NULL DEFAULT 0 columns:

      - ``reconnect_event_count``
      - ``error_event_count``
      - ``switch_event_count``

    Pre-existing columns (``buffer_event_count``, ``bytes_delta_sum``,
    ``watch_seconds``) are preserved verbatim — this migration is additive only.

    Coverage:
      - Fresh upgrade through 0014 — all three new columns exist with
        DEFAULT 0 on ``session_telemetry_provider_daily``.
      - Fresh downgrade — the three new columns are gone;
        ``buffer_event_count`` is still present.
    """

    NEW_COLUMNS = ("reconnect_event_count", "error_event_count", "switch_event_count")

    def test_fresh_sqlite_upgrade_through_0015(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0014`` adds three new columns to the
        rollup table."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0015_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after upgrade 0014 — migration "
                    f"0014 did not run correctly."
                )
            # buffer_event_count is preserved — pre-bd-d0ha9 back-compat.
            assert "buffer_event_count" in cols, (
                "buffer_event_count must be preserved by 0014 for "
                "pre-bd-d0ha9 read-path back-compat."
            )
            # Verify NOT NULL DEFAULT 0 via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry_provider_daily)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, _type, notnull, dflt, _pk = col_info[new_col]
                assert notnull == 1, (
                    f"{name} must be NOT NULL; got notnull={notnull}"
                )
                # SQLite returns DEFAULT as a string literal "0".
                assert dflt == "0", (
                    f"{name} must have DEFAULT 0; got dflt={dflt!r}"
                )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0015(self, tmp_path):
        """Downgrade 0014 -> 0013: the three new columns are dropped from
        the rollup table."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0015_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"test setup is wrong — {new_col} missing post-upgrade"
                )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"{new_col} still present after downgrade — 0014's "
                    f"downgrade() did not drop the column."
                )
            # buffer_event_count must survive the downgrade.
            assert "buffer_event_count" in cols, (
                "buffer_event_count must survive downgrade — it was never "
                "added or dropped by 0014."
            )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0015Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0015.

    Three drift scenarios mirror the 0013 idempotency tests:

    1. All three new rollup columns already present via ``create_all()``
       from the post-0014 ORM model (long-running install, alembic_version
       still at 0013). The upgrade must early-return without raising
       ``OperationalError: duplicate column name``.

    2. ONE of the three columns already present (partial drift).
       The upgrade must add the remaining two.

    3. TWO of the three columns already present (alternate partial drift).
       The upgrade must add the third.
    """

    NEW_COLUMNS = ("reconnect_event_count", "error_event_count", "switch_event_count")

    def test_drifted_all_three_columns_already_added(self, tmp_path):
        """create_all()-style drift: all three columns present pre-0014."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0015_full_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"test setup is wrong — {new_col} already at 0013"
                )
            # Inject all three columns via raw SQL — matches what
            # create_all() would emit from the post-0014 ORM model.
            with engine.begin() as conn:
                for new_col in self.NEW_COLUMNS:
                    conn.execute(text(
                        f"ALTER TABLE session_telemetry_provider_daily "
                        f"ADD COLUMN {new_col} INTEGER NOT NULL DEFAULT 0"
                    ))
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0013"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: reconnect_event_count
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_drifted_partial_one_column_present(self, tmp_path):
        """Partial drift: only ``reconnect_event_count`` already present."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0015_partial_one.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry_provider_daily "
                    "ADD COLUMN reconnect_event_count INTEGER NOT NULL DEFAULT 0"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns even "
                    f"when other targets are already present."
                )
        finally:
            engine.dispose()

    def test_drifted_partial_two_columns_present(self, tmp_path):
        """Partial drift: ``error_event_count`` and ``switch_event_count``
        already present; only ``reconnect_event_count`` is missing.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0015_partial_two.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0013")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry_provider_daily "
                    "ADD COLUMN error_event_count INTEGER NOT NULL DEFAULT 0"
                ))
                conn.execute(text(
                    "ALTER TABLE session_telemetry_provider_daily "
                    "ADD COLUMN switch_event_count INTEGER NOT NULL DEFAULT 0"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry_provider_daily")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade"
                )
        finally:
            engine.dispose()


# Migration 0016 — session_telemetry Emby user attribution columns (bd-k026g)

@pytest.mark.integration
class TestMigration0016:
    """Migration 0016 — Emby user attribution columns on ``session_telemetry``.

    bd-k026g is the schema substrate for the Emby user attribution epic
    (parent ``enhancedchannelmanager-2cenq``). ECM only sees the
    Dispatcharr stream session's IP; when users watch via an Emby server
    all stream pulls collapse to a single "Emby server" identity in
    Stats. The Emby integration cross-references each live Emby session
    against ECM's active streams and persists the resolved user via two
    new NULLABLE TEXT columns on ``session_telemetry``:

      - ``emby_user_id`` (TEXT NULL — Emby user IDs are GUIDs, not ints)
      - ``emby_user_name`` (TEXT NULL — denormalized at write time)

    Pre-existing columns (``user_id``, ``dispatcharr_username``,
    ``provider_id``, ``channel_id``, ``buffer_event_count``, the three
    per-type event counters from migration 0013, ``stream_id``,
    ``stream_name``) are preserved verbatim — this migration is
    additive only.

    Coverage:
      - Fresh upgrade through 0016 — both new columns exist as TEXT NULL;
        ``dispatcharr_username`` is untouched.
      - Fresh downgrade — both new columns are gone;
        ``dispatcharr_username`` is still present.
    """

    NEW_COLUMNS = ("emby_user_id", "emby_user_name")

    def test_fresh_sqlite_upgrade_through_0016(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0016`` adds the two new columns."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0016")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after upgrade 0016 — migration "
                    f"0016 did not run correctly."
                )
            # dispatcharr_username is preserved — pre-bd-k026g back-compat
            # (the per-row writer maintains both Dispatcharr and Emby
            # attribution side-by-side; both columns are populated for
            # Emby-mediated streams and surface independently in Stats).
            assert "dispatcharr_username" in cols, (
                "dispatcharr_username must be preserved by 0016 — the "
                "Emby attribution columns are additive, not a rename."
            )
            # Verify NULLABLE TEXT via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE (notnull=0); got notnull={notnull}"
                )
                # SQLAlchemy ``sa.Text()`` renders as ``TEXT`` in SQLite.
                assert col_type == "TEXT", (
                    f"{name} must be TEXT; got type={col_type!r}"
                )
                # No DEFAULT for nullable text columns.
                assert dflt is None, (
                    f"{name} must have no DEFAULT; got dflt={dflt!r}"
                )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0016(self, tmp_path):
        """Downgrade 0016 -> 0015: the two new columns are dropped."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0016")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"test setup is wrong — {new_col} missing post-upgrade"
                )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"{new_col} still present after downgrade — 0016's "
                    f"downgrade() did not drop the column."
                )
            # dispatcharr_username must survive the downgrade.
            assert "dispatcharr_username" in cols, (
                "dispatcharr_username must survive downgrade — it was never "
                "added or dropped by 0016."
            )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0016Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0016.

    Three drift scenarios mirror the 0013 / 0015 idempotency tests
    scaled to the two-column shape:

    1. Both new columns already present via ``create_all()`` from the
       post-0016 ORM model (long-running install, alembic_version still
       at 0015). The upgrade must early-return without raising
       ``OperationalError: duplicate column name``.

    2. ONE of the two columns already present (partial drift — e.g.
       the migration crashed mid-run after one ADD COLUMN succeeded,
       or a manual ALTER added one column ahead of the migration).
       The upgrade must add the remaining one without raising on the
       already-present one.

    Each column's ADD is independently guarded so any subset of
    drifted columns is safe to re-encounter.
    """

    NEW_COLUMNS = ("emby_user_id", "emby_user_name")

    def test_drifted_both_columns_already_added(self, tmp_path):
        """create_all()-style drift: both columns present pre-0016."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_full_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"test setup is wrong — {new_col} already at 0015"
                )
            # Inject both columns via raw SQL — matches what
            # create_all() would emit from the post-0016 ORM model.
            with engine.begin() as conn:
                for new_col in self.NEW_COLUMNS:
                    conn.execute(text(
                        f"ALTER TABLE session_telemetry ADD COLUMN "
                        f"{new_col} TEXT"
                    ))
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0015"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: emby_user_id
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_drifted_partial_emby_user_id_present(self, tmp_path):
        """Partial drift: only ``emby_user_id`` already present."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_partial_id.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "emby_user_id TEXT"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns even "
                    f"when other targets are already present."
                )
        finally:
            engine.dispose()

    def test_drifted_partial_emby_user_name_present(self, tmp_path):
        """Partial drift: only ``emby_user_name`` already present."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_partial_name.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0015")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE session_telemetry ADD COLUMN "
                    "emby_user_name TEXT"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns even "
                    f"when other targets are already present."
                )
        finally:
            engine.dispose()

    def test_round_trip_up_down_up(self, tmp_path):
        """Round-trip: upgrade 0016, downgrade to 0015, re-upgrade to 0016.

        Covers the rollback/re-apply path: a migration that breaks on
        re-apply after a downgrade is the hardest mistake to catch in
        a fresh-DB test. Both columns must reappear after the second
        upgrade with their NULLABLE TEXT shape intact.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0016_round_trip.db'}"
        cfg = _make_alembic_config(db_url)

        # Up.
        command.upgrade(cfg, "0016")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
        finally:
            engine.dispose()

        # Down.
        command.downgrade(cfg, "0015")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols
        finally:
            engine.dispose()

        # Up again — re-apply after downgrade must work.
        command.upgrade(cfg, "0016")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after re-upgrade — the migration "
                    f"must be re-appliable after a downgrade."
                )
            # Verify the shape held across the round-trip.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, _dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE after round-trip"
                )
                assert col_type == "TEXT", (
                    f"{name} must be TEXT after round-trip"
                )
        finally:
            engine.dispose()


# Migration 0017 — session_telemetry Plex + Jellyfin user attribution columns (bd-r5f0c.1)

@pytest.mark.integration
class TestMigration0017:
    """Migration 0017 — Plex + Jellyfin user attribution columns on ``session_telemetry``.

    bd-r5f0c.1 is the schema substrate for the Plex + Jellyfin user
    attribution epic (parent ``enhancedchannelmanager-r5f0c``), at
    parity with the shipped Emby attribution (migration 0016, bd-k026g,
    parent epic ``enhancedchannelmanager-2cenq``). ECM only sees the
    Dispatcharr stream session's IP; when users watch via a Plex or
    Jellyfin server all stream pulls collapse to a single "Plex server"
    / "Jellyfin server" identity in Stats. The Plex (W2) and Jellyfin
    (W3) integrations cross-reference each live upstream session
    against ECM's active streams and persist the resolved user via four
    new NULLABLE TEXT columns on ``session_telemetry``:

      - ``plex_user_id`` (TEXT NULL — Plex serves user IDs as strings
        in ``/sessions``; staying aligned with the Emby TEXT choice)
      - ``plex_user_name`` (TEXT NULL — denormalized at write time)
      - ``jellyfin_user_id`` (TEXT NULL — Jellyfin user IDs are GUIDs,
        same as Emby since Jellyfin forked from Emby)
      - ``jellyfin_user_name`` (TEXT NULL — denormalized at write time)

    Pre-existing columns (every column carried through 0016 — including
    the Emby pair ``emby_user_id`` / ``emby_user_name``) are preserved
    verbatim — this migration is additive only.

    Coverage:
      - Fresh upgrade through 0017 — all four new columns exist as
        TEXT NULL; ``dispatcharr_username`` and the Emby pair are
        untouched.
      - Fresh downgrade — all four new columns are gone; the Emby
        pair and ``dispatcharr_username`` are still present.
    """

    NEW_COLUMNS = (
        "plex_user_id",
        "plex_user_name",
        "jellyfin_user_id",
        "jellyfin_user_name",
    )

    def test_fresh_sqlite_upgrade_through_0017(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0017`` adds the four new columns."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0017_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0017")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after upgrade 0017 — migration "
                    f"0017 did not run correctly."
                )
            # dispatcharr_username and the Emby pair are preserved —
            # pre-bd-r5f0c.1 back-compat (the per-row writer maintains
            # Dispatcharr + Emby + Plex + Jellyfin attribution side-by-
            # side; each upstream populates its own pair for the
            # matching mediated streams, and the columns surface
            # independently in Stats).
            assert "dispatcharr_username" in cols, (
                "dispatcharr_username must be preserved by 0017 — the "
                "Plex + Jellyfin attribution columns are additive, not "
                "a rename."
            )
            assert "emby_user_id" in cols, (
                "emby_user_id must be preserved by 0017 — the Plex + "
                "Jellyfin attribution columns are additive, not a "
                "replacement for the Emby pair."
            )
            assert "emby_user_name" in cols, (
                "emby_user_name must be preserved by 0017 — the Plex + "
                "Jellyfin attribution columns are additive, not a "
                "replacement for the Emby pair."
            )
            # Verify NULLABLE TEXT via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE (notnull=0); got notnull={notnull}"
                )
                # SQLAlchemy ``sa.Text()`` renders as ``TEXT`` in SQLite.
                assert col_type == "TEXT", (
                    f"{name} must be TEXT; got type={col_type!r}"
                )
                # No DEFAULT for nullable text columns.
                assert dflt is None, (
                    f"{name} must have no DEFAULT; got dflt={dflt!r}"
                )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0017(self, tmp_path):
        """Downgrade 0017 -> 0016: the four new columns are dropped."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0017_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0017")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"test setup is wrong — {new_col} missing post-upgrade"
                )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0016")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"{new_col} still present after downgrade — 0017's "
                    f"downgrade() did not drop the column."
                )
            # The Emby pair and dispatcharr_username must survive the
            # downgrade — they were never added or dropped by 0017.
            assert "dispatcharr_username" in cols, (
                "dispatcharr_username must survive downgrade — it was "
                "never added or dropped by 0017."
            )
            assert "emby_user_id" in cols, (
                "emby_user_id must survive downgrade — it was added by "
                "0016, not by 0017."
            )
            assert "emby_user_name" in cols, (
                "emby_user_name must survive downgrade — it was added "
                "by 0016, not by 0017."
            )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0017Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0017.

    Drift scenarios mirror the 0016 idempotency tests scaled to the
    four-column shape:

    1. All four new columns already present via ``create_all()`` from
       the post-0017 ORM model (long-running install, alembic_version
       still at 0016). The upgrade must early-return without raising
       ``OperationalError: duplicate column name``.

    2. ONE of the four columns already present (partial drift — e.g.
       the migration crashed mid-run after one ADD COLUMN succeeded,
       or a manual ALTER added one column ahead of the migration).
       The upgrade must add the remaining three without raising on the
       already-present one. We exercise each of the four columns
       individually as the "already present" one — each ADD is
       independently guarded so any subset of drifted columns is safe
       to re-encounter.
    """

    NEW_COLUMNS = (
        "plex_user_id",
        "plex_user_name",
        "jellyfin_user_id",
        "jellyfin_user_name",
    )

    def test_drifted_all_columns_already_added(self, tmp_path):
        """create_all()-style drift: all four columns present pre-0017."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0017_full_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0016")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"test setup is wrong — {new_col} already at 0016"
                )
            # Inject all four columns via raw SQL — matches what
            # create_all() would emit from the post-0017 ORM model.
            with engine.begin() as conn:
                for new_col in self.NEW_COLUMNS:
                    conn.execute(text(
                        f"ALTER TABLE session_telemetry ADD COLUMN "
                        f"{new_col} TEXT"
                    ))
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0016"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: plex_user_id
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    @pytest.mark.parametrize("drifted_col", [
        "plex_user_id",
        "plex_user_name",
        "jellyfin_user_id",
        "jellyfin_user_name",
    ])
    def test_drifted_single_column_present(self, tmp_path, drifted_col):
        """Partial drift: exactly one of the four columns already present.

        Each of the four columns is exercised individually as the
        already-drifted one — the per-column guard must add the
        remaining three without raising on the present one.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / f'mig0017_partial_{drifted_col}.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0016")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE session_telemetry ADD COLUMN "
                    f"{drifted_col} TEXT"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns "
                    f"even when {drifted_col} is already present."
                )
        finally:
            engine.dispose()

    def test_round_trip_up_down_up(self, tmp_path):
        """Round-trip: upgrade 0017, downgrade to 0016, re-upgrade to 0017.

        Covers the rollback/re-apply path: a migration that breaks on
        re-apply after a downgrade is the hardest mistake to catch in
        a fresh-DB test. All four columns must reappear after the
        second upgrade with their NULLABLE TEXT shape intact.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0017_round_trip.db'}"
        cfg = _make_alembic_config(db_url)

        # Up.
        command.upgrade(cfg, "0017")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
        finally:
            engine.dispose()

        # Down.
        command.downgrade(cfg, "0016")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols
        finally:
            engine.dispose()

        # Up again — re-apply after downgrade must work.
        command.upgrade(cfg, "0017")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after re-upgrade — the migration "
                    f"must be re-appliable after a downgrade."
                )
            # Verify the shape held across the round-trip.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, _dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE after round-trip"
                )
                assert col_type == "TEXT", (
                    f"{name} must be TEXT after round-trip"
                )
        finally:
            engine.dispose()


# =============================================================================
# Migration 0018 — session_telemetry multi-viewer attribution columns (bd-r5f0c.9)


@pytest.mark.integration
class TestMigration0018:
    """Migration 0018 — multi-viewer attribution columns on ``session_telemetry``.

    bd-r5f0c.9 (parent epic ``enhancedchannelmanager-r5f0c``) is the
    schema substrate for the multi-viewer attribution model. Media
    servers (Emby / Plex / Jellyfin) are transcoding proxies: N
    upstream viewers share ONE ECM-side client (the server itself).
    Pre-bd-r5f0c.9 the writer captured only the most-recent viewer
    (``_tiebreak_most_recent``) and discarded the rest, so operators
    with multiple concurrent viewers on the same channel saw only one
    name. This migration adds three new NULLABLE TEXT columns to
    persist the FULL viewer list per source as JSON-encoded
    ``[{"user_id", "user_name"}, ...]``:

      - ``emby_viewers``
      - ``plex_viewers``
      - ``jellyfin_viewers``

    Pre-existing columns (the 0016 Emby pair + the 0017 Plex/Jellyfin
    quartet + every other column carried through prior migrations) are
    preserved verbatim — this migration is additive only. The legacy
    singular ``*_user_name`` columns continue to carry position 0 of
    the corresponding viewer list (most-recent viewer) for back-compat
    with Stats v2 aggregations and the pre-W5 frontend.

    Coverage:
      - Fresh upgrade through 0018 — all three new columns exist as
        TEXT NULL; every prior column (0016 Emby pair, 0017 Plex /
        Jellyfin quartet, dispatcharr_username) is untouched.
      - Fresh downgrade — all three new columns are gone; everything
        prior to 0018 still present.
    """

    NEW_COLUMNS = (
        "emby_viewers",
        "plex_viewers",
        "jellyfin_viewers",
    )

    def test_fresh_sqlite_upgrade_through_0018(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0018`` adds the three new columns."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0018_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0018")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after upgrade 0018 — migration "
                    f"0018 did not run correctly."
                )
            # All prior attribution columns + dispatcharr_username are
            # preserved — bd-r5f0c.9 is additive, not a replacement.
            for prior in (
                "dispatcharr_username",
                "emby_user_id", "emby_user_name",
                "plex_user_id", "plex_user_name",
                "jellyfin_user_id", "jellyfin_user_name",
            ):
                assert prior in cols, (
                    f"{prior} must be preserved by 0018 — the multi-"
                    f"viewer columns are additive."
                )
            # Verify NULLABLE TEXT via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE (notnull=0); got notnull={notnull}"
                )
                assert col_type == "TEXT", (
                    f"{name} must be TEXT; got type={col_type!r}"
                )
                assert dflt is None, (
                    f"{name} must have no DEFAULT; got dflt={dflt!r}"
                )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0018(self, tmp_path):
        """Downgrade 0018 -> 0017: the three new columns are dropped."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0018_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0018")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"test setup is wrong — {new_col} missing post-upgrade"
                )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0017")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"{new_col} still present after downgrade — 0018's "
                    f"downgrade() did not drop the column."
                )
            # Everything 0017 added must survive downgrade.
            for prior in (
                "dispatcharr_username",
                "emby_user_id", "emby_user_name",
                "plex_user_id", "plex_user_name",
                "jellyfin_user_id", "jellyfin_user_name",
            ):
                assert prior in cols, (
                    f"{prior} must survive downgrade — it was never "
                    f"added or dropped by 0018."
                )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0018Idempotent:
    """Regression lock for bd-5w6jz idempotency on migration 0018.

    Drift scenarios mirror the 0017 idempotency tests:

    1. All three new columns already present via ``create_all()`` from
       the post-0018 ORM model. The upgrade must early-return without
       raising ``OperationalError: duplicate column name``.

    2. ONE of the three columns already present (partial drift — the
       migration crashed mid-run after one ADD COLUMN succeeded, or a
       manual ALTER added one column ahead of the migration). The
       upgrade must add the remaining two without raising on the
       already-present one.
    """

    NEW_COLUMNS = (
        "emby_viewers",
        "plex_viewers",
        "jellyfin_viewers",
    )

    def test_drifted_all_columns_already_added(self, tmp_path):
        """create_all()-style drift: all three columns present pre-0018."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0018_full_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0017")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols, (
                    f"test setup is wrong — {new_col} already at 0017"
                )
            with engine.begin() as conn:
                for new_col in self.NEW_COLUMNS:
                    conn.execute(text(
                        f"ALTER TABLE session_telemetry ADD COLUMN "
                        f"{new_col} TEXT"
                    ))
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0017"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: emby_viewers
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    @pytest.mark.parametrize("drifted_col", [
        "emby_viewers",
        "plex_viewers",
        "jellyfin_viewers",
    ])
    def test_drifted_single_column_present(self, tmp_path, drifted_col):
        """Partial drift: exactly one of the three columns already present.

        Each of the three columns is exercised individually as the
        already-drifted one — the per-column guard must add the
        remaining two without raising on the present one.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / f'mig0018_partial_{drifted_col}.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0017")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE session_telemetry ADD COLUMN "
                    f"{drifted_col} TEXT"
                ))
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after partial-drift upgrade — "
                    f"the per-column guard must add absent columns "
                    f"even when {drifted_col} is already present."
                )
        finally:
            engine.dispose()

    def test_round_trip_up_down_up(self, tmp_path):
        """Round-trip: upgrade 0018, downgrade to 0017, re-upgrade to 0018.

        Covers the rollback/re-apply path: a migration that breaks on
        re-apply after a downgrade is the hardest mistake to catch in
        a fresh-DB test. All three columns must reappear after the
        second upgrade with their NULLABLE TEXT shape intact.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0018_round_trip.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0018")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols
        finally:
            engine.dispose()

        command.downgrade(cfg, "0017")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col not in cols
        finally:
            engine.dispose()

        command.upgrade(cfg, "0018")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "session_telemetry")
            for new_col in self.NEW_COLUMNS:
                assert new_col in cols, (
                    f"{new_col} missing after re-upgrade — the migration "
                    f"must be re-appliable after a downgrade."
                )
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(session_telemetry)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            for new_col in self.NEW_COLUMNS:
                _, name, col_type, notnull, _dflt, _pk = col_info[new_col]
                assert notnull == 0, (
                    f"{name} must be NULLABLE after round-trip"
                )
                assert col_type == "TEXT", (
                    f"{name} must be TEXT after round-trip"
                )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestMigration0019:
    """Migration 0019 — explicit ``match_scope_group_id`` on ``auto_creation_rules``.

    GH #298 (bd-kncun): adds a single NULLABLE INTEGER column so a rule can
    pin the group its merge lookups are scoped to, independent of any action's
    target group. NULL (the default for every existing row) preserves prior
    behavior exactly — no backfill, no NOT NULL, no server default.

    Coverage:
      - Fresh upgrade through 0019 — column exists as INTEGER NULL; every prior
        auto_creation_rules column (the 0002 ``match_scope_target_group`` flag,
        ``orphan_action``, the 0005 quality columns) is untouched.
      - Fresh downgrade — the column is gone; everything prior survives.
      - Idempotency (bd-5w6jz) — column already present via create_all() drift
        does not raise ``OperationalError: duplicate column name``.
      - Round-trip up/down/up — re-appliable after a downgrade.
    """

    NEW_COLUMN = "match_scope_group_id"

    def test_fresh_sqlite_upgrade_through_0019(self, tmp_path):
        """Fresh DB: ``alembic upgrade 0019`` adds the nullable column."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0019_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0019")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "auto_creation_rules")
            assert self.NEW_COLUMN in cols, (
                f"{self.NEW_COLUMN} missing after upgrade 0019 — migration "
                f"0019 did not run correctly."
            )
            # Prior auto_creation_rules columns are preserved — additive only.
            for prior in (
                "match_scope_target_group",
                "orphan_action",
                "quality_tie_break_order",
                "quality_m3u_tie_break_enabled",
            ):
                assert prior in cols, (
                    f"{prior} must be preserved by 0019 — the scope-group "
                    f"column is additive."
                )
            # Verify NULLABLE INTEGER with no DEFAULT via PRAGMA.
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(auto_creation_rules)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            _, name, col_type, notnull, dflt, _pk = col_info[self.NEW_COLUMN]
            assert notnull == 0, (
                f"{name} must be NULLABLE (notnull=0); got notnull={notnull}"
            )
            assert col_type == "INTEGER", (
                f"{name} must be INTEGER; got type={col_type!r}"
            )
            assert dflt is None, (
                f"{name} must have no DEFAULT; got dflt={dflt!r}"
            )
        finally:
            engine.dispose()

    def test_fresh_sqlite_downgrade_from_0019(self, tmp_path):
        """Downgrade 0019 -> 0018: the new column is dropped."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0019_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0019")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "auto_creation_rules"), (
                "test setup is wrong — column missing post-upgrade"
            )
        finally:
            engine.dispose()

        command.downgrade(cfg, "0018")

        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "auto_creation_rules")
            assert self.NEW_COLUMN not in cols, (
                f"{self.NEW_COLUMN} still present after downgrade — 0019's "
                f"downgrade() did not drop the column."
            )
            # The 0002 flag must survive — it is unrelated to this migration.
            assert "match_scope_target_group" in cols, (
                "match_scope_target_group must survive downgrade — it was "
                "never added or dropped by 0019."
            )
        finally:
            engine.dispose()

    def test_drifted_column_already_added(self, tmp_path):
        """create_all()-style drift: column already present pre-0019.

        Long-running install where ``create_all()`` materialised the post-0019
        ORM column ahead of Alembic. The guarded upgrade must early-return
        rather than raising ``OperationalError: duplicate column name``.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0019_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0018")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN not in _column_names(engine, "auto_creation_rules"), (
                "test setup is wrong — column already at 0018"
            )
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE auto_creation_rules ADD COLUMN "
                    f"{self.NEW_COLUMN} INTEGER"
                ))
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == "0018"
        finally:
            engine.dispose()

        # Pre-fix this would raise:
        #   OperationalError: duplicate column name: match_scope_group_id
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "auto_creation_rules")
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchone()
            assert row is not None and row[0] == database.get_alembic_head_revision()
        finally:
            engine.dispose()

    def test_round_trip_up_down_up(self, tmp_path):
        """Round-trip: upgrade 0019, downgrade to 0018, re-upgrade to 0019.

        A migration that breaks on re-apply after a downgrade is the hardest
        mistake to catch in a fresh-DB test. The column must reappear with its
        NULLABLE INTEGER shape intact.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0019_round_trip.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0019")
        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN in _column_names(engine, "auto_creation_rules")
        finally:
            engine.dispose()

        command.downgrade(cfg, "0018")
        engine = create_engine(db_url, future=True)
        try:
            assert self.NEW_COLUMN not in _column_names(engine, "auto_creation_rules")
        finally:
            engine.dispose()

        command.upgrade(cfg, "0019")
        engine = create_engine(db_url, future=True)
        try:
            cols = _column_names(engine, "auto_creation_rules")
            assert self.NEW_COLUMN in cols, (
                f"{self.NEW_COLUMN} missing after re-upgrade — the migration "
                f"must be re-appliable after a downgrade."
            )
            with engine.connect() as conn:
                rows = conn.execute(text(
                    "PRAGMA table_info(auto_creation_rules)"
                )).fetchall()
            col_info = {r[1]: r for r in rows}
            _, name, col_type, notnull, _dflt, _pk = col_info[self.NEW_COLUMN]
            assert notnull == 0, f"{name} must be NULLABLE after round-trip"
            assert col_type == "INTEGER", f"{name} must be INTEGER after round-trip"
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0041 — drop lookup_tables (bead enhancedchannelmanager-70u0r.1)
# ---------------------------------------------------------------------------


class TestMigration0041:
    """Migration 0041 — DESTRUCTIVE drop of ``lookup_tables``.

    Policy decision D2 on epic 70u0r retired the Lookup Tables feature outright
    (UI, CRUD router, ``LookupTable`` model, the ``|lookup:<table>`` template
    pipe, and this table). The destination shipped as a reachable Settings page
    in v0.16.0 through v0.18.0, so an upgrading instance may hold rows — which
    is why this migration dumps them to JSON beside the database before
    dropping, and why every assertion about the dump matters.

    Coverage:
      - Fresh upgrade head — table and its ``idx_lookup_table_name`` index gone.
      - Populated upgrade — rows are written to
        ``<db_dir>/lookup_tables_dropped_0041.json`` before the drop, including
        a row whose ``entries`` is not valid JSON.
      - Empty upgrade — no dump file is left behind (nothing was lost).
      - Downgrade — table and index reappear with the baseline shape, EMPTY
        (the rows are unrecoverable; that is the accepted, documented cost).
      - Idempotency — a DB whose table already vanished (``create_all`` drift)
        upgrades without raising ``no such table``.
      - Round-trip up/down/up.
    """

    TABLE = "lookup_tables"
    INDEX = "idx_lookup_table_name"
    DUMP = "lookup_tables_dropped_0041.json"

    BASELINE_COLUMNS = {
        "id", "name", "description", "entries", "created_at", "updated_at",
    }

    @staticmethod
    def _seed(db_url: str) -> None:
        """Insert two rows: one well-formed, one with unparseable ``entries``."""
        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO lookup_tables "
                    "(name, description, entries, created_at, updated_at) "
                    "VALUES (:n, :d, :e, :c, :u)"
                ), {
                    "n": "teams", "d": "NFL long names",
                    "e": json.dumps({"KC": "Kansas City Chiefs"}),
                    "c": "2026-05-20 10:00:00", "u": "2026-05-20 10:00:00",
                })
                conn.execute(text(
                    "INSERT INTO lookup_tables "
                    "(name, description, entries, created_at, updated_at) "
                    "VALUES (:n, :d, :e, :c, :u)"
                ), {
                    "n": "corrupt", "d": None, "e": "{not valid json",
                    "c": "2026-06-01 08:00:00", "u": "2026-06-01 08:00:00",
                })
        finally:
            engine.dispose()

    def test_fresh_upgrade_head_drops_table_and_index(self, tmp_path):
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_fresh.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "head")

        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE), (
                f"{self.TABLE} must be gone after upgrade head — 0041 drops it."
            )
            assert self.INDEX not in _index_names(engine, self.TABLE)
        finally:
            engine.dispose()

    @pytest.mark.docs_content
    def test_populated_upgrade_dumps_rows_before_dropping(self, tmp_path, caplog):
        """The rows the migration deletes are written out first.

        This is the safety net for an operator who upgrades without reading the
        upgrade note. If it regresses, a populated instance loses data silently.
        """
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_populated.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0040")
        self._seed(db_url)

        command.upgrade(cfg, "0041")

        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE)
        finally:
            engine.dispose()

        dump = tmp_path / self.DUMP
        assert dump.exists(), (
            f"{self.DUMP} must be written beside the DB before the drop — "
            f"without it a populated instance loses operator-authored data "
            f"with no trace."
        )
        payload = json.loads(dump.read_text(encoding="utf-8"))
        assert payload["revision"] == "0041"
        assert payload["table"] == self.TABLE
        by_name = {row["name"]: row for row in payload["rows"]}
        assert set(by_name) == {"teams", "corrupt"}
        assert by_name["teams"]["entries"] == {"KC": "Kansas City Chiefs"}
        assert by_name["teams"]["entries_raw"] is None
        assert by_name["teams"]["description"] == "NFL long names"
        # A row whose entries never parsed must still survive into the dump.
        assert by_name["corrupt"]["entries"] is None
        assert by_name["corrupt"]["entries_raw"] == "{not valid json"
        guide = "docs/user_guide/epg/lookup-tables-retired.md"
        assert guide in caplog.text
        assert "docs/user_guide/upgrade-notes.md" not in caplog.text
        assert (Path(__file__).resolve().parents[3] / guide).is_file()

    def test_empty_upgrade_writes_no_dump(self, tmp_path):
        """Nothing lost → no stray file in the operator's config directory."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_empty.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0040")
        command.upgrade(cfg, "0041")

        assert not (tmp_path / self.DUMP).exists(), (
            "An empty table must not produce a dump file."
        )

    def test_downgrade_recreates_baseline_shape_but_not_rows(self, tmp_path):
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_downgrade.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0040")
        self._seed(db_url)
        command.upgrade(cfg, "0041")
        command.downgrade(cfg, "0040")

        engine = create_engine(db_url, future=True)
        try:
            inspector = inspect(engine)
            assert inspector.has_table(self.TABLE), (
                "downgrade must recreate the table so the schema is reversible."
            )
            assert _column_names(engine, self.TABLE) == self.BASELINE_COLUMNS
            assert self.INDEX in _index_names(engine, self.TABLE), (
                f"{self.INDEX} must be recreated by the downgrade."
            )
            with engine.connect() as conn:
                count = conn.execute(
                    text(f"SELECT COUNT(*) FROM {self.TABLE}")
                ).scalar()
            assert count == 0, (
                "downgrade restores the SCHEMA only — the rows are gone, and "
                "this assertion documents that so nobody mistakes the down "
                "migration for a recovery path."
            )
        finally:
            engine.dispose()

    def test_upgrade_is_idempotent_when_table_already_absent(self, tmp_path):
        """create_all drift: the model is gone, so the table may already be."""
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_drift.db'}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0040")

        engine = create_engine(db_url, future=True)
        try:
            with engine.begin() as conn:
                conn.execute(text(f"DROP TABLE {self.TABLE}"))
        finally:
            engine.dispose()

        command.upgrade(cfg, "0041")  # must not raise "no such table"

        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE)
        finally:
            engine.dispose()

    def test_round_trip_up_down_up(self, tmp_path):
        from alembic import command

        db_url = f"sqlite:///{tmp_path / 'mig0041_round_trip.db'}"
        cfg = _make_alembic_config(db_url)

        command.upgrade(cfg, "0041")
        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE)
        finally:
            engine.dispose()

        command.downgrade(cfg, "0040")
        engine = create_engine(db_url, future=True)
        try:
            assert inspect(engine).has_table(self.TABLE)
        finally:
            engine.dispose()

        command.upgrade(cfg, "0041")
        engine = create_engine(db_url, future=True)
        try:
            assert not inspect(engine).has_table(self.TABLE), (
                "0041 must be re-appliable after a downgrade."
            )
            assert self.INDEX not in _index_names(engine, self.TABLE)
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# enhancedchannelmanager-nywpw — the fast path must not stamp past a
# destructive pending revision
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestFastPathDestructiveRevisions:
    """Regression lock for enhancedchannelmanager-nywpw.

    OBSERVED IN PRODUCTION 2026-07-30: deploying revision 0041 (drop
    ``lookup_tables``) logged ``Running stamp_revision 0040 -> 0041``.
    ``alembic_version`` read 0041 while ``lookup_tables`` was still physically
    present, and 0041's pre-drop row dump — the safety net for exactly the
    instances that hold operator-authored rows — never ran.

    Cause: the bd-5w6jz fast path stamps forward whenever
    ``_schema_matches_head`` is true, and that predicate is structurally blind
    to a drop-only revision. Every ``Base.metadata`` artifact is present
    *precisely because* the pending migration's whole job is to remove
    something the model no longer declares.

    These tests reproduce the real scenario: a DB stamped one revision behind
    head whose live schema fully covers the model shape, with a drop-only
    revision pending.
    """

    TABLE = "lookup_tables"
    DUMP_BASENAME = "lookup_tables_dropped_0041.json"

    @staticmethod
    def _seed_lookup_rows(engine, count: int = 3) -> None:
        now = datetime.utcnow().isoformat(sep=" ")
        with engine.begin() as conn:
            for i in range(count):
                conn.execute(
                    text(
                        "INSERT INTO lookup_tables "
                        "(name, description, entries, created_at, updated_at) "
                        "VALUES (:n, :d, :e, :c, :u)"
                    ),
                    {
                        "n": f"table_{i}",
                        "d": f"operator-authored table {i}",
                        "e": json.dumps({f"k{i}": f"v{i}"}),
                        "c": now,
                        "u": now,
                    },
                )

    def _db_at_0040_matching_head(self, tmp_path):
        """Upgrade a scratch DB to 0040 — the pre-0041 production shape.

        The scenario under test is "``alembic_version`` lags, a DESTRUCTIVE
        revision is pending, and the physical schema nonetheless satisfies
        ``_schema_matches_head``". 0041 only *removes* ``lookup_tables``, which
        head's models no longer declare, so 0040 reproduced that on its own —
        until a later revision ADDED a column, at which point 0040 stopped
        covering the model shape and the premise silently evaporated.

        So the drift forward is now explicit: every table and nullable column
        head's models declare that 0040 does not have is added here, which is
        exactly the long-running-install shape ``create_all()`` produces and
        exactly what ``_schema_matches_head`` inspects. Kept generic for the
        same reason the revision literals below are head-agnostic — pinning
        specific artifacts made every later migration break this test.
        """
        from alembic import command
        from sqlalchemy import text as sa_text

        from models import Base

        db_file = tmp_path / "journal.db"
        db_url = f"sqlite:///{db_file}"
        command.upgrade(_make_alembic_config(db_url), "0040")

        engine = create_engine(db_url, future=True)
        try:
            inspector = inspect(engine)
            live_tables = set(inspector.get_table_names())
            with engine.begin() as conn:
                for table in Base.metadata.sorted_tables:
                    if table.name not in live_tables:
                        table.create(conn)
                        live_tables.add(table.name)
                        continue
                    present = {
                        col["name"]
                        for col in inspector.get_columns(table.name)
                    }
                    for column in table.columns:
                        if column.name in present:
                            continue
                        if not column.nullable and column.server_default is None:
                            continue
                        default_sql = ""
                        if column.server_default is not None:
                            default_sql = f" DEFAULT {column.server_default.arg}"
                        nullability_sql = "" if column.nullable else " NOT NULL"
                        conn.execute(sa_text(
                            f'ALTER TABLE "{table.name}" ADD COLUMN '
                            f'"{column.name}" {column.type.compile(engine.dialect)}'
                            f"{nullability_sql}{default_sql}"
                        ))
        finally:
            engine.dispose()
        return db_file, db_url

    def test_pending_drop_only_revision_is_not_stamped_over(self, tmp_path):
        """0040 + schema-matches-head + pending 0041 → 0041 actually runs."""
        db_file, db_url = self._db_at_0040_matching_head(tmp_path)
        engine = create_engine(db_url, future=True)
        try:
            # Test premise: the table the pending revision drops is present,
            # and the fast-path predicate nonetheless says "schema matches".
            assert inspect(engine).has_table(self.TABLE)
            assert database._schema_matches_head(engine) is True, (
                "test premise broken: _schema_matches_head must be True at "
                "0040 for this to reproduce the production bug."
            )
            # Head-agnostic on purpose: the scenario is "0041 is PENDING and is
            # drop-only", not "0041 happens to be the newest revision". Pinning
            # the literal made every later migration break this test.
            head = database.get_alembic_head_revision()
            assert database.get_current_schema_revision(engine) == "0040", (
                "test premise: the DB must sit at 0040 with 0041 pending."
            )
            assert head >= "0041", (
                f"test premise: head must include the drop revision, got {head}"
            )

            database._bootstrap_alembic(engine)

            rev = database.get_current_schema_revision(engine)
            assert rev == head, f"alembic_version should be at head, got {rev}"
            assert not inspect(engine).has_table(self.TABLE), (
                "lookup_tables is still present — the fast path stamped past "
                "the drop-only revision 0041 instead of running it "
                "(enhancedchannelmanager-nywpw)."
            )
        finally:
            engine.dispose()

    def test_row_dump_safety_net_runs_on_a_populated_instance(self, tmp_path):
        """The instances with rows to lose are the ones that need the dump."""
        db_file, db_url = self._db_at_0040_matching_head(tmp_path)
        engine = create_engine(db_url, future=True)
        try:
            self._seed_lookup_rows(engine, count=3)
            assert database._schema_matches_head(engine) is True

            database._bootstrap_alembic(engine)

            assert not inspect(engine).has_table(self.TABLE)
        finally:
            engine.dispose()

        dump = db_file.parent / self.DUMP_BASENAME
        assert dump.exists(), (
            f"0041's pre-drop row dump was never written to {dump} — the "
            "safety net is absent on exactly the instances that have rows "
            "to lose (enhancedchannelmanager-nywpw)."
        )
        payload = json.loads(dump.read_text())
        assert payload["revision"] == "0041"
        assert payload["table"] == self.TABLE
        assert [row["name"] for row in payload["rows"]] == [
            "table_0", "table_1", "table_2",
        ]
        assert payload["rows"][1]["entries"] == {"k1": "v1"}

    def test_downgrade_path_remains_usable_after_bootstrap(self, tmp_path):
        """The documented rollback path works after a bootstrap that ran 0041.

        NOTE: this test is deliberately *not* red-first. The bead
        (enhancedchannelmanager-nywpw) lists "``alembic downgrade 0040`` on a
        stamped instance tries to CREATE a table that already exists and
        fails" as consequence 2. That is inaccurate for 0041 specifically —
        its ``downgrade()`` is inspect-guarded and returns early when the
        table is present, so a stamped-not-run instance silently no-ops rather
        than crashing. The consequence is real for the general case (an
        unguarded drop revision), not for this one. Kept as a forward lock on
        0041's round-trip through the bootstrap path.
        """
        from alembic import command

        db_file, db_url = self._db_at_0040_matching_head(tmp_path)
        engine = create_engine(db_url, future=True)
        try:
            database._bootstrap_alembic(engine)
        finally:
            engine.dispose()

        command.downgrade(_make_alembic_config(db_url), "0040")

        engine = create_engine(db_url, future=True)
        try:
            assert inspect(engine).has_table(self.TABLE), (
                "downgrade to 0040 did not recreate lookup_tables"
            )
        finally:
            engine.dispose()

    def test_fast_path_still_skips_non_destructive_pending_revisions(self, tmp_path):
        """The fix NARROWS the fast path — it does not remove it.

        From 0040, destructive revisions 0041, 0044 and 0047 are pending, plus
        the explicit replay markers of index-only 0052, 0066 and 0067 and of
        backfilling 0068. All must execute by id, never
        through a blanket ``upgrade head`` that re-runs the whole pending range
        (which would reopen bd-ax3uj / bd-5w6jz).
        """
        from unittest.mock import patch

        import alembic.command as alembic_command

        _db_file, db_url = self._db_at_0040_matching_head(tmp_path)
        engine = create_engine(db_url, future=True)
        try:
            with patch(
                "alembic.command.upgrade", wraps=alembic_command.upgrade
            ) as mock_upgrade:
                database._bootstrap_alembic(engine)

            targets = [call.args[1] for call in mock_upgrade.call_args_list]
            assert targets == ["0041", "0044", "0047", "0052", "0066", "0067", "0068"], (
                "expected targeted upgrades to 0041, 0044, 0047, 0052, 0066, 0067 and 0068, "
                f"got {targets}"
            )
        finally:
            engine.dispose()


@pytest.mark.integration
class TestDestructiveRevisionDetection:
    """Pins the destructive-revision detector against the real revision set."""

    def test_detects_exactly_the_known_destructive_revisions(self):
        from alembic.script import ScriptDirectory

        cfg = _make_alembic_config("sqlite:///:memory:")
        script_dir = ScriptDirectory.from_config(cfg)
        pending = database._pending_revisions(script_dir, "0041", "0001")
        flagged = [s.revision for s in pending if database._revision_is_destructive(s)]
        assert flagged == ["0010", "0011", "0012", "0029", "0041"], flagged

    def test_prose_about_ddl_in_a_docstring_is_not_a_drop(self, tmp_path):
        """Docstrings routinely *describe* DDL; that must not flag a revision.

        Load-bearing, not theoretical: without docstring stripping, revisions
        0008, 0023, 0024, 0039 and 0040 all flag as destructive purely on
        prose (e.g. 0011's "SQLite has no ``ALTER TABLE DROP CONSTRAINT``"),
        which would drag five extra migrations into every replay.
        """
        prose = tmp_path / "prose_only.py"
        prose.write_text(
            '"""This revision explains that SQLite cannot DROP COLUMN.\n\n'
            'It also mentions DROP TABLE and DELETE FROM in passing.\n"""\n\n'
            "def upgrade():\n"
            '    """We would DROP INDEX here if SQLite allowed it."""\n'
            "    op.add_column('t', None)\n"
        )

        class _S:
            revision = "9999"
            path = str(prose)

        assert database._revision_is_destructive(_S()) is False

    def test_unparseable_revision_module_fails_safe(self, tmp_path):
        """A module the scanner cannot parse must be treated as destructive."""
        bad = tmp_path / "broken_revision.py"
        bad.write_text("def upgrade(:\n    pass\n")

        class _FakeScript:
            revision = "9999"
            path = str(bad)

        assert database._revision_is_destructive(_FakeScript()) is True

    def test_explicit_marker_overrides_the_scanner(self, tmp_path):
        marker_true = tmp_path / "marker_true.py"
        marker_true.write_text("destructive = True\n\ndef upgrade():\n    pass\n")
        marker_false = tmp_path / "marker_false.py"
        marker_false.write_text(
            "destructive = False\n\n"
            "def upgrade():\n"
            "    op.drop_table('x')\n"
        )

        class _S:
            def __init__(self, path):
                self.revision = "9999"
                self.path = str(path)

        assert database._revision_is_destructive(_S(marker_true)) is True
        assert database._revision_is_destructive(_S(marker_false)) is False


@pytest.mark.integration
class TestStampedPastDropSelfHeal:
    """Self-heal for the population the pre-fix fast path already broke.

    Reproduces the live instance's state exactly (verified 2026-07-30 against
    ``ecm-ecm-1``): ``alembic_version = '0041'`` while ``lookup_tables`` AND
    all four revision-0029 tables are still physically present. On such an
    install ``current_rev == head``, so the fast path never fires and
    ``upgrade head`` is a no-op — without this heal the drops would never
    happen and ``alembic_version`` would assert a schema state that is not
    true, forever.
    """

    LEFTOVER_0029 = (
        "ffmpeg_saved_configs",
        "playlist_profiles",
        "publish_configurations",
        "publish_history",
    )

    def _stamped_past_db(self, tmp_path):
        """Upgrade to 0028, then STAMP to head — the pre-fix fast-path result."""
        from alembic import command

        db_file = tmp_path / "journal.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)
        # Everything up to (but not including) the first table-drop revision.
        command.upgrade(cfg, "0028")
        # Now stamp straight to head, exactly as the pre-nywpw fast path did.
        command.stamp(cfg, "0041")
        return db_file, db_url

    def test_heals_lookup_tables_and_writes_the_dump(self, tmp_path, caplog):
        db_file, db_url = self._stamped_past_db(tmp_path)
        engine = create_engine(db_url, future=True)
        try:
            # Test premise: the live-instance state.
            assert database.get_current_schema_revision(engine) == "0041"
            live = set(inspect(engine).get_table_names())
            assert "lookup_tables" in live
            assert set(self.LEFTOVER_0029).issubset(live)

            TestFastPathDestructiveRevisions._seed_lookup_rows(engine, count=2)

            database._bootstrap_alembic(engine)

            live = set(inspect(engine).get_table_names())
            assert "lookup_tables" not in live, (
                "stamped-past 0041 was not healed — alembic_version still "
                "lies about the physical schema (enhancedchannelmanager-nywpw)."
            )
            assert not set(self.LEFTOVER_0029).intersection(live), (
                "stamped-past 0029 was not healed: "
                f"{sorted(set(self.LEFTOVER_0029).intersection(live))}"
            )
            # The version row must be restored, not left at a predecessor.
            # Compared against head rather than a literal so a later migration
            # does not break a test that is about the HEAL, not the revision id.
            assert database.get_current_schema_revision(engine) == (
                database.get_alembic_head_revision()
            )
        finally:
            engine.dispose()

        dump = db_file.parent / "lookup_tables_dropped_0041.json"
        assert dump.exists(), (
            "the heal must run 0041's own upgrade() so its pre-drop row dump "
            "fires — that safety net is the whole point for populated instances."
        )
        assert len(json.loads(dump.read_text())["rows"]) == 2
        assert "docs/user_guide/epg/lookup-tables-retired.md" in caplog.text
        assert "docs/user_guide/upgrade-notes.md" not in caplog.text

    def test_heal_is_a_noop_on_a_correctly_migrated_install(self, tmp_path):
        """Steady state must not stamp, upgrade, or log an error."""
        from unittest.mock import patch

        from alembic import command

        db_file = tmp_path / "journal.db"
        db_url = f"sqlite:///{db_file}"
        command.upgrade(_make_alembic_config(db_url), "head")

        engine = create_engine(db_url, future=True)
        try:
            with patch("alembic.command.stamp") as mock_stamp:
                database._heal_stamped_past_drops(
                    _make_alembic_config(db_url),
                    command,
                    __import__("alembic.script", fromlist=["ScriptDirectory"])
                    .ScriptDirectory.from_config(_make_alembic_config(db_url)),
                    engine,
                    "0041",
                )
            assert mock_stamp.call_count == 0, (
                "the heal touched alembic_version on a healthy install"
            )
        finally:
            engine.dispose()

    def test_heal_skips_revisions_that_are_not_yet_applied(self, tmp_path):
        """Tables present + revision NOT applied → normal upgrade path owns it."""
        from unittest.mock import patch

        from alembic import command

        db_file = tmp_path / "journal.db"
        db_url = f"sqlite:///{db_file}"
        cfg = _make_alembic_config(db_url)
        command.upgrade(cfg, "0028")

        engine = create_engine(db_url, future=True)
        try:
            assert inspect(engine).has_table("lookup_tables")
            with patch("alembic.command.stamp") as mock_stamp:
                database._heal_stamped_past_drops(
                    cfg,
                    command,
                    __import__("alembic.script", fromlist=["ScriptDirectory"])
                    .ScriptDirectory.from_config(cfg),
                    engine,
                    "0028",
                )
            assert mock_stamp.call_count == 0
            assert inspect(engine).has_table("lookup_tables")
        finally:
            engine.dispose()
