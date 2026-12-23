"""
SQLite database setup for the Journal feature.
Uses SQLAlchemy with async support via aiosqlite.
"""
import ast
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config import CONFIG_DIR
# ``Base`` lives in a standalone module (``db_base``) so model modules can
# import it without cycling through ``database`` itself. Re-exported below
# so existing ``from database import Base`` call sites keep working. See
# bead wlvxh.
from db_base import Base
from log_utils import redact_exception, redact_exception_text

logger = logging.getLogger(__name__)

# Database file location
JOURNAL_DB_FILE = CONFIG_DIR / "journal.db"

# Alembic config location. Bead bd-c5wf5 introduced Alembic as the migration
# system; see ``docs/database_migrations.md``.
ALEMBIC_INI_PATH = Path(__file__).resolve().parent / "alembic.ini"

# Engine and session factory (initialized on startup)
_engine = None
_SessionLocal = None

# Track whether we've logged PRAGMA state at least once so the startup log is
# informative without spamming once-per-connection lines.
_pragma_logged = False

# --- WAL-growth backstop (bd-12hxn / GH #473) ----------------------------
# The startup ``_wal_checkpoint_truncate`` (bd-ej995 / GH #274) only bounds the
# WAL at boot. DURING a long run the passive auto-checkpoint that SQLite would
# normally fire every ``wal_autocheckpoint`` pages gets STARVED whenever a
# reader (e.g. the stats poller) holds a read transaction across the checkpoint
# window — exactly the GH #274 pinned-reader pathology — so the -wal can grow
# without bound until the next restart truncates it. Under the GH #473 memory
# spike that unbounded growth compounds the disk/swap pressure that corrupted
# journal.db.
#
# We bound it per-connection with two cheap PRAGMA levers (no new background
# task lifecycle to own/test):
#
#   * ``journal_size_limit`` caps how many bytes of WAL are RETAINED after a
#     checkpoint reclaims it. Without a limit SQLite keeps the WAL file at its
#     high-water mark (it only ever truncates on an explicit TRUNCATE
#     checkpoint), so a single growth spike leaves the file large for the rest
#     of the run. With the limit, an ordinary auto-checkpoint shrinks the file
#     back to the cap. This does NOT fight the boot TRUNCATE checkpoint —
#     TRUNCATE still takes the WAL to zero; the limit only governs the retained
#     size of incremental checkpoints during the run.
#   * ``wal_autocheckpoint`` sets the page threshold at which a committing
#     connection attempts a PASSIVE checkpoint. SQLite's default is 1000 pages
#     (~4 MB at the default 4 KB page size). We keep that default frequency —
#     lowering it would checkpoint more often (more contention with readers),
#     raising it would let the WAL run further between checkpoints. 1000 is a
#     well-tuned default; we set it explicitly so the value is visible and
#     can't drift if a future SQLite changes its default.
#
# 64 MiB cap: comfortably above normal steady-state WAL (a few MB), well below
# the 1.4 GB GH #274 incident and the multi-GB pressure of GH #473. A reader
# that pins the WAL can still let it grow past the cap transiently (the cap is
# enforced at checkpoint time, and a pinned reader blocks the checkpoint) — but
# the moment the reader releases, the next checkpoint reclaims back to the cap
# instead of leaving the file at its spike high-water mark.
WAL_JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024  # 64 MiB
WAL_AUTOCHECKPOINT_PAGES = 1000  # SQLite default; set explicitly for visibility


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    """Apply SQLite PRAGMAs on every new connection.

    Set at connection time because SQLite PRAGMAs are per-connection, not
    per-database. Without this, `journal_mode` defaults to rollback journal
    (which serializes readers vs writers → `database is locked` errors under
    concurrent probe/task/HTTP load) and `foreign_keys=OFF` (which silently
    ignores FK constraints declared in models.py → orphan rows).

    SQLite-only: guarded by dialect check so this is a no-op for non-SQLite
    engines if the backend is ever swapped.

    In-memory databases (`:memory:`) cannot use WAL mode, so we skip
    journal_mode for them but still enforce foreign keys.
    """
    global _pragma_logged

    # Identify SQLite connections. The sqlite3 DB-API module exposes
    # `Connection` objects from the stdlib `sqlite3` package; non-SQLite
    # drivers will not match, so we stay safe for future engine swaps.
    try:
        import sqlite3
        if not isinstance(dbapi_connection, sqlite3.Connection):
            return
    except Exception:
        return

    cursor = dbapi_connection.cursor()
    try:
        # Detect in-memory DB — WAL mode requires a file on disk. Tests using
        # `sqlite:///:memory:` expose the database via a connection with no
        # backing file; `PRAGMA database_list` returns an empty `file` column
        # for those.
        is_memory = False
        try:
            cursor.execute("PRAGMA database_list")
            rows = cursor.fetchall()
            # rows like (seq, name, file). Main DB is first.
            if rows and len(rows[0]) >= 3:
                main_file = rows[0][2]
                if not main_file:
                    is_memory = True
        except Exception:
            # If we can't determine, fall through and attempt WAL — SQLite
            # will return the actual mode we land in.
            pass

        resulting_mode = None
        if not is_memory:
            cursor.execute("PRAGMA journal_mode=WAL")
            row = cursor.fetchone()
            if row is not None:
                resulting_mode = row[0]

            # WAL-growth backstop (bd-12hxn / GH #473). Only meaningful for
            # file-backed WAL databases — in-memory DBs have no WAL file to
            # bound. ``journal_size_limit`` returns the previous limit; we do
            # not act on it. Setting these per-connection (rather than once on
            # the main connection) ensures every pooled/probe/task connection
            # shares the same checkpoint policy.
            cursor.execute(
                "PRAGMA journal_size_limit=%d" % WAL_JOURNAL_SIZE_LIMIT_BYTES
            )
            cursor.execute(
                "PRAGMA wal_autocheckpoint=%d" % WAL_AUTOCHECKPOINT_PAGES
            )

        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")

        if not _pragma_logged:
            logger.info(
                "[DATABASE] SQLite PRAGMAs applied: journal_mode=%s synchronous=NORMAL "
                "foreign_keys=ON journal_size_limit=%d wal_autocheckpoint=%d (memory=%s)",
                resulting_mode or "memory",
                WAL_JOURNAL_SIZE_LIMIT_BYTES,
                WAL_AUTOCHECKPOINT_PAGES,
                is_memory,
            )
            _pragma_logged = True
    finally:
        cursor.close()


def get_database_url() -> str:
    """Get the SQLite database URL."""
    return f"sqlite:///{JOURNAL_DB_FILE}"


# Canary list for the post-upgrade self-heal check in ``_bootstrap_alembic``.
# Each entry guards against a specific class of pre-Alembic-stamping bug
# (bd-fwpzw): users whose ``alembic_version`` was stamped at HEAD by an older
# bootstrap path even though their physical schema is still at the baseline.
# In that state ``alembic upgrade head`` is a no-op and the missing post-
# baseline DDL never lands. We probe for at least one column from migration
# 0002 and one index from migration 0004 so any divergence between the version
# row and the actual schema fails the canary and triggers self-heal.
#
# Keep this list short — 2-3 entries that prove the most-recent migrations ran.
# Adding a canary per migration is overkill; cross-cutting failure of one
# representative artifact is enough to know the version row is lying.
_BOOTSTRAP_CANARIES = (
    # Migration 0002 — column missed by the original pre-Alembic stamping bug
    # (the production 500 reported in bd-fwpzw).
    {"kind": "column", "table": "auto_creation_rules", "name": "match_scope_target_group"},
    # Migration 0004 — index added on top of the baseline journal_entries table.
    {"kind": "index", "table": "journal_entries", "name": "idx_journal_batch_id"},
)


_ASCII_UPPER_TO_LOWER = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz",
)


def _sqlite_fold_name(name: str) -> str:
    """Fold a table, column or index name the way SQLite compares it.

    SQLite matches these names case-insensitively, but folds only the ASCII
    letters A-Z (bead enhancedchannelmanager-lqfds.3). ``str.lower`` folds more
    than that: it turns the Kelvin sign (U+212A) into a plain ``k``, so a table
    SQLite treats as distinct would match a model table. Every schema check
    compares names through this helper so it agrees with SQLite both ways.
    """
    return name.translate(_ASCII_UPPER_TO_LOWER)


def _sqlite_column_names(conn, table: str) -> set[str]:
    """Column names of ``table``, folded with :func:`_sqlite_fold_name`.

    Compare a lower-case ASCII name against the result. ``PRAGMA table_info``
    itself resolves ``table`` the way SQLite does (bead lqfds.6).
    """
    return {
        _sqlite_fold_name(row[1])
        for row in conn.execute(text(f'PRAGMA table_info("{table}")')).fetchall()
    }


def _missing_canaries(engine) -> list[dict]:
    """Return canaries from ``_BOOTSTRAP_CANARIES`` not present in ``engine``.

    A canary whose TABLE is absent is not missing (bead
    enhancedchannelmanager-lqfds.1). The canary detects one state: a table that
    exists at the baseline shape under a version row claiming head. An absent
    table cannot be in that state, and ``Base.metadata.create_all`` in
    ``init_db`` creates it whole, at the model shape, right after this bootstrap.
    ``_assert_schema_matches_models`` then checks the result.

    The absent case is real: the standard backup artifact drops
    ``journal_entries`` (audit history is not configuration) and keeps
    ``alembic_version`` at head. Counting the absent table as a missing index
    reset the version to the baseline and replayed every migration over a
    head-shaped schema. Migration 0002's ``batch_alter_table`` then failed with
    a ``CircularDependencyError``, so a same-build legacy restore returned 500.
    """
    missing: list[dict] = []
    with engine.connect() as conn:
        # Folded: SQLite table names are case-insensitive, so a table named
        # JOURNAL_ENTRIES is journal_entries and must still be checked. Column
        # and index names below fold the same way.
        present_tables = {
            _sqlite_fold_name(row[0])
            for row in conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )).fetchall()
        }
        for canary in _BOOTSTRAP_CANARIES:
            if _sqlite_fold_name(canary["table"]) not in present_tables:
                continue
            if canary["kind"] == "column":
                rows = conn.execute(text(
                    f"PRAGMA table_info({canary['table']})"
                )).fetchall()
                names = {_sqlite_fold_name(row[1]) for row in rows}
                if _sqlite_fold_name(canary["name"]) not in names:
                    missing.append(canary)
            elif canary["kind"] == "index":
                rows = conn.execute(text(
                    f"PRAGMA index_list({canary['table']})"
                )).fetchall()
                # PRAGMA index_list returns (seq, name, unique, origin, partial).
                names = {_sqlite_fold_name(row[1]) for row in rows}
                if _sqlite_fold_name(canary["name"]) not in names:
                    missing.append(canary)
    return missing


def _wal_checkpoint_truncate(engine) -> None:
    """Run ``PRAGMA wal_checkpoint(TRUNCATE)`` against the journal DB.

    Long-running installs accumulate a sizeable ``journal.db-wal`` (GH #274
    reported 1.4 GB+) when the SQLite checkpointer has not been able to merge
    pages into the main DB file — typically because some connection has kept a
    read transaction open across the would-be checkpoint window. A bloated
    WAL slows EVERY subsequent connection's first read because SQLite walks
    the WAL to satisfy the read; the symptom that motivated bd-ej995 is the
    v0.16.0 ``normalize_names → normalization_group_ids`` migration timing
    out the Docker health check.

    Calling ``wal_checkpoint(TRUNCATE)`` at startup — before bootstrap reads
    or migrations write — forces the WAL contents into the main file and
    then truncates the WAL to zero bytes, so the migration timeline runs
    against a clean baseline. Pattern lifted from
    ``backend/routers/backup.py:_create_backup_zip`` (the backup path
    already does this so the zipped DB is self-contained).

    Failure mode (file lock, disk full, read-only filesystem): log a WARN
    and continue. The boot path is more valuable than the optimization;
    bootstrap will still run, just against the same bloated WAL the user
    is already living with. The warning surfaces in the operator's logs so
    they can investigate.
    """
    # Logging file size before/after WAL checkpoint gives operators visible
    # evidence the optimization ran. SQLite stores the WAL alongside the
    # main DB file with a ``-wal`` suffix; not all environments have a WAL
    # file (e.g. fresh installs whose first connection has not yet promoted
    # to WAL mode), so handle the missing-file case as zero bytes.
    wal_path = Path(f"{JOURNAL_DB_FILE}-wal")
    try:
        size_before = wal_path.stat().st_size if wal_path.exists() else 0
        with engine.connect() as conn:
            # PRAGMA wal_checkpoint(TRUNCATE) returns a row
            # ``(busy, log, checkpointed)``. ``busy=1`` means SQLite could
            # not acquire the exclusive WAL lock — typically because some
            # other connection still holds a reader open — and the WAL was
            # NOT fully truncated. Treat that as a partial outcome and log
            # a WARN so an operator can investigate; falling back to INFO
            # would hide the GH #274 disease vector (pinned reader keeps
            # WAL bloated even after the "checkpoint ran" log).
            row = conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)")).fetchone()
            conn.commit()
        busy = row[0] if row else 0
        size_after = wal_path.stat().st_size if wal_path.exists() else 0
        # Convert to MB for human readability — a 1.4 GB WAL printed as
        # bytes is a hard number to eyeball.
        mb_before = size_before / (1024 * 1024)
        mb_after = size_after / (1024 * 1024)
        if busy:
            logger.warning(
                "[DATABASE] WAL checkpoint: %.1f MB -> %.1f MB (incomplete -- WAL busy)",
                mb_before,
                mb_after,
            )
        else:
            logger.info(
                "[DATABASE] WAL checkpoint: %.1f MB -> %.1f MB",
                mb_before,
                mb_after,
            )
    except Exception as e:
        # Non-fatal: bootstrap still runs against the bloated WAL. Matches
        # the backup.py pattern's WARN-and-continue posture.
        logger.warning(
            "[DATABASE] WAL checkpoint failed (non-fatal): %s", redact_exception_text(e)
        )


# --- Mid-run periodic PASSIVE checkpoint (bd-xjlxj / GH #473) --------------
# DECISION (code-verified, see bead xjlxj): the bead's primary approach
# assumed the ~10s stats poller (BandwidthTracker) holds a pinned read
# transaction across the poll interval, starving the passive auto-checkpoint.
# Reading the poll path disproves that premise — every session in
# ``bandwidth_tracker._collect_stats`` / ``_process_channel_snapshot`` / the
# ``_update_*`` helpers is opened with ``get_session()``, used SYNCHRONOUSLY
# (no ``await`` between open and ``close()``), and closed in a ``finally``.
# The ``asyncio.sleep(poll_interval)`` happens in ``_poll_loop`` with NO
# session held. There is no long read txn to shorten.
#
# The real residual WAL-growth vector on a busy install is FREQUENT
# OVERLAPPING short readers (poll every 10s + HTTP requests + scheduled
# tasks): a PASSIVE auto-checkpoint backs off whenever any reader is mid-WAL-
# frame, so during sustained activity the WAL can drift up toward
# ``journal_size_limit`` and the boot-only TRUNCATE is the only full reset.
#
# This is the bead's documented FALLBACK: a count-based periodic PASSIVE
# checkpoint that gives the checkpointer extra, deliberate attempts to reclaim
# mid-run. PASSIVE — NEVER TRUNCATE — is deliberate: TRUNCATE takes an
# exclusive WAL lock and contends with concurrent readers ('database is
# locked' / write stalls). PASSIVE never blocks readers or writers; it
# reclaims what it can and reports what it couldn't via ``(busy, log,
# checkpointed)``.
#
# Default cadence: every 30 poll cycles. At the default 10s poll interval that
# is ~5 minutes — frequent enough to bound WAL growth between the boot
# truncate windows, infrequent enough to add negligible overhead (one PASSIVE
# checkpoint per 5 min is cheap and contention-free).
WAL_PASSIVE_CHECKPOINT_EVERY_N_POLLS = 30


def _wal_checkpoint_passive(engine) -> None:
    """Run ``PRAGMA wal_checkpoint(PASSIVE)`` against the journal DB.

    PASSIVE (not TRUNCATE) deliberately: it never takes the exclusive WAL
    lock, so it cannot stall concurrent readers/writers — it merges whatever
    WAL frames it can into the main file and leaves the rest. This is the
    hot-path-safe complement to the boot-time ``_wal_checkpoint_truncate``:
    called periodically mid-run it gives the checkpointer extra attempts to
    reclaim WAL pages that a transient reader prevented the automatic
    per-commit PASSIVE checkpoint from reclaiming.

    The PRAGMA returns ``(busy, log, checkpointed)``:

    * ``busy``  — 1 if a reader/writer prevented a full checkpoint (expected
      occasionally on a busy install; PASSIVE simply backs off, harmless).
    * ``log``   — total frames in the WAL.
    * ``checkpointed`` — frames merged into the main DB this call.

    Logged at INFO so operators have visible evidence the periodic checkpoint
    fires and can correlate WAL size against ``busy``/``checkpointed``.
    Failure (lock, disk full, read-only fs) is non-fatal: log a WARN and
    continue — the per-commit auto-checkpoint and the boot truncate remain.
    """
    try:
        with engine.connect() as conn:
            row = conn.execute(text("PRAGMA wal_checkpoint(PASSIVE)")).fetchone()
            conn.commit()
        busy = row[0] if row else 0
        log_frames = row[1] if row else 0
        checkpointed = row[2] if row else 0
        logger.info(
            "[DATABASE] Periodic WAL checkpoint (PASSIVE): busy=%s log=%s checkpointed=%s",
            busy,
            log_frames,
            checkpointed,
        )
    except Exception as e:
        logger.warning(
            "[DATABASE] Periodic WAL checkpoint (PASSIVE) failed (non-fatal): %s",
            redact_exception_text(e),
        )


def maybe_periodic_wal_checkpoint(
    poll_count: int,
    every_n_polls: int = WAL_PASSIVE_CHECKPOINT_EVERY_N_POLLS,
    engine=None,
) -> bool:
    """Fire a PASSIVE WAL checkpoint on a count-based trigger.

    Called from the BandwidthTracker poll loop (the natural ~10s heartbeat).
    Returns ``True`` when a checkpoint was attempted this call, ``False``
    otherwise — the return value is what the unit test asserts against (the
    trigger is count-based, NOT file-size-based, so the test is deterministic
    and not flaky on WAL byte counts).

    The trigger fires when ``poll_count`` is a positive multiple of
    ``every_n_polls``. ``poll_count`` is the tracker's monotonically-
    increasing cycle counter; ``poll_count == 0`` never fires (the boot
    truncate already ran).

    ``every_n_polls <= 0`` disables the periodic checkpoint entirely (returns
    ``False`` without touching the DB) — an operator escape hatch.

    The engine is resolved lazily from the module-level ``_engine`` when not
    supplied; if the DB is not yet initialized this is a no-op (the tracker
    can outlive a DB reset during shutdown).
    """
    if every_n_polls <= 0:
        return False
    if poll_count <= 0 or poll_count % every_n_polls != 0:
        return False

    eng = engine if engine is not None else _engine
    if eng is None:
        return False

    _wal_checkpoint_passive(eng)
    return True


# --- Free-space-guarded VACUUM (bead ykq87 / GH #1254) ---------------------
# In WAL mode a VACUUM builds a compacted copy of the database in SQLite's temp
# directory and then writes every page of it into the WAL beside the database.
# With too little room on that volume it fails with "database or disk is full"
# partway through and leaves the WAL at nearly the database's size: /config
# stays full, every later checkpoint and write fails, and persistent logging
# turns itself off. Every VACUUM against the live journal therefore goes
# through ``vacuum_if_space_allows``, which skips (with a warning) when the
# volume lacks room and, if a VACUUM fails anyway, truncates the WAL it left.
#
# ``_disk_usage`` is module-level so tests inject free space without filling a
# disk. The headroom covers ordinary WAL traffic from other writers while the
# VACUUM runs; it reuses the WAL retention cap, which bounds that traffic.
_disk_usage = shutil.disk_usage
VACUUM_FREE_SPACE_HEADROOM_BYTES = WAL_JOURNAL_SIZE_LIMIT_BYTES


def volume_free_bytes(path) -> int:
    """Free bytes on the volume holding ``path``, read through ``_disk_usage``.

    The one free-space read for every guard that must not fill a volume (the
    VACUUM here, the backup builders in ``routers/backup.py``), so tests inject
    free space in one place. Raises ``OSError`` when the volume cannot be read.
    """
    return _disk_usage(path).free


# SQLite's own fallbacks after SQLITE_TMPDIR and TMPDIR, in its order
# (azTempDirs in os_unix.c). Python's tempfile tries /tmp FIRST, so the two
# differ on any host where /var/tmp exists, which is most of them.
_SQLITE_FALLBACK_TEMP_DIRS = ("/var/tmp", "/usr/tmp", "/tmp", ".")


def sqlite_temp_dir() -> Path:
    """The directory SQLite puts its temporary files in, a VACUUM's included.

    Mirrors ``unixTempFileDir`` in SQLite's ``os_unix.c``: the first of
    ``SQLITE_TMPDIR``, ``TMPDIR``, ``/var/tmp``, ``/usr/tmp``, ``/tmp`` and
    ``.`` that is set, is a directory (symlinks followed) and is writable and
    searchable by this process. With none usable SQLite cannot make a temp
    file at all; ``.`` is answered then. SQLite reads the two variables once,
    when the library initialises, so this assumes they have not changed since
    the process started (bead 5wbii). The image sets neither, so a VACUUM's
    temporary database goes to ``/var/tmp``, not to the ``/tmp`` that
    ``tempfile.gettempdir`` names.
    """
    candidates = (
        os.environ.get("SQLITE_TMPDIR"),
        os.environ.get("TMPDIR"),
        *_SQLITE_FALLBACK_TEMP_DIRS,
    )
    for candidate in candidates:
        if candidate and os.path.isdir(candidate) and os.access(candidate, os.W_OK | os.X_OK):
            return Path(candidate)
    return Path(".")


def _temp_dir_shares_volume(db_dir: Path) -> bool:
    """Whether SQLite's temp directory is on the same filesystem as ``db_dir``.

    Unknown counts as shared, which only makes the free-space need larger.
    """
    temp_dir = sqlite_temp_dir()
    try:
        return os.stat(temp_dir).st_dev == os.stat(db_dir).st_dev
    except OSError:
        return True


def vacuum_space_needed(conn, db_path) -> int:
    """Bytes a VACUUM of ``db_path`` needs free on the database's volume.

    The compacted database is the live pages (all pages minus the freelist).
    That many bytes go into the WAL, the same again for the temp copy when the
    temp directory shares the volume, plus fixed headroom.
    """
    page_size = conn.execute(text("PRAGMA page_size")).scalar() or 0
    page_count = conn.execute(text("PRAGMA page_count")).scalar() or 0
    freelist = conn.execute(text("PRAGMA freelist_count")).scalar() or 0
    live_bytes = max(page_count - freelist, 0) * page_size
    copies = 2 if _temp_dir_shares_volume(Path(db_path).parent) else 1
    return copies * live_bytes + VACUUM_FREE_SPACE_HEADROOM_BYTES


def _recover_wal_after_failed_vacuum(engine, db_path, log_prefix: str) -> None:
    """Truncate the WAL a failed VACUUM left behind.

    The failed VACUUM's frames were never committed, so a TRUNCATE checkpoint
    has nothing to copy into the database and only releases the space. If it
    cannot (a reader holds the WAL, or the volume is too full even for that),
    say so plainly: the next startup's TRUNCATE checkpoint retries it.
    """
    wal_path = Path(f"{db_path}-wal")
    try:
        with engine.connect() as conn:
            row = conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)")).fetchone()
            conn.commit()
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        if row and row[0]:
            logger.error(
                "%s WAL not truncated after the failed VACUUM (busy); it is "
                "%.1f MB and will be truncated at the next restart",
                log_prefix, wal_bytes / (1024 * 1024),
            )
        else:
            logger.warning(
                "%s WAL truncated after the failed VACUUM (now %.1f MB)",
                log_prefix, wal_bytes / (1024 * 1024),
            )
    except Exception as e:
        logger.error(
            "%s WAL could not be truncated after the failed VACUUM: %s. Free "
            "space on the database volume and restart ECM to truncate it.",
            log_prefix, redact_exception_text(e),
        )


def vacuum_if_space_allows(engine, log_prefix: str = "[DATABASE]") -> bool:
    """VACUUM the database when its volume has room; return whether it ran.

    Returns ``False`` after a warning when free space on the volume holding
    the database file is below ``vacuum_space_needed``. When the VACUUM itself
    fails, logs the error, truncates the WAL it left behind, and re-raises so
    the caller records the failure. In-memory databases skip the check.
    """
    db_path = engine.url.database
    in_memory = not db_path or db_path == ":memory:" or db_path.startswith("file::memory:")
    with engine.connect() as conn:
        if not in_memory:
            needed = vacuum_space_needed(conn, db_path)
            free = volume_free_bytes(Path(db_path).parent)
            if free < needed:
                logger.warning(
                    "%s VACUUM skipped: it needs about %.1f MB free on the "
                    "database volume and %.1f MB is free. Free space or lower "
                    "the retention settings, then run Database Cleanup again.",
                    log_prefix, needed / (1024 * 1024), free / (1024 * 1024),
                )
                return False
        # VACUUM must run outside a transaction; the setup reads above opened
        # an implicit one.
        conn.commit()
        try:
            conn.execute(text("VACUUM"))
        except Exception as e:
            logger.error("%s VACUUM failed: %s", log_prefix, redact_exception_text(e))
            failure = e
        else:
            failure = None
    if failure is not None:
        if not in_memory:
            _recover_wal_after_failed_vacuum(engine, db_path, log_prefix)
        raise failure
    return True


def _integrity_check(engine) -> None:
    """Run ``PRAGMA quick_check`` against the journal DB and loud-fail on damage.

    bd-12hxn / GH #473: an M3U digest OOM'd the container (~18.5 GiB) and, under
    the memory/swap pressure, CORRUPTED the on-disk SQLite DB — the run died
    with ``sqlite3.DatabaseError: database disk image is malformed`` raised from
    a ``fetchall`` mid-request. That is a DATA-LOSS class outcome, not just an
    availability one, and it surfaced at a random read instead of at boot. This
    check moves detection to the front door: corruption is caught BEFORE
    migrations or ``create_all`` touch a malformed file (which can deepen the
    damage), and surfaced LOUDLY with operator guidance instead of as a cryptic
    mid-request 500.

    quick_check vs integrity_check — we use ``quick_check`` deliberately:

    * A full ``PRAGMA integrity_check`` walks every index and cross-checks every
      b-tree against its table — on a multi-GB DB that can take many seconds to
      minutes. That is the SAME Docker health-check ``start_period`` risk the
      WAL-truncate comment documents (GH #274): a slow boot step marks the
      container unhealthy and blocks ecm-mcp.
    * ``quick_check`` skips the expensive index-vs-table cross-verification but
      STILL detects the malformed-page / corrupt-b-tree class — exactly the
      "database disk image is malformed" failure GH #473 hit. It is dramatically
      cheaper and bounded enough to run on every boot. The cheaper check catching
      the actual incident's failure mode is the right trade for a boot-path guard.

    Placement (init_db): after the engine is created and after
    ``_wal_checkpoint_truncate`` (so the check sees the post-truncate main-file
    state), but BEFORE ``_bootstrap_alembic`` / ``create_all`` /
    ``_assert_schema_matches_models`` — corruption must be caught before
    migrations try to write to a malformed file.

    In-memory DBs (tests, ``sqlite:///:memory:``) and fresh installs (no file
    yet) are skipped: ``quick_check`` on an empty/absent DB returns ``ok``
    trivially, but skipping the in-memory path keeps the main test suite (which
    runs thousands of in-memory engines) free of an unnecessary per-init scan.

    On a non-'ok' result we follow the bd-zaaey loud-fail philosophy already in
    this file (re-raise on boot problems rather than running for days on a
    silently-broken DB): log a ``[DATABASE]`` ERROR with actionable recovery
    guidance and raise ``RuntimeError`` so boot fails visibly.

    Raises:
        RuntimeError: when ``quick_check`` reports anything other than ``ok``.
    """
    # Skip in-memory engines — no on-disk file to corrupt, and the main test
    # suite spins up thousands of them. Detect the same way the PRAGMA listener
    # does: an in-memory DB's main entry in ``PRAGMA database_list`` has an
    # empty ``file`` column.
    try:
        with engine.connect() as conn:
            db_list = conn.execute(text("PRAGMA database_list")).fetchall()
            # rows like (seq, name, file). Main DB is first; empty file = memory.
            if db_list and len(db_list[0]) >= 3 and not db_list[0][2]:
                logger.debug(
                    "[DATABASE] Skipping integrity check for in-memory database"
                )
                return

            # PRAGMA quick_check returns one row ``('ok',)`` on success, or one
            # or more rows describing problems on failure. ``scalar`` reads the
            # first row's first column, which is ``ok`` iff the DB is clean.
            result = conn.execute(text("PRAGMA quick_check")).scalar()
    except Exception as e:
        # A raw "database disk image is malformed" can also surface as an
        # exception from the PRAGMA itself rather than a non-'ok' row. Treat
        # that identically — loud-fail with guidance.
        logger.error(
            "[DATABASE] SQLite integrity check could not run against %s: %s. "
            "This often indicates a corrupted or unreadable database file. "
            "Recovery: stop the container, back up %s (and its -wal/-shm "
            "siblings) BEFORE any repair attempt, then restore journal.db from "
            "a known-good backup, or attempt `sqlite3 journal.db \".recover\"` "
            "into a fresh file. Run `PRAGMA integrity_check` for a full report.",
            JOURNAL_DB_FILE,
            redact_exception_text(e),
            JOURNAL_DB_FILE,
        )
        raise RuntimeError(
            "SQLite integrity check failed to run — journal.db may be corrupted "
            f"or unreadable: {e}. Back up the DB and restore from a known-good "
            "backup (or `.recover`) before restarting."
        ) from e

    if result != "ok":
        logger.error(
            "[DATABASE] SQLite integrity check FAILED for %s: quick_check "
            "returned %r (expected 'ok'). The on-disk database is corrupted — "
            "this is a data-integrity failure, not a transient error, and was "
            "the GH #473 outcome of a memory/swap spike damaging the DB. "
            "Recovery: stop the container, back up %s (and its -wal/-shm "
            "siblings) BEFORE any repair, then restore journal.db from a "
            "known-good backup, or attempt `sqlite3 journal.db \".recover\"` "
            "into a fresh file. Run `PRAGMA integrity_check` (the full, slower "
            "check) for a complete corruption report.",
            JOURNAL_DB_FILE,
            result,
            JOURNAL_DB_FILE,
        )
        raise RuntimeError(
            "SQLite integrity check failed — journal.db is corrupted "
            f"(quick_check returned {result!r}). Restore from a known-good "
            "backup or `.recover` the database before restarting."
        )

    logger.info("[DATABASE] SQLite integrity check passed (quick_check=ok)")


# --- Destructive-revision detection (enhancedchannelmanager-nywpw) --------
#
# The bd-5w6jz fast path below stamps ``alembic_version`` forward when
# ``_schema_matches_head`` says the live schema already covers the model
# shape. That predicate is a SUBSET check: every ``Base.metadata`` table and
# column must EXIST in the live DB. It deliberately ignores extra tables and
# columns the model no longer declares.
#
# A drop-only revision is therefore structurally invisible to it. Every model
# artifact is present *precisely because* the pending migration's whole job is
# to remove something the model no longer declares. Production hit this on
# 2026-07-30: revision 0041 (drop ``lookup_tables``) logged
# ``Running stamp_revision 0040 -> 0041``, ``alembic_version`` read 0041, the
# table was still there, and 0041's pre-drop row dump — the safety net for the
# only instances that have rows to lose — never ran.
#
# WHY AST INSPECTION AND NOT A DECLARATIVE MARKER
#
# The obvious alternative is a module-level ``destructive = True`` flag every
# revision author sets by hand. It was rejected as the PRIMARY mechanism
# because its failure mode is "the author forgot" — which is the exact failure
# mode this fast path was introduced to END. bd-ax3uj / bd-5w6jz were a
# whack-a-mole of per-migration idempotency guards that every future author
# had to remember; the fast path is the strategic fix that stopped requiring
# that. Reintroducing a remember-this-or-lose-data checkbox would trade one
# forgettable per-migration discipline for another, and this one fails
# SILENTLY: no test goes red, no log line fires, the migration is simply
# stamped over and the data is gone.
#
# AST inspection inverts that. An author who writes ``op.drop_table(...)`` is
# protected without knowing this machinery exists. Its failure mode is a
# narrower, closable hole — a removal expressed in a form the scanner does not
# recognise (dynamically-built SQL, a batch ``copy_from`` rebuild that simply
# omits a constraint) — rather than an open-ended dependency on human memory.
#
# The explicit marker survives as an OVERRIDE, not as the mechanism:
#   * ``destructive = True``  — opt IN for removals the scanner cannot see.
#     Forgetting it leaves you at the AST baseline, not at zero.
#   * ``destructive = False`` — opt OUT for a scanner false positive. Requires
#     a justification in the revision docstring; it is the only way to lose
#     data by forgetting nothing, so it should be rare.
#
# BIAS: over-detection is cheap here and under-detection loses data. A false
# positive costs one extra (idempotent) migration actually running; a false
# negative is silent data loss. When in doubt, flag.

# Alembic operation helpers that REMOVE a schema object. Matched on the
# attribute name alone so ``op.drop_column(...)`` and
# ``batch_op.drop_column(...)`` are both caught regardless of the receiver.
_DESTRUCTIVE_OP_NAMES = frozenset({
    "drop_table",
    "drop_column",
    "drop_index",
    "drop_constraint",
})

# Raw SQL that removes a schema object or deletes rows, matched against string
# literals in the revision module (``op.execute("...")``, ``sa.text("...")``).
# ``DELETE FROM`` / ``TRUNCATE`` are included because a data-only cleanup
# revision is just as invisible to ``_schema_matches_head`` as a DDL drop —
# migration 0012's interval-invariant cleanup is the live example.
_DESTRUCTIVE_SQL_RE = re.compile(
    r"\b(?:DROP\s+(?:TABLE|COLUMN|INDEX|VIEW|CONSTRAINT)|DELETE\s+FROM|TRUNCATE)\b",
    re.IGNORECASE,
)


def _strip_docstrings(tree: ast.AST) -> None:
    """Replace every docstring in ``tree`` with ``pass``.

    Revision docstrings routinely *describe* the DDL ("SQLite has no ``ALTER
    TABLE DROP CONSTRAINT``"), which would otherwise trip
    ``_DESTRUCTIVE_SQL_RE`` on prose. Comments never reach the AST, so only
    docstrings need removing.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body[0] = ast.Pass()


def _revision_is_destructive(script) -> bool:
    """True if ``script``'s upgrade path removes schema objects or rows.

    ``script`` is an Alembic ``Script`` (anything exposing ``.revision`` and
    ``.path``). The module is parsed, ``downgrade()`` is discarded — drops
    there are the expected mirror of an upgrade's creates — and the remainder
    is scanned for destructive operations. Module-level helpers are scanned
    too, since an author can factor ``op.drop_table`` into one.

    A module-level ``destructive`` boolean, when present, wins outright.

    Fails SAFE: a module that cannot be read or parsed is reported destructive
    so the fast path never stamps over something it could not inspect.
    """
    path = getattr(script, "path", None)
    revision = getattr(script, "revision", "?")
    if not path:
        return True

    try:
        source = Path(path).read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, ValueError) as exc:
        logger.warning(
            "[DATABASE] Could not inspect revision %s at %s (%s) — treating it "
            "as destructive so the smart-bootstrap fast path will not stamp "
            "over it",
            revision, path, redact_exception_text(exc),
        )
        return True

    # Explicit marker wins in both directions (see the rationale above).
    for node in tree.body:
        target = None
        if isinstance(node, ast.AnnAssign):
            target = node.target
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if (
            isinstance(target, ast.Name)
            and target.id == "destructive"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, bool)
        ):
            return node.value.value

    tree.body = [
        node for node in tree.body
        if not (isinstance(node, ast.FunctionDef) and node.name == "downgrade")
    ]
    _strip_docstrings(tree)

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _DESTRUCTIVE_OP_NAMES
        ):
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _DESTRUCTIVE_SQL_RE.search(node.value)
        ):
            return True
    return False


def _pending_revisions(script_dir, head_revision: str, current_rev: str) -> list:
    """Revisions between ``current_rev`` (exclusive) and ``head`` (inclusive).

    Returned in ASCENDING apply order. Returns ``[]`` when the range cannot be
    resolved — e.g. ``current_rev`` names a revision this container's code no
    longer ships (the rolled-back-container-code case the fast path's symmetric
    guard already tolerated). Callers treat "cannot resolve" as "no destructive
    work known", preserving the pre-existing behaviour for that case.
    """
    try:
        return list(reversed(list(
            script_dir.iterate_revisions(head_revision, current_rev)
        )))
    except Exception as exc:
        logger.warning(
            "[DATABASE] Could not enumerate revisions between %s and %s (%s) — "
            "assuming no destructive migrations are pending",
            current_rev, head_revision, redact_exception_text(exc),
        )
        return []


def _replay_destructive_revisions(
    alembic_cfg, command, pending: list, destructive: list,
    current_rev: str, head_revision: str,
) -> None:
    """Run only the destructive pending revisions; stamp over the rest.

    This is the narrowed fast path. For each destructive revision, in order:
    stamp at its immediate predecessor in the pending walk, then ``upgrade`` to
    that revision by id — which executes exactly one migration. Everything
    between destructive revisions is stamped over, so the bd-5w6jz benefit
    (never re-running migrations whose artifacts ``create_all()`` already
    materialised) is preserved for the non-destructive majority.

    Two alternatives were rejected:

    * **Fall through to a plain ``upgrade head``** (the shape the bead
      sketched). With a destructive revision at head, EVERY lagging instance
      has one pending, so the fast path would never fire again for anyone —
      that removes the fast path rather than narrowing it, and reopens
      bd-ax3uj / bd-5w6jz across the whole pending range.
    * **Stamp to just before the first destructive revision, then
      ``upgrade head``.** Bounds the damage but still re-runs every revision
      after the first drop. With 0010/0011/0012 destructive, an instance
      lagging at 0009 would run 31 migrations for real.

    Crash safety: if the process dies between the stamp-down and the upgrade,
    ``alembic_version`` is left at an earlier revision than the physical
    schema — which is the same state the next boot's fast path already
    handles. The sequence is convergent, not corrupting.
    """
    logger.warning(
        "[DATABASE] alembic_version=%s lags head=%s and the live schema matches "
        "models, but %d pending revision(s) remove schema objects or rows: %s. "
        "Running those for real and stamping over the rest "
        "(enhancedchannelmanager-nywpw).",
        current_rev, head_revision, len(destructive),
        ", ".join(script.revision for script in destructive),
    )

    for script in destructive:
        index = pending.index(script)
        predecessor = pending[index - 1].revision if index > 0 else current_rev
        logger.warning(
            "[DATABASE] Applying destructive revision %s (from %s) instead of "
            "stamping past it",
            script.revision, predecessor,
        )
        command.stamp(alembic_cfg, predecessor)
        command.upgrade(alembic_cfg, script.revision)

    # Everything after the last destructive revision is non-destructive and
    # already materialised by create_all() — stamp over it as the fast path
    # would have done from the start.
    command.stamp(alembic_cfg, head_revision)


# --- Self-heal for installs already stamped past a drop --------------------
#
# The fix above stops the fast path CREATING this state. It does nothing for
# the installs that are already in it: ``alembic_version`` at head, the
# dropped table still physically present. On those, ``current_rev ==
# head_revision``, the fast path never fires, ``upgrade head`` is a no-op, and
# the drop would never happen — the fix would only ever help future
# destructive migrations.
#
# WHY NOT THE _BOOTSTRAP_CANARIES SHAPE. That precedent re-stamps at baseline
# and replays everything. It is the right hammer for its own problem (a whole
# TAIL of migrations was skipped, so replaying the tail is the fix) and the
# wrong one here: this state has exactly one revision's worth of work missing,
# and replaying 40 revisions against a live schema to recover it multiplies
# the blast radius for no gain.
#
# WHY A HAND-CURATED REGISTRY IS ACCEPTABLE HERE, having been rejected for the
# forward-looking detector: this list is CLOSED BY CONSTRUCTION. It enumerates
# drops that shipped BEFORE the fast path learned to refuse them. No future
# migration can add to it, because no future migration can be stamped past.
# The "every author must remember" failure mode that disqualified a
# declarative marker for detection does not exist for a historical
# remediation list — there are no future authors.
#
# SCOPE: table drops only. A table's absence is cheap, unambiguous physical
# evidence that the revision ran. Dropped COLUMNS, CONSTRAINTS, INDEXES and
# DELETEd rows (revisions 0010/0011/0012) have no equally cheap generic
# probe, so they are NOT healed here — see the bead's follow-up note.
_STAMPED_PAST_DROP_HEAL: dict[str, tuple[str, ...]] = {
    # 0029 — FFMPEG-Builder + Export-tab tables. No row dump: the revision's
    # author judged the data unreachable (both UIs were deleted). Replay
    # honours that decision; row counts are logged first so any loss is
    # visible in the upgrade log.
    "0029": (
        "publish_history",
        "publish_configurations",
        "playlist_profiles",
        "ffmpeg_saved_configs",
    ),
    # 0041 — Lookup Tables. Carries its own pre-drop JSON row dump, which is
    # the safety net that never ran on the stamped instances that needed it.
    "0041": ("lookup_tables",),
}


def _heal_stamped_past_drops(
    alembic_cfg, command, script_dir, engine, current_rev: str,
) -> None:
    """Replay applied-but-never-run table drops (enhancedchannelmanager-nywpw).

    For each revision in ``_STAMPED_PAST_DROP_HEAL`` that ``alembic_version``
    claims is applied but whose tables are still physically present, stamp back
    to its predecessor and upgrade to it by id — running exactly that one
    revision, with its own idempotency guards and its own safety nets intact.
    ``alembic_version`` is restored to its original value afterwards.

    Cost in the healthy steady state is one ``sqlite_master`` read, which the
    bootstrap already performs elsewhere. No-ops entirely once healed.
    """
    from sqlalchemy import inspect as sa_inspect

    try:
        # Folded like SQLite: a stamped-past LOOKUP_TABLES is lookup_tables.
        live_tables = {
            _sqlite_fold_name(name) for name in sa_inspect(engine).get_table_names()
        }
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "[DATABASE] Could not inspect tables for drop heal: %s", redact_exception_text(exc)
        )
        return

    candidates = {
        rev: tables for rev, tables in _STAMPED_PAST_DROP_HEAL.items()
        if live_tables.intersection(tables)
    }
    if not candidates:
        return

    try:
        # Descending from current_rev to the base; reverse for apply order.
        # Ordering by the walk rather than by sorting the ids avoids assuming
        # revision ids are lexicographically sortable.
        applied = [s.revision for s in script_dir.iterate_revisions(current_rev, "base")]
        applied.reverse()
    except Exception as exc:
        logger.warning(
            "[DATABASE] Could not enumerate applied revisions from %s (%s) — "
            "skipping the stamped-past-drop heal",
            current_rev, redact_exception_text(exc),
        )
        return

    to_heal = [rev for rev in applied if rev in candidates]
    if not to_heal:
        # Tables present but the revision is genuinely not applied yet — the
        # normal upgrade path will handle it. Nothing to heal.
        return

    healed_any = False
    for revision in to_heal:
        leftover = sorted(live_tables.intersection(_STAMPED_PAST_DROP_HEAL[revision]))
        counts = []
        try:
            with engine.connect() as conn:
                for table in leftover:
                    total = conn.execute(
                        text(f"SELECT COUNT(*) FROM {table}")  # noqa: S608 - fixed identifiers
                    ).scalar()
                    counts.append(f"{table}={total}")
        except Exception as exc:  # pragma: no cover - defensive
            counts = [f"<row counts unavailable: {redact_exception_text(exc)}>"]

        script = script_dir.get_revision(revision)
        predecessor = script.down_revision
        if not isinstance(predecessor, str):
            logger.error(
                "[DATABASE] Cannot heal revision %s — its down_revision is %r, "
                "not a single revision id",
                revision, predecessor,
            )
            continue

        logger.error(
            "[DATABASE] alembic_version claims revision %s is applied but its "
            "tables are still present (%s) — this install was stamped past a "
            "destructive migration by the pre-nywpw fast path. Re-running %s "
            "now (rows: %s).",
            revision, ", ".join(leftover), revision, ", ".join(counts),
        )
        command.stamp(alembic_cfg, predecessor)
        command.upgrade(alembic_cfg, revision)
        healed_any = True

    if not healed_any:
        return

    # Restore the version row: the revisions between the last healed one and
    # ``current_rev`` were legitimately applied and must not be re-run.
    command.stamp(alembic_cfg, current_rev)

    remaining = {
        _sqlite_fold_name(name) for name in sa_inspect(engine).get_table_names()
    }.intersection(
        {table for revision in to_heal for table in _STAMPED_PAST_DROP_HEAL[revision]}
    )
    if remaining:
        logger.error(
            "[DATABASE] Stamped-past-drop heal did not remove %s — the "
            "database still disagrees with alembic_version=%s",
            sorted(remaining), current_rev,
        )
    else:
        logger.warning(
            "[DATABASE] Stamped-past-drop heal complete; alembic_version "
            "restored to %s", current_rev,
        )


# The release to upgrade a pre-Alembic database through (bead
# enhancedchannelmanager-lqfds.8). v0.16.0 introduced the baseline revision
# 0001 and the stamp-at-baseline bootstrap, and it is the only release that
# does both and then runs the legacy column helpers (``_run_migrations``)
# before any schema check: v0.17.0 added ``_assert_schema_matches_models``
# ahead of them, so from v0.17.0 on a database missing a baseline column fails
# to boot. Those helpers were removed in lqfds.6.
# Policy: upgrading straight from a release older than v0.16.0 is not supported.
PRE_BASELINE_UPGRADE_THROUGH_RELEASE = "v0.16.0"


class UnsupportedUpgradePath(RuntimeError):
    """``journal.db`` comes from a release too old to upgrade from directly.

    Raised by :func:`_bootstrap_alembic` before it stamps anything, so the
    database is left exactly as it was and can still be started on
    :data:`PRE_BASELINE_UPGRADE_THROUGH_RELEASE`. The restore endpoints answer
    it with their own fixed detail (``routers.backup``).
    """


_baseline_columns_cache: dict[str, set[str]] | None = None


def _baseline_columns(script_dir, baseline_revision: str) -> dict[str, set[str]]:
    """Folded table name to folded column names, as the baseline creates them.

    Runs the baseline revision's ``upgrade()`` against a private in-memory
    database rather than through ``alembic/env.py``, which would let
    ``ALEMBIC_DATABASE_URL`` point it at a real database. The result is cached:
    the baseline revision never changes within a process.
    """
    global _baseline_columns_cache
    if _baseline_columns_cache is not None:
        return _baseline_columns_cache

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect as sa_inspect

    revision = script_dir.get_revision(baseline_revision)
    scratch = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with scratch.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                revision.module.upgrade()
        inspector = sa_inspect(scratch)
        _baseline_columns_cache = {
            _sqlite_fold_name(table): {
                _sqlite_fold_name(column["name"])
                for column in inspector.get_columns(table)
            }
            for table in inspector.get_table_names()
        }
    finally:
        scratch.dispose()
    return _baseline_columns_cache


def _missing_baseline_columns(
    engine, script_dir, baseline_revision: str | None
) -> list[str]:
    """``table.column`` pairs the baseline creates that ``engine`` lacks.

    Only tables present in ``engine`` are read: a missing table is
    ``create_all``'s job. Names are folded the way SQLite folds them.
    """
    if baseline_revision is None:
        return []
    from sqlalchemy import inspect as sa_inspect

    baseline = _baseline_columns(script_dir, baseline_revision)
    inspector = sa_inspect(engine)
    missing: list[str] = []
    for live_table in inspector.get_table_names():
        expected = baseline.get(_sqlite_fold_name(live_table))
        if expected is None:
            continue
        live_columns = {
            _sqlite_fold_name(column["name"])
            for column in inspector.get_columns(live_table)
        }
        missing.extend(
            f"{live_table}.{column}" for column in sorted(expected - live_columns)
        )
    return sorted(missing)


def _pre_baseline_explanation() -> str:
    """The operator text shared by the refusal and the drift message."""
    release = PRE_BASELINE_UPGRADE_THROUGH_RELEASE
    return (
        f"Upgrading straight from an ECM release older than {release} is not "
        f"supported. To upgrade, start ECM {release} once on this database "
        f"so it brings the database up to date, then start this release again."
    )


def _bootstrap_alembic(engine) -> None:
    """Ensure ``alembic_version`` tracks the deployed schema state.

    - Fresh install (no tables): ``alembic upgrade head`` creates everything.
    - Existing install from before Alembic (tables exist, no ``alembic_version``):
      stamp at the **baseline** revision (the lowest revision in the migration
      history — by design the baseline schema mirrors the pre-Alembic shape),
      then run ``upgrade head`` so post-baseline migrations apply. Stamping at
      HEAD instead would silently skip every post-baseline migration forever
      (bd-fwpzw).
    - Already on Alembic (``alembic_version`` row present): ``upgrade head`` is
      a no-op when at head, otherwise applies pending revisions.
    - Self-heal: after upgrade, probe ``_BOOTSTRAP_CANARIES`` to detect any
      schema/version mismatch (users stamped at HEAD by the buggy older path).
      If a canary is missing, re-stamp at baseline and re-run upgrade head.
    """
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    if not ALEMBIC_INI_PATH.exists():
        logger.warning(
            "[DATABASE] alembic.ini not found at %s — skipping migrations",
            ALEMBIC_INI_PATH,
        )
        return

    alembic_cfg = Config(str(ALEMBIC_INI_PATH))
    alembic_cfg.set_main_option("sqlalchemy.url", str(engine.url))

    script_dir = ScriptDirectory.from_config(alembic_cfg)
    bases = script_dir.get_bases()
    baseline_revision = bases[0] if bases else None

    with engine.connect() as conn:
        has_alembic_version = conn.execute(text(
            # COLLATE NOCASE folds ASCII only, as SQLite's name lookup does:
            # a table named ALEMBIC_VERSION is alembic_version, and reading it
            # as absent restamps a head database at the baseline.
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name = 'alembic_version' COLLATE NOCASE"
        )).fetchone() is not None
        has_any_user_table = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' "
            "AND name != 'alembic_version' COLLATE NOCASE LIMIT 1"
        )).fetchone() is not None

    if not has_alembic_version and has_any_user_table:
        # A database no Alembic release has started. Every release from
        # v0.16.0 on stamps one, so this database was last used by an older
        # release. Stamping it at the baseline asserts it has every baseline
        # column; no migration adds one, so refuse first if any is missing
        # (bead enhancedchannelmanager-lqfds.8). Nothing has been written yet.
        missing_baseline = _missing_baseline_columns(
            engine, script_dir, baseline_revision
        )
        if missing_baseline:
            logger.error(
                "[DATABASE] Unsupported upgrade path: database predates %s "
                "and lacks baseline columns %s",
                PRE_BASELINE_UPGRADE_THROUGH_RELEASE, missing_baseline,
            )
            raise UnsupportedUpgradePath(
                "unsupported upgrade path: this database was last used by an "
                "ECM release older than "
                f"{PRE_BASELINE_UPGRADE_THROUGH_RELEASE}. It is missing columns "
                "that every database from "
                f"{PRE_BASELINE_UPGRADE_THROUGH_RELEASE} on has: "
                f"{missing_baseline}. {_pre_baseline_explanation()} "
                "Nothing in the database was changed."
            )
        if baseline_revision is None:
            logger.error(
                "[DATABASE] Pre-Alembic install detected but no baseline revision found in script directory — skipping stamp"
            )
        else:
            logger.info(
                "[DATABASE] Pre-Alembic install detected — stamping at baseline revision %s, then upgrading to head",
                baseline_revision,
            )
            command.stamp(alembic_cfg, baseline_revision)
            # Fall through to upgrade head so post-baseline migrations apply.

    # bd-5w6jz smart-bootstrap fast-path: when ``alembic_version`` lags head
    # but ``Base.metadata.create_all()`` (which runs in ``init_db`` after this
    # bootstrap on every long-running install) has already materialised every
    # table + column the model declares, running ``alembic upgrade head``
    # would re-run migrations that try to ``op.create_table`` /
    # ``op.create_index`` / ``op.add_column`` artifacts that already exist.
    # Even with per-migration idempotency (the bd-ax3uj / bd-5w6jz tactical
    # fix on 0003-0010), every future migration author has to remember the
    # inspect-then-skip pattern or the whack-a-mole resumes. The strategic
    # fix is here: detect the "live schema covers the model shape" case and
    # ``stamp`` to head instead of upgrading. The migrations have nothing to
    # do — the physical schema already matches what they would build.
    #
    # Guarded against fresh installs: if ``current_rev`` is ``None`` we have
    # an empty / unstamped DB and need ``upgrade head`` to actually create
    # everything. The fast-path only fires when the DB is partially advanced
    # AND the live schema covers the head model shape.
    head_revision = script_dir.get_current_head()
    current_rev = get_current_schema_revision(engine)

    # enhancedchannelmanager-nywpw: heal installs the pre-fix fast path
    # already stamped past. Runs before the fast-path branch below so it
    # applies whether or not this boot also has pending revisions.
    if current_rev:
        _heal_stamped_past_drops(
            alembic_cfg, command, script_dir, engine, current_rev,
        )
    # The ``current_rev != head_revision`` guard fires symmetrically — it would
    # also match a "rolled-back container code" case where ``current_rev`` is
    # AHEAD of ``head_revision``. ``_schema_matches_head`` only verifies that
    # every model artifact EXISTS in the live DB; it does not verify the
    # absence of artifacts the model no longer declares. So a rolled-back-code
    # scenario where every current model column still happens to be present
    # WILL reach this branch and stamp backward. That is benign: the physical
    # schema still supports every query the older head emits (the unused
    # extras are ignored), and the next forward upgrade will re-stamp on its
    # own. We accept the symmetric guard rather than complicate the predicate.
    #
    # What is NOT benign — and what this comment originally got wrong — is the
    # FORWARD direction across a revision that removes something. That
    # reasoning held for the rolled-back-container-code case it was written
    # for and was silently extended to destructive migrations, which is how
    # 0041 got stamped over in production. The destructive-revision walk below
    # closes that (enhancedchannelmanager-nywpw).
    if (
        current_rev
        and head_revision
        and current_rev != head_revision
        and _schema_matches_head(engine)
    ):
        # enhancedchannelmanager-nywpw: ``_schema_matches_head`` is a SUBSET
        # check and cannot see work that REMOVES something — a drop-only
        # revision looks satisfied precisely because the model no longer
        # declares what it drops. Walk the pending revisions and refuse to
        # stamp across any that remove schema objects or rows; those are run
        # for real. See ``_revision_is_destructive`` for why detection is
        # automatic rather than a per-revision flag.
        pending = _pending_revisions(script_dir, head_revision, current_rev)
        destructive = [s for s in pending if _revision_is_destructive(s)]
        if destructive:
            _replay_destructive_revisions(
                alembic_cfg, command, pending, destructive,
                current_rev, head_revision,
            )
            return

        # WARNING (not INFO) so operators see the recovery path the first time
        # it fires after upgrade — this is a one-shot self-heal, not steady-
        # state behavior. Subsequent restarts no-op (current_rev == head).
        logger.warning(
            "[DATABASE] alembic_version=%s lags head=%s but live schema matches "
            "models — stamping forward (bd-5w6jz: create_all() got ahead of alembic)",
            current_rev,
            head_revision,
        )
        # Single-process bootstrap; under SQLite WAL a concurrent stamp would
        # be an idempotent re-write of the same head value (no row churn).
        command.stamp(alembic_cfg, head_revision)
        # No upgrade needed; the existing _BOOTSTRAP_CANARIES self-heal below
        # is also skipped (it only fires when canaries are missing — by
        # construction the schema-matches-head check has already verified
        # every model column is present, which subsumes the canary list).
        return

    logger.info("[DATABASE] Running alembic upgrade head")
    command.upgrade(alembic_cfg, "head")

    # Self-heal: a user stamped at HEAD by the buggy pre-fix bootstrap will
    # have ``upgrade head`` no-op, leaving missing post-baseline schema. Probe
    # canaries to detect that state and recover by re-stamping at baseline and
    # re-running ``upgrade head``.
    missing = _missing_canaries(engine)
    if missing:
        current_rev = get_current_schema_revision(engine)
        logger.error(
            "[DATABASE] Schema/Alembic mismatch detected — re-stamping at baseline and re-running upgrade head (current_rev=%s, missing_canaries=%s)",
            current_rev or "unstamped",
            [c["name"] for c in missing],
        )
        if baseline_revision is None:
            raise RuntimeError(
                "Schema/Alembic mismatch detected but baseline revision is unavailable — cannot self-heal"
            )
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :rev"),
                {"rev": baseline_revision},
            )
        command.upgrade(alembic_cfg, "head")
        still_missing = _missing_canaries(engine)
        if still_missing:
            raise RuntimeError(
                "Schema/Alembic self-heal failed — canaries still missing after baseline re-run: "
                f"{[c['name'] for c in still_missing]}"
            )


def _selected_outcomes_shape_error(engine) -> str | None:
    """Return a stable error when migration 0051's audit column is incompatible."""
    from sqlalchemy import inspect

    inspector = inspect(engine)
    live_tables = {
        _sqlite_fold_name(name): name for name in inspector.get_table_names()
    }
    live_name = live_tables.get("auto_creation_executions")
    if live_name is None:
        return None
    columns = {
        _sqlite_fold_name(column["name"]): column
        for column in inspector.get_columns(live_name)
    }
    column = columns.get("selected_rule_outcomes")
    if column is None:
        return None
    if (
        type(column["type"]).__name__.upper() != "TEXT"
        or column.get("nullable") is not True
    ):
        return (
            "auto_creation_executions.selected_rule_outcomes has incompatible "
            f"shape (type={column['type']}, nullable={column.get('nullable')}); "
            "expected nullable TEXT"
        )
    return None


def _missing_baseline_columns_for_drift(engine) -> list[str]:
    """:func:`_missing_baseline_columns`, resolving the baseline itself.

    The drift message is already an error path: a failure here must not hide
    it, so it is logged and reads as "no baseline column missing".
    """
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        if not ALEMBIC_INI_PATH.exists():
            return []
        script_dir = ScriptDirectory.from_config(Config(str(ALEMBIC_INI_PATH)))
        bases = script_dir.get_bases()
        return _missing_baseline_columns(
            engine, script_dir, bases[0] if bases else None
        )
    except Exception as exc:
        logger.warning(
            "[DATABASE] Could not compare the database with the baseline: %s",
            redact_exception(exc),
        )
        return []


def _assert_schema_matches_models(engine) -> None:
    """Verify every SQLAlchemy model column exists on the live DB.

    The hand-curated ``_BOOTSTRAP_CANARIES`` list above only covers migrations
    0002 and 0004 — historical artifacts from the bd-fwpzw stamped-at-head
    bug. A user whose ``alembic_version`` row is plausible but whose physical
    schema is missing later-migration columns (e.g. migration 0010's
    ``session_telemetry.stream_id`` — bd-zaaey symptom) sails past the
    canaries and runs forever with a half-broken schema, flooding the logs
    with ``OperationalError: no column named stream_id`` on every poll.

    This check replaces the hand-curated canary list with an automatically-
    derived diff between ``Base.metadata`` (what the running code expects)
    and the live DB (what is actually there). Any future migration's columns
    are covered without extending a canary list per release — the model IS
    the canary list.

    What the check flags:
        - Missing **columns on existing tables** — those are exactly the
          columns an ``ALTER TABLE`` migration is supposed to add, and that
          ``create_all()`` cannot add to an existing table. This is the
          bd-zaaey failure surface.

    What the check deliberately does NOT flag:
        - Missing tables — ``Base.metadata.create_all(engine)`` (called
          right after this function in ``init_db``) handles that idempotently.
        - Extra columns in the DB that aren't on the model — that's a
          downgrade signal, not a missing-migration signal, and not the bug
          this guard is designed to catch.
        - Column type mismatches — SQLite type affinity makes that fuzzy
          enough that a strict diff produces false positives; the migration
          history is the source of truth for type evolution, not this check.

    Raises:
        RuntimeError: with a message naming the missing ``table.column``
        pairs so the operator can act without re-running the app under a
        debugger.
    """
    from sqlalchemy import inspect

    inspector = inspect(engine)
    # Keyed by folded name: SQLite table names are case-insensitive, and
    # ``create_all`` treats a table named JOURNAL_ENTRIES as journal_entries
    # already present. An exact-match lookup read it as missing and skipped its
    # columns, so nothing checked them. Column names fold the same way.
    live_tables = {
        _sqlite_fold_name(name): name for name in inspector.get_table_names()
    }

    shape_error = _selected_outcomes_shape_error(engine)
    if shape_error:
        raise RuntimeError(f"schema drift detected — {shape_error}")

    drift: list[str] = []
    for table_name, table in Base.metadata.tables.items():
        live_name = live_tables.get(_sqlite_fold_name(table_name))
        if live_name is None:
            # Missing tables are ``create_all``'s job, not this check's.
            continue
        live_columns = {
            _sqlite_fold_name(c["name"]) for c in inspector.get_columns(live_name)
        }
        for column in table.columns:
            if _sqlite_fold_name(column.name) not in live_columns:
                drift.append(f"{table_name}.{column.name}")

    if drift:
        # Sorted so the diagnostic is stable across runs — operators
        # reporting "we got error X" should see the same list every time.
        drift.sort()
        message = (
            "schema drift detected — model declares columns not present in "
            "the live database (likely an un-applied Alembic migration): "
            f"{drift}. The container's journal.db is in an inconsistent "
            "state. Recovery: stop the container, back up "
            "/config/journal.db, run `alembic upgrade head` against the "
            "DB (or restore the DB from a known-good backup), then restart."
        )
        # bead enhancedchannelmanager-lqfds.8: a baseline column is never
        # added by a migration, so ``alembic upgrade head`` cannot help when
        # one is missing. An unstamped database like that is refused in
        # ``_bootstrap_alembic``; this one is already stamped (a release from
        # before that refusal stamped it), so it is either a database from
        # before v0.16.0 or a damaged modern one. Say both.
        baseline_missing = _missing_baseline_columns_for_drift(engine)
        if baseline_missing:
            release = PRE_BASELINE_UPGRADE_THROUGH_RELEASE
            message += (
                " Some of these columns are in every database from "
                f"{release} on, and `alembic upgrade head` will not add them: "
                f"{baseline_missing}. If this database was last used by an ECM "
                f"release older than {release}, that is the cause: upgrading "
                f"straight from a release that old is not supported. Restore "
                "/config/journal.db from a backup taken before this upgrade, "
                f"start ECM {release} once on it, then start this release again."
            )
        raise RuntimeError(message)


def _schema_matches_head(engine) -> bool:
    """True if every Base.metadata table + column exists in the live DB.

    Used by the bd-5w6jz fast-path in ``_bootstrap_alembic``: when
    ``alembic_version`` lags head but the physical schema already matches
    the model shape (because ``Base.metadata.create_all()`` got ahead of
    Alembic on a long-running install), stamp at head and skip the upgrade
    — the migrations would all "already exists"-fail otherwise (or, with
    per-migration idempotency, would all no-op at non-trivial cost).

    Mirrors ``_assert_schema_matches_models``'s column-only diff (no type
    check — SQLite type affinity makes that fuzzy enough to produce false
    positives; the migration history is the source of truth for type
    evolution, not this check). Two key differences:

    * Returns ``bool`` instead of raising. The fast-path needs a yes/no
      decision, not an exception that aborts startup.
    * Also checks for missing tables (``_assert_schema_matches_models``
      delegates that to ``create_all()`` which runs after it). Here we need
      to know whether the live schema covers the model shape — a missing
      table means ``upgrade head`` still has work to do; we must NOT stamp
      forward. ``create_all()`` runs *after* ``_bootstrap_alembic`` so we
      can't rely on it filling the gap before the stamp decision.

    What this check deliberately does NOT flag:

    * Extra columns or tables in the DB that aren't on the model — those
      are downgrade signals or dead-code remnants, not "missing migration"
      signals. The fast-path only cares whether the model shape is a
      subset of the live schema.

      This blind spot is load-bearing and is why the caller must NOT treat a
      ``True`` here as "there is no pending work". A drop-only revision
      always satisfies this predicate — every model artifact is present
      *because* the revision's job is to remove something the model no
      longer declares. ``_bootstrap_alembic`` compensates by walking the
      pending revisions for destructive operations; see
      ``_revision_is_destructive`` (enhancedchannelmanager-nywpw).
    * Index / view / FK presence — column shape is the load-bearing
      surface that the bd-5w6jz failure cluster manifests on. Indexes are
      either re-creatable cheaply or covered by per-migration idempotency
      guards; views are recreated by 0010 every time anyway.
    * Type / nullability mismatches — same SQLite affinity rationale as
      ``_assert_schema_matches_models``.

    Returns:
        ``True`` if every model table and column is present in ``engine``;
        ``False`` if any are missing (in which case ``upgrade head`` should
        run normally to apply pending migrations).
    """
    from sqlalchemy import inspect

    inspector = inspect(engine)
    # Folded with ``_sqlite_fold_name`` (bead enhancedchannelmanager-lqfds.3).
    # A ``True`` here stamps the database forward, so the fold must never be
    # looser than SQLite's own: it folds ASCII A-Z only, which makes a folded
    # match exactly the table and columns SQLite resolves the model's queries
    # to. SQLite refuses two tables, or two columns of one table, whose names
    # differ only in ASCII case, so a folded name maps to one live name.
    live_tables = {
        _sqlite_fold_name(name): name for name in inspector.get_table_names()
    }

    if _selected_outcomes_shape_error(engine):
        return False

    for table_name, table in Base.metadata.tables.items():
        live_name = live_tables.get(_sqlite_fold_name(table_name))
        if live_name is None:
            return False
        live_columns = {
            _sqlite_fold_name(c["name"]) for c in inspector.get_columns(live_name)
        }
        for column in table.columns:
            if _sqlite_fold_name(column.name) not in live_columns:
                return False
    return True


def get_current_schema_revision(engine=None) -> str:
    """Return the ``alembic_version`` currently applied to the DB, or ``""``."""
    eng = engine if engine is not None else _engine
    if eng is None:
        return ""
    try:
        with eng.connect() as conn:
            row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
            return row[0] if row else ""
    except Exception:
        return ""


def get_alembic_head_revision() -> str:
    """Return the head revision declared in ``alembic/versions/``."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(ALEMBIC_INI_PATH))
        return ScriptDirectory.from_config(cfg).get_current_head() or ""
    except Exception:
        return ""


def init_db() -> None:
    """Initialize the database, creating tables if they don't exist."""
    global _engine, _SessionLocal

    try:
        # Ensure config directory exists
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        logger.debug("[DATABASE] Config directory ensured: %s", CONFIG_DIR)

        database_url = get_database_url()
        logger.info("[DATABASE] Initializing journal database at %s", JOURNAL_DB_FILE)

        # Create engine with SQLite-specific settings.
        #
        # ``poolclass=StaticPool`` IS LOAD-BEARING FOR RESTORE CORRECTNESS, not
        # only for connection economy (bead …-9kwzp.5). Read this before
        # changing it for a concurrency reason.
        #
        # ``routers.backup.restore_backup_initial`` takes
        # ``session: Session = Depends(get_session)`` (it needs the users table
        # to decide whether an anonymous restore is allowed — bead lf29s), so
        # FastAPI holds that session OPEN, with a live SQLite read transaction,
        # across ``_restore_from_zip``'s ``close_db()`` ->
        # ``JOURNAL_DB_FILE.write_bytes()`` -> ``init_db()`` sequence.
        #
        # ``close_db()`` calls ``engine.dispose()``. StaticPool holds exactly
        # ONE shared connection and disposes it regardless of checkout state,
        # so the old connection and its WAL are gone before the new journal.db
        # bytes land. Under SQLAlchemy's DEFAULT QueuePool that is not true: a
        # CHECKED-OUT connection survives ``dispose()``, keeps the pre-restore
        # WAL alive, and replays it over the freshly written database. The
        # security review of the lf29s branch reproduced exactly that — the
        # restore returned 200 with ``integrity_check=ok`` while the instance
        # silently reverted to its pre-restore data. A restore that reports
        # success and discards the backup is the worst failure mode this
        # endpoint has.
        #
        # So this is a real coupling between an engine-configuration choice made
        # here and a correctness property enforced in ``routers/backup.py``.
        # ``tests/unit/test_9kwzp5_staticpool_restore_coupling.py`` fails if this
        # kwarg changes; if you need a different pool, fix restore-initial first
        # (resolve the identity gate without holding a session across the file
        # swap, e.g. open and close a short-lived session inside the guard).
        _engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=False,  # Set to True for SQL debugging
        )
        logger.debug("[DATABASE] Database engine created")

        # Create session factory
        _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)

        # bd-ej995: truncate any pre-existing WAL BEFORE bootstrap reads or
        # migrations write, so the migration timeline runs against a clean
        # baseline. Long-running installs have hit GH #274 where a 1.4 GB
        # WAL stretches the v0.16.0 normalize-names migration past Docker's
        # health-check start_period, marking the container unhealthy and
        # blocking ecm-mcp. This is a no-op on fresh installs (no WAL file
        # yet) and on installs whose checkpointer has been keeping pace.
        # Must run after the engine is created (we need a connection) but
        # before _bootstrap_alembic / _assert_schema_matches_models so the
        # migration path sees the post-truncate state.
        _wal_checkpoint_truncate(_engine)

        # bd-12hxn / GH #473: verify the on-disk DB is not corrupted BEFORE any
        # migration or create_all touches it. Runs after the WAL truncate (so it
        # checks the post-truncate main file) but before _bootstrap_alembic so a
        # malformed file fails the boot loudly with operator guidance instead of
        # corrupting further or surfacing as a cryptic mid-request 500. Uses the
        # cheap quick_check (not full integrity_check) to avoid the GH #274
        # health-check start_period risk on large DBs. No-op for in-memory test
        # DBs and fresh installs.
        _integrity_check(_engine)

        # Import models to register them with Base
        from models import JournalEntry, BandwidthDaily, ChannelWatchStats, HiddenChannelGroup, StreamStats, ScheduledTask, TaskSchedule, TaskExecution, Notification, AlertMethod, TagGroup, Tag, NormalizationRuleGroup, NormalizationRule, User, UserSession, PasswordResetToken, UserIdentity, ChannelPipelineRule, ChannelPipelineExecution, ChannelPipelineConflict, FFmpegProfile, DummyEPGProfile, DummyEPGChannelAssignment, PendingMerge, PendingMergeJournal  # noqa: F401
        from export_models import CloudStorageTarget  # noqa: F401

        # Apply Alembic migrations first so schema tracking is authoritative
        # (see ``docs/database_migrations.md``). For legacy installs we stamp
        # to head rather than re-run DDL that would fail on duplicate tables.
        #
        # bd-zaaey: an Exception here used to be swallowed with a "falling
        # back to create_all()" log line. That fallback is the disease
        # vector — ``create_all`` is a no-op for an existing table, so any
        # partially-applied migration leaves the schema half-broken forever
        # and floods the logs with ``OperationalError: no column named X``
        # WARN lines on every poll. Loud-fail instead: re-raise so the
        # operator sees a boot failure and acts on it, rather than running
        # for days on a silently-broken DB.
        _bootstrap_alembic(_engine)

        # Create all tables (idempotent; no-op on clean Alembic installs but
        # keeps legacy in-process additions working until a proper revision
        # lands for them).
        Base.metadata.create_all(bind=_engine)
        logger.debug("[DATABASE] Database tables created/verified")

        # bd-zaaey defense-in-depth: structural check that every model
        # column exists in the live DB. The ``_BOOTSTRAP_CANARIES`` list
        # above is hand-curated against migrations 0002 + 0004 and does NOT
        # cover later migrations (0006-0010). A user whose ``alembic_version``
        # row is plausible but whose physical schema is missing
        # ``session_telemetry.stream_id`` sailed past every other guard and
        # ran for days with ``[STATS_V2] session_telemetry write failed:
        # ... no column named stream_id`` on every poll. This check is the
        # durable replacement — the model IS the canary list, so any
        # future column added by an unapplied migration is caught at boot.
        _assert_schema_matches_models(_engine)

        # Run migrations for existing tables (add new columns if missing)
        _run_migrations(_engine)

        # NOTE: the boot-time task_schedules null-count gauge publish lives in
        # main.py's startup_event (right after init_db()) rather than here, so
        # database.py does not import observability — that database→observability
        # edge closed the observability↔database static import cycle (bd-0nabr).
        # main.py is the only init_db() caller that runs with the metrics server
        # up; the alembic/backup-restore init_db() paths don't publish gauges.

        # Create demo normalization rule groups if none exist
        _create_demo_normalization_rules()

        # Perform maintenance: purge old journal and bandwidth rows (no VACUUM)
        _perform_maintenance(_engine)

        logger.info(
            "[DATABASE] Journal database initialized successfully (schema rev=%s)",
            get_current_schema_revision(_engine) or "unstamped",
        )
    except Exception as e:
        logger.error("[DATABASE] Failed to initialize database: %s", redact_exception(e))
        raise


def _run_migrations(engine) -> None:
    """Run the one-shot data migrations and legacy-shape heals on every startup.

    Bead enhancedchannelmanager-lqfds.6. This used to also add, one helper per
    column, every column the model now declares (plus the alert_methods
    table). Those branches could no longer run: ``init_db`` is this function's
    only caller, and it calls ``Base.metadata.create_all`` (any missing model
    table) and then ``_assert_schema_matches_models`` (raises on any missing
    model column) first, so every such column exists by the time this runs.
    What was left was only their exact-case probes, which read a column named
    ``VIDEO_BITRATE`` as absent and crashed the boot with "duplicate column
    name". They were removed. What remains acts on data or on legacy columns
    the model does not declare. Its table probes compare with
    ``COLLATE NOCASE`` and its column checks go through
    ``_sqlite_column_names``; both fold ASCII A-Z only, which is how SQLite
    resolves a name, so neither can match a table or column SQLite would not.
    """
    logger.debug("[DATABASE] Checking for database migrations")
    try:
        with engine.connect() as conn:
            # Migrate existing schedules from scheduled_tasks to task_schedules
            _migrate_task_schedules(conn)

            # Remove min_interval_seconds column from alert_methods (v0.8.2-0028)
            _remove_min_interval_seconds_column(conn)

            # Populate built-in tag groups (v0.8.7)
            _populate_builtin_tags(conn)

            # Convert normalization rules from built-in to editable (v0.8.7)
            _convert_normalization_rules_to_editable(conn)

            # Fix tag-group rule action types (v0.8.7)
            _fix_tag_group_action_types(conn)

            # Migrate existing users to user_identities table (v0.12.0 - Account Linking)
            _migrate_user_identities(conn)

            # Drop the legacy normalize_names column if a database still
            # carries it (v0.16.0 - Per-rule normalization). Nothing re-adds
            # it, so this runs DDL at most once (lqfds.7).
            _migrate_normalize_names_to_normalization_group_ids(conn)

            # Flip cleanup task MANUAL -> CRON Sunday 02:00 UTC for existing operators (v0.17.0 - bd-ifmr5)
            _migrate_cleanup_task_manual_to_cron(conn)

            # Flip auto_creation task MANUAL -> INTERVAL 60s for existing operators (ADR-011 - bd-ka7j9)
            _migrate_auto_creation_task_manual_to_interval(conn)

            # Disable the auto_creation TASK ONCE on upgrade — scheduled
            # auto-creation is now opt-in (incident enhancedchannelmanager-i2xad).
            # Runs AFTER the flip above: the flip's interval/60s child-schedule
            # shape is kept (harmless), this corrective disables the parent task
            # so the end-state after all migrations settle is DISABLED — no window
            # where the task is enabled+interval.
            _migrate_disable_auto_creation_schedule(conn)

            # Heal task_schedules rows with NULL next_run_at (v0.17.0 - bd-1weac / bd-p5b8i)
            _heal_task_schedules_null_next_run_at(conn)

            # Strip dangling normalization-group ids from auto_creation_rules
            # orphaned by pre-fix group deletions (GH #465 - bd-miut3)
            _heal_orphaned_normalization_group_refs(conn)

            # Scrub raw exception text stored in profile_conflict_reviews
            # .retry_error before f88y3.14, ONCE; the column never ages out
            # (enhancedchannelmanager-f88y3.17).
            _migrate_scrub_legacy_retry_error(conn)

            # Same for journal_entries, which the journal search matches
            # against as stored (SEC-9 S9-1); batched commits.
            _migrate_scrub_legacy_journal_entries(conn)

            # And the credentials stored in journal snapshots before
            # f88y3.20 (M3U server_url, whole PATCH bodies), under its own
            # marker; batched commits.
            _migrate_scrub_journal_credential_values(conn)

            logger.debug("[DATABASE] All migrations complete - schema is up to date")
    except Exception as e:
        logger.error("[DATABASE] Migration failed: %s", redact_exception(e))
        raise


def _create_demo_normalization_rules() -> None:
    """Create demo normalization rule groups if none exist.

    This creates the 5 demo rule groups (Strip Quality Suffixes, Strip Country Prefixes,
    etc.) that use tag-group-based conditions. Rules are disabled by default.
    """
    try:
        db = _SessionLocal()
        try:
            from normalization_migration import create_demo_rules
            result = create_demo_rules(db, force=False)
            if result.get("skipped"):
                logger.debug("[DATABASE] Demo normalization rules already exist, skipping creation")
            else:
                groups = result.get("groups_created", 0)
                rules = result.get("rules_created", 0)
                if groups > 0:
                    logger.info("[DATABASE] Created %s demo normalization rule groups with %s rules", groups, rules)
        finally:
            db.close()
    except Exception as e:
        logger.warning(
            "[DATABASE] Could not create demo normalization rules: %s", redact_exception_text(e)
        )
        # Non-fatal - don't block startup


def _migrate_task_schedules(conn) -> None:
    """Migrate existing schedules from ScheduledTask to TaskSchedule table."""
    from sqlalchemy import text

    # Check if task_schedules table exists and has any data
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'task_schedules' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] task_schedules table doesn't exist yet, skipping migration")
        return

    # Check if we've already migrated (table has data)
    result = conn.execute(text("SELECT COUNT(*) FROM task_schedules"))
    count = result.fetchone()[0]
    if count > 0:
        logger.debug("[DATABASE] task_schedules already has %s entries, skipping migration", count)
        return

    # Get all scheduled_tasks with non-manual schedules that need migration
    result = conn.execute(text("""
        SELECT task_id, schedule_type, interval_seconds, cron_expression,
               schedule_time, timezone
        FROM scheduled_tasks
        WHERE schedule_type != 'manual'
    """))
    tasks_to_migrate = result.fetchall()

    if not tasks_to_migrate:
        logger.debug("[DATABASE] No scheduled tasks need migration to task_schedules")
        return

    logger.info("[DATABASE] Migrating %s task schedules to new format", len(tasks_to_migrate))

    for task in tasks_to_migrate:
        task_id = task[0]
        schedule_type = task[1]
        interval_seconds = task[2]
        cron_expression = task[3]
        schedule_time = task[4]
        timezone = task[5]

        # Convert old schedule types to new format
        if schedule_type == "interval":
            # Keep as interval
            conn.execute(text("""
                INSERT INTO task_schedules
                (task_id, name, enabled, schedule_type, interval_seconds, timezone, created_at, updated_at)
                VALUES (:task_id, 'Migrated Schedule', 1, 'interval', :interval_seconds, :timezone,
                        datetime('now'), datetime('now'))
            """), {
                "task_id": task_id,
                "interval_seconds": interval_seconds,
                "timezone": timezone or "UTC"
            })
            logger.info("[DATABASE] Migrated %s interval schedule: every %ss", task_id, interval_seconds)

        elif schedule_type == "cron":
            # Convert cron to appropriate type based on expression
            new_schedule = _convert_cron_to_schedule(cron_expression, timezone)
            if new_schedule:
                conn.execute(text("""
                    INSERT INTO task_schedules
                    (task_id, name, enabled, schedule_type, interval_seconds, schedule_time,
                     timezone, days_of_week, day_of_month, created_at, updated_at)
                    VALUES (:task_id, 'Migrated Schedule', 1, :schedule_type, :interval_seconds,
                            :schedule_time, :timezone, :days_of_week, :day_of_month,
                            datetime('now'), datetime('now'))
                """), {
                    "task_id": task_id,
                    **new_schedule
                })
                logger.info("[DATABASE] Migrated %s cron schedule to %s", task_id, new_schedule['schedule_type'])
            else:
                # Fallback to daily if cron can't be converted
                time_str = schedule_time or "03:00"
                conn.execute(text("""
                    INSERT INTO task_schedules
                    (task_id, name, enabled, schedule_type, schedule_time, timezone,
                     created_at, updated_at)
                    VALUES (:task_id, 'Migrated Schedule', 1, 'daily', :schedule_time, :timezone,
                            datetime('now'), datetime('now'))
                """), {
                    "task_id": task_id,
                    "schedule_time": time_str,
                    "timezone": timezone or "UTC"
                })
                logger.info("[DATABASE] Migrated %s cron to daily at %s (cron conversion fallback)", task_id, time_str)

    conn.commit()
    logger.info("[DATABASE] Task schedule migration complete")


def _convert_cron_to_schedule(cron_expr: str, timezone: str) -> dict:
    """
    Convert a cron expression to the new schedule format.
    Returns a dict with schedule parameters or None if can't convert.
    """
    if not cron_expr:
        return None

    parts = cron_expr.strip().split()
    if len(parts) != 5:
        return None

    minute, hour, day_of_month, month, day_of_week = parts

    # Check for interval patterns (e.g., */30 * * * * = every 30 minutes)
    if minute.startswith("*/") and hour == "*" and day_of_month == "*" and month == "*" and day_of_week == "*":
        try:
            minutes = int(minute[2:])
            return {
                "schedule_type": "interval",
                "interval_seconds": minutes * 60,
                "schedule_time": None,
                "timezone": timezone or "UTC",
                "days_of_week": None,
                "day_of_month": None,
            }
        except ValueError:
            pass

    if hour.startswith("*/") and day_of_month == "*" and month == "*" and day_of_week == "*":
        try:
            hours = int(hour[2:])
            return {
                "schedule_type": "interval",
                "interval_seconds": hours * 3600,
                "schedule_time": None,
                "timezone": timezone or "UTC",
                "days_of_week": None,
                "day_of_month": None,
            }
        except ValueError:
            pass

    # Check for daily pattern (e.g., 0 3 * * * = daily at 3:00 AM)
    if day_of_month == "*" and month == "*" and day_of_week == "*":
        try:
            h = int(hour) if hour != "*" else 0
            m = int(minute) if minute != "*" else 0
            return {
                "schedule_type": "daily",
                "interval_seconds": None,
                "schedule_time": f"{h:02d}:{m:02d}",
                "timezone": timezone or "UTC",
                "days_of_week": None,
                "day_of_month": None,
            }
        except ValueError:
            pass

    # Check for weekly pattern (e.g., 0 3 * * 0,3,6 = specific days of week)
    if day_of_month == "*" and month == "*" and day_of_week != "*":
        try:
            h = int(hour) if hour != "*" else 0
            m = int(minute) if minute != "*" else 0
            # Parse day_of_week (can be comma-separated or ranges)
            days = []
            for part in day_of_week.split(","):
                if "-" in part:
                    start, end = part.split("-")
                    days.extend(range(int(start), int(end) + 1))
                else:
                    days.append(int(part))
            return {
                "schedule_type": "weekly",
                "interval_seconds": None,
                "schedule_time": f"{h:02d}:{m:02d}",
                "timezone": timezone or "UTC",
                "days_of_week": ",".join(str(d) for d in sorted(set(days))),
                "day_of_month": None,
            }
        except ValueError:
            pass

    # Check for monthly pattern (e.g., 0 3 15 * * = 15th of each month)
    if day_of_month != "*" and month == "*" and day_of_week == "*":
        try:
            h = int(hour) if hour != "*" else 0
            m = int(minute) if minute != "*" else 0
            dom = int(day_of_month)
            return {
                "schedule_type": "monthly",
                "interval_seconds": None,
                "schedule_time": f"{h:02d}:{m:02d}",
                "timezone": timezone or "UTC",
                "days_of_week": None,
                "day_of_month": dom,
            }
        except ValueError:
            pass

    # Can't convert this cron expression
    return None


def _remove_min_interval_seconds_column(conn) -> None:
    """Remove min_interval_seconds column from alert_methods table (v0.8.2-0028).

    This column was removed in v0.8.2-0025 but existing databases still have it
    with a NOT NULL constraint, causing inserts to fail.
    SQLite requires table recreation to drop columns in older versions.
    """
    from sqlalchemy import text

    # Check if min_interval_seconds column exists
    # Folded like SQLite (bead lqfds.6): MIN_INTERVAL_SECONDS is this column.
    columns = _sqlite_column_names(conn, "alert_methods")

    if "min_interval_seconds" not in columns:
        logger.debug("[DATABASE] min_interval_seconds column already removed from alert_methods")
        return

    logger.info("[DATABASE] Removing min_interval_seconds column from alert_methods table")

    # SQLite table recreation to drop the column
    # 1. Create new table without the column
    conn.execute(text("""
        CREATE TABLE alert_methods_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(100) NOT NULL,
            method_type VARCHAR(50) NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT 1,
            config TEXT NOT NULL,
            notify_info BOOLEAN NOT NULL DEFAULT 0,
            notify_success BOOLEAN NOT NULL DEFAULT 1,
            notify_warning BOOLEAN NOT NULL DEFAULT 1,
            notify_error BOOLEAN NOT NULL DEFAULT 1,
            alert_sources TEXT,
            last_sent_at DATETIME,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    # 2. Copy data from old table (excluding min_interval_seconds)
    # Build column list dynamically based on what exists in both tables
    new_columns = ["id", "name", "method_type", "enabled", "config",
                   "notify_info", "notify_success", "notify_warning", "notify_error",
                   "last_sent_at", "created_at", "updated_at"]

    # Add alert_sources if it exists in old table
    if "alert_sources" in columns:
        new_columns.append("alert_sources")

    cols_str = ", ".join(new_columns)
    conn.execute(text(f"INSERT INTO alert_methods_new ({cols_str}) SELECT {cols_str} FROM alert_methods"))

    # 3. Drop old table
    conn.execute(text("DROP TABLE alert_methods"))

    # 4. Rename new table
    conn.execute(text("ALTER TABLE alert_methods_new RENAME TO alert_methods"))

    # 5. Recreate indexes
    conn.execute(text("CREATE INDEX idx_alert_method_type ON alert_methods (method_type)"))
    conn.execute(text("CREATE INDEX idx_alert_method_enabled ON alert_methods (enabled)"))

    conn.commit()
    logger.info("[DATABASE] Migration complete: removed min_interval_seconds column from alert_methods")


def _populate_builtin_tags(conn) -> None:
    """Populate built-in tag groups and tags (v0.8.7).

    Creates the following built-in tag groups:
    - Quality Tags: HD, FHD, UHD, 4K, SD, 1080P, etc.
    - Country Tags: US, UK, CA, AU, BR, etc.
    - Timezone Tags: EST, PST, ET, PT, etc.
    - League Tags: NFL, NBA, MLB, NHL, etc.
    - Network Tags: PPV, LIVE, BACKUP, VIP, etc.

    Tag groups are built-in (immutable group names) but users can add custom tags.
    """
    from sqlalchemy import text

    # Check if tag_groups table exists
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'tag_groups' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] tag_groups table doesn't exist yet, skipping built-in tags population")
        return

    # Sync built-in tags - adds any missing groups and tags
    # This runs on every startup to ensure new built-in tags are added to existing installations
    logger.debug("[DATABASE] Syncing built-in tag groups and tags")

    # Define built-in tag groups and their tags
    builtin_groups = {
        "Quality Tags": {
            "description": "Video quality indicators (HD, 4K, etc.)",
            "tags": [
                "HD", "FHD", "UHD", "4K", "8K", "SD",
                "1080P", "1080I", "720P", "480P",
                # UHD resolution suffixes (bead lecyo): providers label 4K/8K
                # streams by pixel height ("2160P" = 4K, "4320P" = 8K) or,
                # loosely, by width ("3840P" = 4K)
                "2160P", "3840P", "4320P",
                "HEVC", "H264", "H265"
            ]
        },
        "Country Tags": {
            "description": "Country codes and abbreviations",
            "tags": [
                # North America
                "US", "CA", "MX",
                # Central America & Caribbean
                "CR", "PA", "CU", "DO", "PR", "JM",
                # South America
                "BR", "AR", "CL", "CO", "PE", "VE", "EC", "UY", "PY", "BO",
                # Western Europe
                "UK", "GB", "DE", "FR", "ES", "IT", "NL", "BE", "PT", "AT", "CH", "IE",
                # Northern Europe
                "SE", "NO", "DK", "FI", "IS",
                # Eastern Europe
                "PL", "CZ", "SK", "HU", "RO", "BG", "HR", "SI", "RS", "UA", "RU", "BY",
                # Southern Europe
                "GR", "TR", "CY", "MT",
                # Middle East
                "AE", "SA", "QA", "KW", "BH", "OM", "IL", "JO", "LB", "IQ", "IR", "SY",
                # North Africa
                "EG", "MA", "DZ", "TN", "LY",
                # Sub-Saharan Africa
                "ZA", "NG", "KE", "GH", "ET", "TZ", "UG",
                # South Asia
                "IN", "PK", "BD", "LK", "NP",
                # East Asia
                "CN", "JP", "KR", "TW", "HK", "MO",
                # Southeast Asia
                "SG", "MY", "TH", "VN", "PH", "ID", "MM",
                # Oceania
                "AU", "NZ", "FJ",
                # Common alpha-3 / regional codes (for merge_streams core-name matching)
                "USA", "CAN", "GBR", "AUS", "NZL", "MEX", "BRA",
                "LATAM", "LATINO", "LATIN"
            ]
        },
        "Timezone Tags": {
            "description": "Timezone abbreviations",
            "tags": [
                # Universal
                "UTC", "GMT",
                # US/Canada
                "EST", "EDT", "ET", "CST", "CDT", "CT", "MST", "MDT", "MT",
                "PST", "PDT", "PT", "AST", "ADT", "HST", "AKST", "AKDT",
                # Europe
                "CET", "CEST", "EET", "EEST", "WET", "WEST", "EAST", "BST", "IST",
                # Asia - East
                "JST", "KST", "CST", "HKT", "PHT", "SGT", "MYT", "WIB", "WITA", "WIT",
                # Asia - South
                "IST", "PKT", "BST", "NPT", "BTT",
                # Asia - Central/West
                "ICT", "THA", "MMT",
                # Middle East
                "GST", "AST", "IRST", "TRT", "IDT",
                # Australia/Pacific
                "AEST", "AEDT", "ACST", "ACDT", "AWST", "NZST", "NZDT", "FJT",
                # Americas (non-US)
                "BRT", "BRST", "ART", "CLT", "CLST", "COT", "PET", "VET", "ECT",
                # Africa
                "CAT", "EAT", "WAT", "SAST", "CET"
            ]
        },
        "League Tags": {
            "description": "Sports league abbreviations",
            "tags": [
                # US Major Leagues
                "NFL", "NBA", "MLB", "NHL", "MLS",
                # US College & Other
                "NCAA", "NCAAF", "NCAAB", "WNBA", "NWSL", "CFL", "XFL", "USFL",
                # Soccer/Football - International
                "FIFA", "UEFA", "UCL", "UEL",
                # Soccer/Football - Europe
                "EPL", "LA LIGA", "SERIE A", "BUNDESLIGA", "LIGUE 1",
                "PREMIER LEAGUE", "FA CUP", "EREDIVISIE",
                # Soccer/Football - Americas
                "LIGA MX", "CPL", "CONMEBOL", "CONCACAF",
                # Combat Sports
                "UFC", "WWE", "AEW", "BELLATOR", "ONE", "PFL", "BOXING",
                # Golf
                "PGA", "LPGA", "LIV", "DP WORLD",
                # Tennis
                "ATP", "WTA", "US OPEN", "WIMBLEDON", "ROLAND GARROS",
                # Motorsports
                "F1", "NASCAR", "INDYCAR", "MOTOGP", "WRC", "NHRA",
                # Basketball - International
                "FIBA", "EUROLEAGUE",
                # Hockey - US Minor Leagues
                "AHL", "ECHL", "USHL", "SPHL",
                # Hockey - International
                "IIHF", "KHL",
                # Cricket (CPL already listed under Soccer/Football - Americas)
                "IPL", "BBL", "PSL", "ICC",
                # Rugby
                "SIX NATIONS", "SUPER RUGBY", "NRL", "PREMIERSHIP RUGBY",
                # Australian Sports
                "AFL", "A-LEAGUE",
                # Other
                "OLYMPICS", "X GAMES", "ACL"
            ]
        },
        "State/Province Tags": {
            "description": "US state/territory and Canadian province abbreviations",
            "case_sensitive": True,
            "tags": [
                # US states
                "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
                "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
                "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
                "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
                "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
                # US territories
                "DC", "PR", "GU", "VI",
                # Canadian provinces/territories
                "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE",
                "QC", "SK", "YT",
            ]
        },
        "Abbreviation Tags": {
            "description": "Network and channel abbreviations to preserve during title-casing",
            "tags": [
                # Major US broadcast networks
                "ABC", "CBS", "NBC", "FOX", "PBS", "CW",
                # Cable networks
                "ESPN", "ESPNU", "ESPN2", "HBO", "AMC", "BET", "OWN", "ION",
                "USA", "TNT", "TBS", "FX", "FXX", "TCM", "CNN", "HLN",
                "MSNBC", "CNBC", "HGTV", "TLC", "CMT", "VH1", "MTV",
                "BRAVO", "STARZ", "EPIX", "REELZ", "FUSE", "VICE",
                # Regional sports / specialty
                "MASN", "NLSE", "NESN", "NBCSN", "NBCLX", "MSGSN",
                "MSG", "SNY", "YES", "BALLY",
                "OANN", "INSP", "EWTN",
                # Callsign-pattern (W/K) stations users can add to
                "WGN", "KGO", "WPIX",
                # Public / government / specialty
                "C-SPAN", "CSPAN",
                # Tech / streaming
                "A&E", "AT&T", "TV",
                # Common city/location abbreviations
                "NYC", "LA", "DC", "SF",
                # Major sports leagues (also in League Tags for stripping)
                "NFL", "NBA", "MLB", "NHL", "MLS", "UFC", "WWE", "AEW",
                "PGA", "ATP", "WTA", "F1", "ACL", "NRL", "AFL",
                "NCAA", "WNBA", "CFL", "XFL",
                # Common suffixes to preserve
                "HD", "SD", "FHD", "UHD", "4K",
            ]
        },
        "Small Word Tags": {
            "description": "Words to keep lowercase during title-casing (prepositions, articles, conjunctions)",
            "tags": [
                # English
                "a", "an", "the", "and", "but", "or", "for", "nor",
                "of", "at", "by", "to", "in", "on", "vs", "via", "my",
                # Spanish / Portuguese
                "en", "de", "el", "la", "le", "y", "del", "los", "las",
                "dos", "das", "por", "con", "sin",
                # French
                "du", "des", "les", "et", "ou", "au", "aux",
            ]
        },
        "Network Tags": {
            "description": "Network and stream type indicators",
            "tags": ["PPV", "LIVE", "BACKUP", "VIP", "PREMIUM", "24/7", "REPLAY"]
        },
        "Provider Tags": {
            "description": "Provider source indicators, often in parentheses like (S) or (H)",
            "tags": ["S", "H", "A", "E", "F", "D"]
        }
    }

    groups_created = 0
    tags_added = 0

    for group_name, group_data in builtin_groups.items():
        # Check if group exists
        result = conn.execute(text("SELECT id FROM tag_groups WHERE name = :name"), {"name": group_name})
        row = result.fetchone()

        if row:
            group_id = row[0]
        else:
            # Create the group
            conn.execute(text("""
                INSERT INTO tag_groups (name, description, is_builtin, created_at, updated_at)
                VALUES (:name, :description, 1, datetime('now'), datetime('now'))
            """), {"name": group_name, "description": group_data["description"]})
            result = conn.execute(text("SELECT id FROM tag_groups WHERE name = :name"), {"name": group_name})
            group_id = result.fetchone()[0]
            groups_created += 1
            logger.info("[DATABASE] Created built-in group '%s'", group_name)

        # Get existing tags for this group
        result = conn.execute(text("SELECT value, case_sensitive FROM tags WHERE group_id = :group_id"), {"group_id": group_id})
        existing_tags = {row[0]: row[1] for row in result.fetchall()}

        # Deduplicate the tag list (in case of duplicates like CPL)
        unique_tags = list(dict.fromkeys(group_data["tags"]))
        group_case_sensitive = 1 if group_data.get("case_sensitive") else 0

        # Insert missing tags and fix case_sensitive if needed
        for tag_value in unique_tags:
            if tag_value not in existing_tags:
                conn.execute(text("""
                    INSERT INTO tags (group_id, value, case_sensitive, enabled, is_builtin)
                    VALUES (:group_id, :value, :case_sensitive, 1, 1)
                """), {"group_id": group_id, "value": tag_value, "case_sensitive": group_case_sensitive})
                tags_added += 1
            elif existing_tags[tag_value] != group_case_sensitive:
                # Fix case_sensitive flag on existing tags
                conn.execute(text("""
                    UPDATE tags SET case_sensitive = :case_sensitive
                    WHERE group_id = :group_id AND value = :value
                """), {"case_sensitive": group_case_sensitive, "group_id": group_id, "value": tag_value})
                tags_added += 1

    conn.commit()

    if groups_created > 0 or tags_added > 0:
        logger.info("[DATABASE] Built-in tags sync complete: %s groups created, %s tags added", groups_created, tags_added)
    else:
        logger.debug("[DATABASE] Built-in tags sync complete: no changes needed")


def _convert_normalization_rules_to_editable(conn) -> None:
    """Convert normalization rule groups and rules from built-in to editable (v0.8.7).

    This migration changes is_builtin from 1 to 0 for all normalization rules,
    making them fully editable and deletable by users. Preserves all other
    settings (enabled status, customizations, etc.).
    """
    from sqlalchemy import text

    # Check if normalization_rule_groups table exists
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'normalization_rule_groups' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] normalization_rule_groups table doesn't exist yet, skipping conversion")
        return

    # Count how many built-in rules exist
    result = conn.execute(text("SELECT COUNT(*) FROM normalization_rule_groups WHERE is_builtin = 1"))
    builtin_groups = result.fetchone()[0]

    result = conn.execute(text("SELECT COUNT(*) FROM normalization_rules WHERE is_builtin = 1"))
    builtin_rules = result.fetchone()[0]

    if builtin_groups == 0 and builtin_rules == 0:
        logger.debug("[DATABASE] No built-in normalization rules to convert")
        return

    # Convert all built-in rule groups to editable
    if builtin_groups > 0:
        conn.execute(text("UPDATE normalization_rule_groups SET is_builtin = 0 WHERE is_builtin = 1"))
        logger.info("[DATABASE] Converted %s normalization rule groups from built-in to editable", builtin_groups)

    # Convert all built-in rules to editable
    if builtin_rules > 0:
        conn.execute(text("UPDATE normalization_rules SET is_builtin = 0 WHERE is_builtin = 1"))
        logger.info("[DATABASE] Converted %s normalization rules from built-in to editable", builtin_rules)

    conn.commit()


def _fix_tag_group_action_types(conn) -> None:
    """Fix action types for tag-group-based normalization rules (v0.8.7).

    Rules using tag_group conditions with prefix/suffix position should use
    strip_prefix/strip_suffix instead of 'remove' to properly handle
    separator characters (: | - /).
    """
    from sqlalchemy import text

    # Check if normalization_rules table exists
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'normalization_rules' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] normalization_rules table doesn't exist yet, skipping action type fix")
        return

    # Update prefix rules: remove -> strip_prefix
    result = conn.execute(text("""
        UPDATE normalization_rules
        SET action_type = 'strip_prefix'
        WHERE condition_type = 'tag_group'
          AND tag_match_position = 'prefix'
          AND action_type = 'remove'
    """))
    prefix_updated = result.rowcount

    # Update suffix rules: remove -> strip_suffix
    result = conn.execute(text("""
        UPDATE normalization_rules
        SET action_type = 'strip_suffix'
        WHERE condition_type = 'tag_group'
          AND tag_match_position = 'suffix'
          AND action_type = 'remove'
    """))
    suffix_updated = result.rowcount

    total_updated = prefix_updated + suffix_updated
    if total_updated > 0:
        conn.commit()
        logger.info("[DATABASE] Fixed %s tag-group rules to use strip_prefix/strip_suffix actions", total_updated)
    else:
        logger.debug("[DATABASE] No tag-group rules needed action type fixes")


def _migrate_user_identities(conn) -> None:
    """Migrate existing users to user_identities table (v0.12.0 - Account Linking).

    For each existing user, creates a UserIdentity row from their current
    auth_provider, external_id, and username. This populates the new
    user_identities table with existing authentication data.
    """
    from sqlalchemy import text

    # Check if user_identities table exists
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'user_identities' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] user_identities table doesn't exist yet, skipping migration")
        return

    # Check if users table exists
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'users' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] users table doesn't exist yet, skipping migration")
        return

    # Check if we've already migrated (table has data)
    result = conn.execute(text("SELECT COUNT(*) FROM user_identities"))
    count = result.fetchone()[0]
    if count > 0:
        logger.debug("[DATABASE] user_identities already has %s entries, skipping migration", count)
        return

    # Get all existing users
    result = conn.execute(text("""
        SELECT id, username, auth_provider, external_id
        FROM users
    """))
    users = result.fetchall()

    if not users:
        logger.debug("[DATABASE] No users to migrate to user_identities")
        return

    logger.info("[DATABASE] Migrating %s users to user_identities table", len(users))

    migrated_count = 0
    for user in users:
        user_id, username, auth_provider, external_id = user

        # For local users, external_id is null
        # For external providers, external_id is the provider's user ID
        try:
            conn.execute(text("""
                INSERT INTO user_identities
                (user_id, provider, external_id, identifier, linked_at)
                VALUES (:user_id, :provider, :external_id, :identifier, datetime('now'))
            """), {
                "user_id": user_id,
                "provider": auth_provider or "local",
                "external_id": external_id,
                "identifier": username,
            })
            migrated_count += 1
        except Exception as e:
            logger.warning(
                "[DATABASE] Failed to migrate user %s (%s): %s",
                user_id, username, redact_exception_text(e),
            )

    conn.commit()
    logger.info("[DATABASE] Migrated %s users to user_identities table", migrated_count)


def _migrate_normalize_names_to_normalization_group_ids(conn) -> None:
    """Migrate normalize_names boolean to normalization_group_ids JSON array.

    Bead enhancedchannelmanager-lqfds.7. A v0.12.0 helper used to add
    ``normalize_names`` back on every start, so this dropped it again on every
    start: two table rebuilds per boot for nothing. That helper is gone; a
    column it added held only its default 0, which the copy below ignores.
    Every database ``init_db`` accepts already has ``normalization_group_ids``
    (a baseline column the schema check requires), so from a boot only the
    drop can still run, once, on a database that still carries the column.
    The copy branch is kept for the shape it was written for.
    """
    import json
    from sqlalchemy import text

    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'auto_creation_rules' COLLATE NOCASE"
    ))
    if not result.fetchone():
        return

    columns = _sqlite_column_names(conn, "auto_creation_rules")

    if "normalization_group_ids" not in columns:
        logger.info("[DATABASE] Adding normalization_group_ids column to auto_creation_rules")
        conn.execute(text("ALTER TABLE auto_creation_rules ADD COLUMN normalization_group_ids TEXT"))

        # Migrate existing data: rules with normalize_names=1 get all enabled group IDs
        if "normalize_names" in columns:
            # Check if normalization_rule_groups table exists
            has_groups = conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table' AND name = 'normalization_rule_groups' COLLATE NOCASE"
            )).fetchone()
            if has_groups:
                groups = conn.execute(text(
                    "SELECT id FROM normalization_rule_groups WHERE enabled = 1 ORDER BY priority"
                )).fetchall()
                all_group_ids = json.dumps([g[0] for g in groups]) if groups else "[]"
            else:
                all_group_ids = "[]"

            # Rules with normalize_names=True get all enabled groups
            conn.execute(text(
                "UPDATE auto_creation_rules SET normalization_group_ids = :ids WHERE normalize_names = 1"
            ), {"ids": all_group_ids})

        conn.commit()
        logger.info("[DATABASE] Migration complete: added normalization_group_ids column")

    # Drop legacy normalize_names column now that data is migrated
    # Re-read columns in case they changed above
    columns = _sqlite_column_names(conn, "auto_creation_rules")
    if "normalize_names" in columns:
        logger.info("[DATABASE] Dropping legacy normalize_names column from auto_creation_rules")
        conn.execute(text("ALTER TABLE auto_creation_rules DROP COLUMN normalize_names"))
        conn.commit()
        logger.info("[DATABASE] Migration complete: dropped normalize_names column")


def _perform_maintenance(engine) -> None:
    """Perform database maintenance on startup: purge old journal and bandwidth rows."""
    from sqlalchemy import delete, text
    from datetime import datetime, timedelta
    from models import JournalEntry, journal_purgeable

    PURGE_DAYS = 30  # Keep 30 days of journal entries

    with engine.connect() as conn:
        try:
            # Purge old journal entries, except the rows a Channel Pipeline
            # rollback retry reads for a run whose rollback is incomplete
            # (bead hjtln.35, the exemption CleanupTask applies). Only the
            # flag is held here, not in-flight rollbacks: init_db runs at
            # process start and after a backup restore, and the restore
            # replaces the database, so a rollback claimed before it was
            # working against a database that is gone.
            cutoff_date = datetime.utcnow() - timedelta(days=PURGE_DAYS)
            result = conn.execute(
                delete(JournalEntry.__table__).where(
                    JournalEntry.timestamp < cutoff_date,
                    journal_purgeable(_rollback_incomplete_execution_ids(conn)),
                )
            )
            deleted_count = result.rowcount
            if deleted_count > 0:
                logger.info("[DATABASE] Purged %s journal entries older than %s days", deleted_count, PURGE_DAYS)

            # Purge old bandwidth records (keep 1 year)
            bandwidth_cutoff = datetime.utcnow() - timedelta(days=365)
            result = conn.execute(
                text("DELETE FROM bandwidth_daily WHERE date < :cutoff"),
                {"cutoff": bandwidth_cutoff.date()}
            )
            if result.rowcount > 0:
                logger.info("[DATABASE] Purged %s bandwidth records older than 1 year", result.rowcount)

            conn.commit()

            # No VACUUM here (bead ykq87 / GH #1254). Startup has not pruned
            # the large tables, and an unguarded VACUUM of an unpruned database
            # on a nearly full volume filled /config and left a WAL as big as
            # the database. The pages freed above are reused by later writes;
            # the Database Cleanup task prunes everything first and then runs
            # the free-space-guarded VACUUM (vacuum_if_space_allows).

        except Exception as e:
            logger.error("[DATABASE] Database maintenance failed: %s", redact_exception(e))

    # NOTE: the post-init DB-size gauge publish (ecm_database_size_bytes /
    # ecm_database_wal_size_bytes) lives in main.py's startup_event rather
    # than here, so database.py does not import observability — that
    # database→observability edge closed the observability↔database static
    # import cycle (bd-0nabr). See the matching note in init_db().


def _rollback_incomplete_execution_ids(conn) -> list[int]:
    """Channel Pipeline runs whose rollback is incomplete (bead hjtln.35).

    Empty when the column is absent (a schema before revision 0065 has no
    flagged runs), so the startup purge never fails on it.
    """
    from sqlalchemy import inspect, text

    # Folded like SQLite (bead lqfds.6): an exact miss on ROLLBACK_INCOMPLETE
    # returned no ids, so the purge dropped the rows a rollback retry needs.
    columns = {
        _sqlite_fold_name(column["name"])
        for column in inspect(conn).get_columns("auto_creation_executions")
    } if inspect(conn).has_table("auto_creation_executions") else set()
    if "rollback_incomplete" not in columns:
        return []
    return list(conn.execute(text(
        "SELECT id FROM auto_creation_executions WHERE rollback_incomplete = 1"
    )).scalars())


def close_db() -> None:
    """Close the database engine and session factory.

    Used during backup restore to safely replace the database file.
    Call init_db() after to reinitialize.
    """
    global _engine, _SessionLocal
    if _engine:
        _engine.dispose()
        logger.info("[DATABASE] Database engine disposed")
    _engine = None
    _SessionLocal = None


def _migrate_cleanup_task_manual_to_cron(conn) -> None:
    """Flip cleanup task from MANUAL to CRON Sunday 02:00 UTC for existing operators (bd-ifmr5).

    bd-ygoqr (PR #289) changed the ``CleanupTask`` constructor default from
    ``ScheduleType.MANUAL`` to ``ScheduleType.CRON`` (``0 2 * * 0``) so the
    journal/task-execution/stream_stats retention windows actually enforce
    on fresh installs. But existing installs already have a persisted
    ``scheduled_tasks`` row written at first-boot with ``schedule_type='manual'``,
    and ``task_registry.TaskRegistry.sync_from_database`` faithfully
    rehydrates it — so the bd-ygoqr fix never reaches operators who
    upgraded into v0.17.0, exactly the population GH #243 is about.

    Why not an Alembic migration: ``_bootstrap_alembic``'s bd-5w6jz fast-path
    (see ``_schema_matches_head``) stamps ``alembic_version`` forward to head
    when the live schema already covers the model shape. For every existing
    v0.17.0 install, the ``scheduled_tasks`` table + columns are already
    present, so a regular ALembic data migration would be SILENTLY SKIPPED
    by the fast-path stamp-forward. ``_run_migrations`` runs unconditionally
    every startup and uses WHERE-clause idempotency, which is exactly the
    shape this fix needs.

    Idempotency: the ``schedule_type='manual'`` predicate is the natural gate.
    - Operator already on CRON or INTERVAL: WHERE matches zero rows, no-op.
    - Fresh install (no DB row yet): WHERE matches zero rows, no-op.
    - Already-migrated install (CRON after previous run): WHERE matches
      zero rows, no-op (second startup logs nothing).

    Operator caveat documented in CHANGELOG: an operator who deliberately
    set MANUAL via the UI will be flipped to CRON by this one-time
    migration. They can re-set MANUAL from Settings -> Tasks afterwards.
    The migration assumes MANUAL was the historical default (it was) and
    not an explicit operator choice (it usually wasn't, per GH #243).
    """
    from sqlalchemy import text

    # Guard against the table not existing yet (extremely defensive — the
    # scheduled_tasks table is baseline schema and create_all() ensures it
    # exists before _run_migrations runs, but matches the rest of this file).
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'scheduled_tasks' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug("[DATABASE] scheduled_tasks table doesn't exist yet, skipping cleanup MANUAL->CRON migration")
        return

    update = conn.execute(text(
        "UPDATE scheduled_tasks "
        "SET schedule_type='cron', cron_expression='0 2 * * 0' "
        "WHERE task_id='cleanup' AND schedule_type='manual'"
    ))
    if update.rowcount > 0:
        logger.info(
            "[DATABASE] Flipped cleanup task schedule MANUAL -> CRON Sunday 02:00 UTC "
            "for %d existing operator(s) (bd-ifmr5)",
            update.rowcount,
        )
        conn.commit()


def _migrate_auto_creation_task_manual_to_interval(conn) -> None:
    """Flip the auto_creation task MANUAL -> INTERVAL 60s for existing operators
    (ADR-011, bd-ka7j9).

    ADR-011 decoupled M3U refresh from auto-creation: auto-creation is no longer
    hard-chained as a side-effect of the refresh task. Instead the
    ``ChannelPipelineTask`` self-fires on an INTERVAL schedule (~60s) and a top-of-run
    guard runs the post-refresh pipeline only when a new refresh watermark is
    available. The constructor default flipped MANUAL -> INTERVAL (60s), but
    existing installs already have a persisted ``scheduled_tasks`` row with
    ``schedule_type='manual'`` that ``TaskRegistry.sync_from_database`` faithfully
    rehydrates — so the new behavior would never reach upgraders without this
    one-time migration. Mirrors ``_migrate_cleanup_task_manual_to_cron`` (bd-ifmr5),
    including the "why not Alembic" reasoning (the bd-5w6jz fast-path would
    silently skip a data-only Alembic migration).

    We set ``interval_seconds=60`` alongside the type so ``sync_from_database`` /
    ``_create_default_task_schedule`` materialize a ``task_schedules`` row with a
    non-NULL ``next_run_at`` (``calculate_next_run`` returns None for
    interval_seconds <= 0 — the bd-1weac silent-skip trap). ``next_run_at`` is
    reset to NULL on the ``scheduled_tasks`` row so the registry recomputes it.

    Idempotency: the ``schedule_type='manual'`` predicate is the gate — an
    operator already on INTERVAL, a fresh install (no row yet), and a
    previously-migrated install all match zero rows. Operator caveat (CHANGELOG):
    an operator who deliberately set MANUAL via the UI will be flipped to
    INTERVAL once; auto-creation only actually runs when a run_on_refresh rule
    exists and a refresh has occurred, so the practical effect for an operator
    with no run_on_refresh rules is nil.

    Reconciliation with the opt-in model (enhancedchannelmanager-i2xad): this
    flip changes the schedule TYPE only and never sets ``enabled``. The
    corrective ``_migrate_disable_auto_creation_schedule`` runs immediately after
    it in ``_run_migrations`` and disables the PARENT task, so the settled
    end-state on an upgrading instance is an interval/60s child schedule with the
    task DISABLED. There is no window where the task is enabled+interval (both
    run before the task engine arms).
    """
    from sqlalchemy import text

    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'scheduled_tasks' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug(
            "[DATABASE] scheduled_tasks table doesn't exist yet, skipping "
            "auto_creation MANUAL->INTERVAL migration"
        )
        return

    update = conn.execute(text(
        "UPDATE scheduled_tasks "
        "SET schedule_type='interval', interval_seconds=60, next_run_at=NULL "
        "WHERE task_id='auto_creation' AND schedule_type='manual'"
    ))
    if update.rowcount > 0:
        logger.info(
            "[DATABASE] Flipped auto_creation task schedule MANUAL -> INTERVAL 60s "
            "for %d existing operator(s) (ADR-011, bd-ka7j9)",
            update.rowcount,
        )
        conn.commit()


def _ensure_oneshot_migrations_table(conn) -> None:
    """Create the ``ecm_oneshot_migrations`` marker table if it is absent.

    Probes ``sqlite_master`` first, so a boot of a database that already has
    it runs no DDL (bead enhancedchannelmanager-lqfds.7); the probe folds case
    the way SQLite resolves names.
    """
    from sqlalchemy import text

    if conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name = 'ecm_oneshot_migrations' COLLATE NOCASE"
    )).fetchone():
        return
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS ecm_oneshot_migrations ("
        "name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    ))


def _migrate_disable_auto_creation_schedule(conn) -> None:
    """Disable the auto_creation TASK ONCE on upgrade (incident i2xad).

    ADR-011 Phase 2 (bd-ka7j9) shipped auto-creation as a self-firing ~60s
    INTERVAL task seeded ENABLED, plus ``_migrate_auto_creation_task_manual_to_interval``
    (above) which flips an existing install's persisted ``scheduled_tasks`` row
    ``manual -> interval`` and leaves it ENABLED. The net effect on upgrade was
    that auto-creation began firing autonomously on every instance — the
    production incident this migration corrects (enhancedchannelmanager-i2xad).

    Policy decision: scheduled auto-creation is now OPT-IN (disabled by default), and
    already-flipped-and-enabled instances are auto-corrected on upgrade by
    disabling auto-creation once. The PO has ACCEPTED that this also disables it
    for an operator who *deliberately* enabled it — we cannot reliably
    distinguish a deliberate enable from the migration-driven enable, so the
    disable is unconditional. Operators re-opt-in via the UI, which persists
    (this one-time migration does not re-run — see the marker).

    WHAT IS DISABLED — the PARENT task row only (``scheduled_tasks.enabled=0``),
    NOT the child ``task_schedules`` cadence row. task_engine gates firing on
    BOTH the child schedule's ``enabled`` AND the parent task's ``enabled``, so
    disabling the parent alone fully stops autonomous firing. We deliberately
    LEAVE the child schedule enabled so that opt-in is a single operator action:
    the prominent "Enabled" task toggle (UI list + editor → ``PATCH /api/tasks/{id}``)
    flips the parent, and with the child already enabled the task then fires on
    its 60s cadence. Disabling the child too would make that toggle a no-op
    trap — the task would read "Enabled" yet never run (the child stays off and
    the engine's child-``enabled`` filter excludes it).

    Why ``_run_migrations`` and not Alembic: the bd-5w6jz smart-bootstrap
    fast-path stamps ``alembic_version`` forward to head when the live schema
    already covers the model shape. A *data-only* Alembic migration adds no
    schema, so on every already-flipped install (the exact population we must
    fix) the fast-path would stamp past it WITHOUT running its DML — silently
    skipping the correction. ``_run_migrations`` runs unconditionally every
    startup, which is what this fix needs. This is the same reasoning recorded
    for the sibling flip migration and in ADR-011 §D2.

    One-time gate: because ``_run_migrations`` runs on EVERY startup, an
    unconditional disable would re-stomp an operator who later re-enabled
    auto-creation (breaking opt-in). A persisted marker row in
    ``ecm_oneshot_migrations`` makes the disable run exactly once, reproducing
    Alembic's once-only semantics in the ``_run_migrations`` path. The marker
    table is deliberately NOT a SQLAlchemy model: it is internal migration
    bookkeeping, never read by the app, and kept out of ``Base.metadata`` so the
    Alembic drift test / autogenerate ignore it. (A future engineer running
    ``alembic revision --autogenerate`` against a live DB will see a spurious
    ``drop_table('ecm_oneshot_migrations')`` suggestion — hand-review removes it,
    per ``docs/database_migrations.md``.)

    Idempotency / safety: the marker short-circuits every call after the first;
    the disable is a WHERE-gated UPDATE (no-op when no auto_creation row exists
    or it is already disabled); a missing ``scheduled_tasks`` table is tolerated
    by deferring (no marker written) so a fresh install applies it once the table
    exists. Touches ONLY ``task_id='auto_creation'`` — no other task is affected.
    """
    from datetime import datetime
    from sqlalchemy import text

    marker = "disable_auto_creation_schedule_i2xad"

    # One-time marker table (DB-native gate), created on first need.
    _ensure_oneshot_migrations_table(conn)
    already_applied = conn.execute(text(
        "SELECT 1 FROM ecm_oneshot_migrations WHERE name=:n"
    ), {"n": marker}).fetchone()
    if already_applied:
        # One-time gate satisfied — never re-disable an operator's opt-in.
        return

    st_exists = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'scheduled_tasks' COLLATE NOCASE"
    )).fetchone() is not None
    if not st_exists:
        # Defer (do NOT write the marker) so a later startup, after the table
        # has been created, still applies the correction exactly once.
        logger.debug(
            "[DATABASE] scheduled_tasks table absent — deferring auto_creation "
            "disable corrective (i2xad)"
        )
        return

    # Disable the PARENT task only (the master opt-in switch). Leave the child
    # task_schedules cadence row enabled so the single task toggle re-fires it.
    result = conn.execute(text(
        "UPDATE scheduled_tasks SET enabled=0 WHERE task_id='auto_creation'"
    ))
    conn.execute(text(
        "INSERT INTO ecm_oneshot_migrations (name, applied_at) VALUES (:n, :t)"
    ), {"n": marker, "t": datetime.utcnow().isoformat()})
    conn.commit()

    if result.rowcount and result.rowcount > 0:
        logger.info(
            "[DATABASE] Disabled auto_creation task (%d row(s)) on upgrade "
            "— scheduled auto-creation is now opt-in "
            "(enhancedchannelmanager-i2xad)",
            result.rowcount,
        )


_SCRUB_LEGACY_RETRY_ERROR_MARKER = "scrub_legacy_retry_error_f88y3_17"
_SCRUB_LEGACY_JOURNAL_MARKER = "scrub_legacy_journal_entries_f88y3_17"
_SCRUB_JOURNAL_CREDENTIALS_MARKER = "scrub_journal_credential_values_f88y3_20"
_JOURNAL_REWRITE_BATCH_SIZE = 500


def _insert_oneshot_marker(conn, name: str, applied_at) -> None:
    """Record a one-shot marker; a marker another startup already wrote is
    kept, not an error (SEC-9 S9-4). Both startups ran an idempotent pass."""
    from sqlalchemy import text

    conn.execute(text(
        "INSERT OR IGNORE INTO ecm_oneshot_migrations (name, applied_at) "
        "VALUES (:n, :t)"
    ), {"n": name, "t": applied_at.isoformat()})


def _migrate_scrub_legacy_journal_entries(
    conn, batch_size: int = _JOURNAL_REWRITE_BATCH_SIZE,
) -> None:
    """Rewrite journal rows written before this pass through the full scrub,
    once (enhancedchannelmanager-f88y3.17, SEC-9 S9-1).

    The read-side scrub hides a legacy row's raw exception text from the
    response, but ``GET /api/journal?search=`` matches the STORED
    ``description``, so a caller could extend a known prefix one character
    at a time and read a credential back out. Every row that exists when this
    runs (its ``applied_at`` is the cutoff) gets the same split policy the
    read side applies (``models.JournalEntry.to_dict``), so storage and
    response agree:

    * ``description`` of a row that can quote exception text
      (``models.journal_entry_is_exception_derived``: category ``task``,
      action ``error`` or ``*_failed``) through
      ``models.scrub_execution_error_text`` (URLs dropped, credentials,
      registered values and IPs masked, 4,000-character cap);
    * every other ``description`` through
      ``log_utils.redact_stored_credentials`` (userinfo, Xtream Codes path
      pairs, credential query values and registered values masked; clean
      URLs, IPs and length kept). That still closes the oracle, which
      extracts credentials;
    * ``before_value`` / ``after_value`` through
      ``models.scrub_stored_error_values`` (their ``error`` / ``errors``
      values; the rest of the snapshot is kept). A value that is not JSON is
      left as it is.

    Batched: ``batch_size`` rows per read and per commit, walking ``id``
    upward to the highest id present at the start. Only changed rows are
    written. Idempotent (an interrupted pass restarts from the beginning on
    the next startup, and already-scrubbed text comes back unchanged). The
    ``ecm_oneshot_migrations`` marker skips every later startup, and a
    missing table defers without writing it.
    """
    from models import scrub_stored_error_values

    _rewrite_journal_entries(
        conn,
        marker=_SCRUB_LEGACY_JOURNAL_MARKER,
        scrub_value=lambda value, _category: scrub_stored_error_values(value),
        batch_size=batch_size,
        what="stored exception text",
        bead="enhancedchannelmanager-f88y3.17",
    )


def _migrate_scrub_journal_credential_values(
    conn, batch_size: int = _JOURNAL_REWRITE_BATCH_SIZE,
) -> None:
    """Rewrite the credentials out of stored journal snapshots, once
    (enhancedchannelmanager-f88y3.20).

    Before f88y3.20 the M3U account create stored its ``server_url`` with
    ``username=`` / ``password=``, the account, EPG source and server-group
    PATCH handlers stored the whole request body (a password change included),
    and the EPG source create stored a credential URL. The response scrub hides
    them, but they stay on disk, so each row stored before this pass gets the
    write-time policy:
    ``models.scrub_journal_row_value`` on ``before_value`` / ``after_value``
    (credential-named keys masked, every string credential-scrubbed, ``error``
    values fully scrubbed, and an M3U or EPG row's ``server_url`` / ``url``
    reduced to ``scheme://host[:port]``, SEC-10 S10-1) and ``models.scrub_journal_description`` on the
    description, which now also masks the unregistered shapes (URL fragments,
    opaque path tokens, ``password changed to X``).

    The same walk as :func:`_migrate_scrub_legacy_journal_entries` (batches of
    ``batch_size``, only changed rows written, idempotent) under its OWN marker:
    an install that already ran the f88y3.17 pass has that marker set, and
    reusing it would skip this one.
    """
    from models import scrub_journal_row_value

    _rewrite_journal_entries(
        conn,
        marker=_SCRUB_JOURNAL_CREDENTIALS_MARKER,
        scrub_value=scrub_journal_row_value,
        batch_size=batch_size,
        what="stored credentials",
        bead="enhancedchannelmanager-f88y3.20",
    )


def _rewrite_journal_entries(
    conn, *, marker: str, scrub_value, batch_size: int, what: str, bead: str,
) -> None:
    """The one-shot journal rewrite walk shared by the f88y3.17 and f88y3.20
    passes: ``description`` through ``models.scrub_journal_description``, both
    snapshots through ``scrub_value(value, category)``; ``batch_size`` rows per read and per
    commit up to the highest id present at the start; only changed rows
    written; the ``marker`` recorded at the end (``INSERT OR IGNORE``), and a
    missing table defers without writing it. A snapshot that is not JSON is
    left as it is."""
    import json
    from datetime import datetime
    from sqlalchemy import text

    from models import scrub_journal_description

    _ensure_oneshot_migrations_table(conn)
    if conn.execute(text(
        "SELECT 1 FROM ecm_oneshot_migrations WHERE name=:n"
    ), {"n": marker}).fetchone():
        conn.commit()
        return
    if conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'journal_entries' COLLATE NOCASE"
    )).fetchone() is None:
        conn.commit()
        return

    cutoff = datetime.utcnow()
    max_id = conn.execute(text("SELECT MAX(id) FROM journal_entries")).scalar()

    def _scrub_json(value, category):
        if not value:
            return value
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return value
        scrubbed = scrub_value(parsed, category)
        return value if scrubbed == parsed else json.dumps(scrubbed)

    last_id = 0
    rewritten = 0
    while max_id is not None and last_id < max_id:
        rows = conn.execute(text(
            "SELECT id, category, action_type, description, before_value, after_value "
            "FROM journal_entries "
            "WHERE id > :last AND id <= :max ORDER BY id LIMIT :limit"
        ), {"last": last_id, "max": max_id, "limit": batch_size}).fetchall()
        if not rows:
            break
        for row_id, category, action_type, description, before_value, after_value in rows:
            new_description = scrub_journal_description(description, category, action_type)
            new_before = _scrub_json(before_value, category)
            new_after = _scrub_json(after_value, category)
            if (new_description, new_before, new_after) != (
                description, before_value, after_value
            ):
                conn.execute(text(
                    "UPDATE journal_entries SET description=:d, before_value=:b, "
                    "after_value=:a WHERE id=:i"
                ), {"d": new_description, "b": new_before, "a": new_after, "i": row_id})
                rewritten += 1
        last_id = rows[-1][0]
        conn.commit()

    _insert_oneshot_marker(conn, marker, cutoff)
    conn.commit()
    if rewritten:
        logger.info(
            "[DATABASE] Scrubbed %s from %d journal entr(y/ies) (%s)",
            what, rewritten, bead,
        )


def _migrate_scrub_legacy_retry_error(conn) -> None:
    """Rewrite ``profile_conflict_reviews.retry_error`` through the read-side
    scrubber, once (enhancedchannelmanager-f88y3.17).

    Rows written before f88y3.14 stored ``account <id>: <str(exc)>``, which can
    quote a provider URL with credentials or a registered secret. Task history,
    the journal and notifications age out, so for them the scrub on
    serialization (``models.scrub_execution_error_text``) is enough; this
    column has no retention, so the stored value is rewritten as well. New
    rows already hold ``stored_exception_text`` output, which the scrub
    returns unchanged.

    Why ``_run_migrations`` and not Alembic: a data-only revision adds no
    schema, so the smart-bootstrap fast path would stamp past it without
    running its UPDATE (same reasoning as
    :func:`_migrate_disable_auto_creation_schedule`).

    Idempotent and safe to re-run: the scrub is idempotent, only rows whose
    value changes are written, the ``ecm_oneshot_migrations`` marker skips
    every later startup, and a missing table defers without writing the
    marker. The scrub itself never raises (it withholds the text on failure).

    Limit: this runs before ECM has fetched the M3U accounts, so only the
    settings credentials are registered at this point. Credentials inside a
    URL are removed regardless (the URL is dropped); an M3U password quoted
    as bare text outside a URL is still removed by the read-side scrub once
    the accounts are registered.
    """
    from datetime import datetime
    from sqlalchemy import text

    from models import scrub_execution_error_text

    _ensure_oneshot_migrations_table(conn)
    if conn.execute(text(
        "SELECT 1 FROM ecm_oneshot_migrations WHERE name=:n"
    ), {"n": _SCRUB_LEGACY_RETRY_ERROR_MARKER}).fetchone():
        conn.commit()
        return

    if conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name = 'profile_conflict_reviews' COLLATE NOCASE"
    )).fetchone() is None:
        conn.commit()
        return

    rows = conn.execute(text(
        "SELECT id, retry_error FROM profile_conflict_reviews "
        "WHERE retry_error IS NOT NULL AND retry_error != ''"
    )).fetchall()
    rewritten = 0
    for row_id, value in rows:
        scrubbed = scrub_execution_error_text(value)
        if scrubbed != value:
            conn.execute(text(
                "UPDATE profile_conflict_reviews SET retry_error=:v WHERE id=:i"
            ), {"v": scrubbed, "i": row_id})
            rewritten += 1
    _insert_oneshot_marker(conn, _SCRUB_LEGACY_RETRY_ERROR_MARKER, datetime.utcnow())
    conn.commit()
    if rewritten:
        logger.info(
            "[DATABASE] Scrubbed stored exception text from %d profile conflict "
            "review(s) (enhancedchannelmanager-f88y3.17)",
            rewritten,
        )


def _heal_orphaned_normalization_group_refs(conn) -> None:
    """Strip dangling normalization-group ids from auto_creation_rules (GH #465 / bd-miut3).

    Before bd-miut3, deleting a NormalizationRuleGroup did not remove its id
    from any ``auto_creation_rules.normalization_group_ids`` JSON list, so a rule
    could be left referencing a group that no longer exists. The rule editor
    reloads the full id list but cannot render a checkbox for the missing group,
    and the write-time validator (``_validate_normalization_group_ids``) then
    rejects every save with 422 — the operator could only recover via
    "Clear all + re-select". bd-miut3 fixes the delete path going forward; this
    heal repairs rows orphaned by deletions that happened *before* the fix
    shipped (e.g. the GH #465 reporter, whose group is already gone).

    Healed in ``_run_migrations`` rather than via Alembic for the same reason as
    the task_schedules heal: the bd-5w6jz smart-bootstrap fast-path stamps
    ``alembic_version`` forward when the live schema covers the model shape, so
    an Alembic data migration would be silently skipped on existing installs.

    Idempotency: a healed row holds only valid ids, so subsequent calls find
    nothing to change. One INFO log per call when N > 0; silent otherwise.
    """
    import json
    from sqlalchemy import text

    # Both tables must exist (fresh DBs run this before some tables are created
    # on certain bootstrap paths).
    for table in ("auto_creation_rules", "normalization_rule_groups"):
        exists = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = :t COLLATE NOCASE"
        ), {"t": table}).fetchone()
        if not exists:
            logger.debug(
                "[DATABASE] %s table doesn't exist yet, skipping orphaned-norm-group-ref heal",
                table,
            )
            return

    valid_ids = {
        row[0] for row in conn.execute(text("SELECT id FROM normalization_rule_groups")).fetchall()
    }

    rows = conn.execute(text(
        "SELECT id, normalization_group_ids FROM auto_creation_rules "
        "WHERE normalization_group_ids IS NOT NULL"
    )).fetchall()

    healed = 0
    for row_id, raw in rows:
        try:
            ids = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(ids, list):
            continue

        kept = [i for i in ids if i in valid_ids]
        if len(kept) == len(ids):
            continue  # no orphans in this row

        # Mirror ChannelPipelineRule.set_normalization_group_ids: sorted/de-duped,
        # NULL when empty so "no normalization" stays a single canonical shape.
        new_value = json.dumps(sorted(set(kept))) if kept else None
        conn.execute(text(
            "UPDATE auto_creation_rules SET normalization_group_ids = :v WHERE id = :id"
        ), {"v": new_value, "id": row_id})
        healed += 1

    if healed:
        logger.info(
            "[DATABASE] Healed %d auto_creation_rules row(s) with orphaned "
            "normalization_group_ids (GH #465 / bd-miut3)",
            healed,
        )
    else:
        logger.debug("[DATABASE] No auto_creation_rules rows need orphaned-norm-group-ref heal")


def _heal_task_schedules_null_next_run_at(conn) -> None:
    """Repair task_schedules rows that have ``next_run_at IS NULL`` for an enabled schedule (bd-1weac).

    Background — bd-p5b8i / bd-1weac:

    ``task_registry.TaskRegistry._create_default_task_schedule`` (added
    v0.8.7-0023, 2026-01-29) miscompiled CRON-default tasks: when the
    in-memory ``ScheduleConfig`` was ``ScheduleType.CRON``, the function
    fell through to a default branch that wrote
    ``schedule_type='interval', interval_seconds=0`` into ``task_schedules``.
    ``schedule_calculator.calculate_next_run`` returns ``None`` for
    ``interval_seconds <= 0`` (see ``_calculate_interval_next_run``), so the
    row's ``next_run_at`` column was ``NULL`` from the moment it was written.
    ``task_engine.check_and_run_tasks`` filters
    ``WHERE next_run_at IS NOT NULL`` (see ``TaskEngine.check_and_run_tasks``),
    so the row exists in the DB, shows up in the Settings → Tasks UI, but
    never fires. For 4 months, every operator who restarted ECM between
    v0.8.7-0023 and v0.17.0-0042 has at least one such row — CleanupTask
    after bd-ygoqr flipped its default to CRON, StatsV2RollupTask since it
    landed with a daily-03:30 CRON default.

    The Part 1 fix (bd-1weac, this commit) repairs the WRITE path so new
    rows never end up broken. This Part 2 heal scans for pre-existing broken
    rows and rewrites them in place. We have to heal in ``_run_migrations``
    rather than via Alembic because the bd-5w6jz smart-bootstrap fast-path
    (see ``_schema_matches_head``) stamps ``alembic_version`` forward to head
    when the live schema covers the model shape — an Alembic data migration
    would be SILENTLY SKIPPED on every existing v0.17.0 install (this is
    the same constraint that drove bd-ifmr5's choice).

    Heal logic:
    1. Filter: ``next_run_at IS NULL AND enabled = 1``. Disabled rows are
       NULL by design; we leave them. MANUAL tasks don't get a
       ``task_schedules`` row at all (per the
       ``ScheduleType.MANUAL`` guard in
       ``TaskRegistry.sync_from_database``), so they can't end up in this
       code path.
    2. Look up the task's registered class via the registry. If the row's
       current schedule_type is the broken default (``interval`` with
       ``interval_seconds=0``), rewrite the schedule columns from the task
       class's ``schedule_config``. If the row carries an operator-customised
       schedule (e.g., ``daily 06:30 America/New_York``), preserve the
       columns and only recompute ``next_run_at``.
    3. Compute ``next_run_at`` via ``schedule_calculator.calculate_next_run``
       and UPDATE the row.

    Idempotency: a healed row has ``next_run_at`` set, so subsequent calls
    find zero rows matching the NULL predicate and log nothing. The
    operator-visible log fires ONLY on first heal — every container restart
    after that is silent.

    Operator-visible: a single INFO log per call when N > 0, referencing
    bd-1weac for traceability. No logs when nothing to heal.
    """
    from sqlalchemy import text

    # Defensive: table must exist (matches _migrate_cleanup_task_manual_to_cron).
    result = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'task_schedules' COLLATE NOCASE"
    ))
    if not result.fetchone():
        logger.debug(
            "[DATABASE] task_schedules table doesn't exist yet, skipping NULL next_run_at heal"
        )
        return

    # Find broken rows: enabled with no next computed run time.
    broken = conn.execute(text(
        "SELECT id, task_id, schedule_type, interval_seconds, schedule_time, "
        "       timezone, days_of_week, day_of_month, week_parity "
        "FROM task_schedules "
        "WHERE next_run_at IS NULL AND enabled = 1"
    )).fetchall()

    if not broken:
        logger.debug("[DATABASE] No task_schedules rows need NULL next_run_at heal")
        return

    # Trigger @register_task decorators so get_task_class() can find class
    # defaults below. init_db() runs in main.py's lifespan startup BEFORE
    # main.py imports the tasks package (see main.py "import tasks" near the
    # end of startup), so at this point task_registry._tasks is otherwise
    # empty in production. Tests that pre-import a task module mask this —
    # see test_heal_subprocess_without_pre_imported_tasks (bd-1weac p0 fix).
    # Gated on `broken` so the import stays off the hot path when N == 0.
    try:
        import tasks  # noqa: F401 - imported for @register_task side effects
    except Exception as e:
        logger.warning("[DATABASE] Failed to import tasks for heal: %s", redact_exception_text(e))

    # Lazy imports so this module stays import-light at module load.
    from schedule_calculator import calculate_next_run

    healed = 0
    for row in broken:
        (row_id, task_id, schedule_type, interval_seconds, schedule_time,
         timezone, days_of_week, day_of_month, week_parity) = row

        # Decide whether to rewrite the schedule (pre-fix broken interval/0)
        # or preserve operator-customised columns and just recompute next_run_at.
        is_prefix_broken = (
            schedule_type == "interval"
            and (interval_seconds is None or interval_seconds <= 0)
        )

        new_schedule_type = schedule_type
        new_interval_seconds = interval_seconds
        new_schedule_time = schedule_time
        new_timezone = timezone or "UTC"
        new_days_of_week = days_of_week
        new_day_of_month = day_of_month
        new_week_parity = week_parity

        if is_prefix_broken:
            # Look up the registered task class and use ITS default config.
            try:
                from task_registry import get_registry
                task_class = get_registry().get_task_class(task_id)
            except Exception:
                task_class = None

            class_config = None
            if task_class is not None:
                try:
                    # Instantiate with no args to read the class default
                    # schedule_config (the pre-bd-ygoqr MANUAL path for the
                    # caller is gated above by enabled=1 + non-MANUAL).
                    class_config = task_class().schedule_config
                except Exception:
                    class_config = None

            if class_config is not None and class_config.schedule_type.value == "cron" and class_config.cron_expression:
                cron_fields = _convert_cron_to_schedule(
                    class_config.cron_expression,
                    class_config.timezone or "UTC",
                )
                if cron_fields:
                    new_schedule_type = cron_fields["schedule_type"]
                    new_interval_seconds = cron_fields["interval_seconds"]
                    new_schedule_time = cron_fields["schedule_time"]
                    new_timezone = cron_fields["timezone"]
                    new_days_of_week = cron_fields["days_of_week"]
                    new_day_of_month = cron_fields["day_of_month"]
            elif class_config is not None and class_config.schedule_type.value == "interval" and class_config.interval_seconds and class_config.interval_seconds > 0:
                new_schedule_type = "interval"
                new_interval_seconds = class_config.interval_seconds
            # else: leave as-is; calculate_next_run will return None below
            # and we'll skip the UPDATE for this row.

        # Translate days_of_week string → list for the calculator boundary.
        days_of_week_list = (
            [int(d.strip()) for d in new_days_of_week.split(",") if d.strip()]
            if new_days_of_week else None
        )

        next_run = calculate_next_run(
            schedule_type=new_schedule_type,
            interval_seconds=new_interval_seconds,
            schedule_time=new_schedule_time,
            timezone=new_timezone,
            days_of_week=days_of_week_list,
            day_of_month=new_day_of_month,
            week_parity=new_week_parity,
        )

        if next_run is None:
            # Couldn't compute a next run even after the rewrite — skip this
            # row rather than committing a still-broken UPDATE. Operator
            # can investigate via the Settings → Tasks UI.
            logger.warning(
                "[DATABASE] Could not compute next_run_at for task_schedules.id=%s "
                "(task_id=%s schedule_type=%s) — skipping heal for this row (bd-1weac)",
                row_id, task_id, new_schedule_type,
            )
            continue

        conn.execute(text(
            "UPDATE task_schedules SET "
            "  schedule_type = :schedule_type, "
            "  interval_seconds = :interval_seconds, "
            "  schedule_time = :schedule_time, "
            "  timezone = :timezone, "
            "  days_of_week = :days_of_week, "
            "  day_of_month = :day_of_month, "
            "  week_parity = :week_parity, "
            "  next_run_at = :next_run_at "
            "WHERE id = :id"
        ), {
            "id": row_id,
            "schedule_type": new_schedule_type,
            "interval_seconds": new_interval_seconds,
            "schedule_time": new_schedule_time,
            "timezone": new_timezone,
            "days_of_week": new_days_of_week,
            "day_of_month": new_day_of_month,
            "week_parity": new_week_parity,
            "next_run_at": next_run,
        })
        healed += 1

    if healed > 0:
        conn.commit()
        logger.info(
            "[DATABASE] Healed %d task_schedules row(s) with NULL next_run_at — "
            "class defaults rehydrated (bd-1weac)",
            healed,
        )


def get_session():
    """Get a database session. Use as context manager or close manually."""
    if _SessionLocal is None:
        logger.error("[DATABASE] Attempted to get database session before initialization")
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _SessionLocal()


def get_engine():
    """Get the database engine."""
    if _engine is None:
        logger.error("[DATABASE] Attempted to get database engine before initialization")
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _engine
