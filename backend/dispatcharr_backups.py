"""Dispatcharr-native backups: taken before risky operations, listed, pruned.

Bead enhancedchannelmanager-ppx8o.

Dispatcharr 0.15+ can back up its own database (``/api/backups/``): a zip of a
full database dump, provider credentials included. ECM uses four of its
routes and nothing else:

* create (``POST /api/backups/create/``, async: answers a Celery task id),
* status (``GET /api/backups/status/{task_id}/``),
* list (``GET /api/backups/``),
* download (``GET /api/backups/{filename}/download/``), streamed through ECM's
  admin-only proxy in ``routers.dispatcharr_backups``.

plus one internal delete, used only by :func:`prune_automatic_backups` on
automatic backups ECM itself recorded. ECM never restores, uploads or
schedules a Dispatcharr backup, never requests a download token (a fixed HMAC
of the file name with no expiry: a permanent credential), never stores
Dispatcharr's ``task_token``, keeps no copy of an archive, and never logs or
journals archive contents.

Before a risky operation (a DBAS restore apply; a bulk channel edit touching
:data:`AUTO_BACKUP_CHANNEL_THRESHOLD` or more channels), the operation's route
calls :func:`ensure_backup_before`. It takes a backup and waits, bounded by
:data:`BACKUP_WAIT_SECONDS`, until Dispatcharr reports it complete. Only then
does the operation start. If the backup cannot be taken, the operation is
refused (409, :func:`backup_failed_exception`) with the reason, and the caller
may repeat it with an explicit "proceed without a backup" flag, which is
journaled. A Dispatcharr too old for backups counts as a backup that could not
be taken, with that reason: never a silent skip.

Retention keeps the newest :data:`AUTOMATIC_BACKUP_RETENTION` automatic
backups ECM took on the connected Dispatcharr and deletes older ones. It
identifies them by the rows in ``dispatcharr_backup_records``, never by a file
name pattern, so manual backups, Dispatcharr's own scheduled backups and
anything an operator uploaded are never touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime
from typing import Any, Optional

import httpx
from fastapi import HTTPException

import journal
from dispatcharr_feature_gates import DISPATCHARR_NATIVE_BACKUP, dispatcharr_feature_support

logger = logging.getLogger(__name__)

# Policy: a bulk operation touching this many channels or more
# takes a Dispatcharr backup first.
AUTO_BACKUP_CHANNEL_THRESHOLD = 50
# Policy: ECM keeps its newest five automatic backups.
AUTOMATIC_BACKUP_RETENTION = 5
# How long a risky operation waits for its backup. Kept under the MCP
# sidecar's long-call timeout (300 s), so an MCP caller never gives up on a
# request whose operation then runs anyway.
BACKUP_WAIT_SECONDS = 240.0
BACKUP_POLL_INTERVAL_SECONDS = 2.0
# Dispatcharr names a backup by the second it started, so two creates in the
# same second would write one file. Creates from this process are spaced.
_CREATE_SPACING_SECONDS = 1.1

JOURNAL_CATEGORY = "dispatcharr_backup"

KIND_AUTOMATIC = "automatic"
KIND_MANUAL = "manual"
TRIGGER_DBAS_RESTORE = "dbas_restore"
TRIGGER_BULK_CHANNEL_EDIT = "bulk_channel_edit"
TRIGGER_MANUAL = "manual"
TRIGGER_LABELS = {
    TRIGGER_DBAS_RESTORE: "before a DBAS restore",
    TRIGGER_BULK_CHANNEL_EDIT: "before a bulk channel edit",
    TRIGGER_MANUAL: "taken from ECM on request",
}

STATUS_PENDING = "pending"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_PRUNED = "pruned"

# The 409 ``detail.code`` a refused operation answers, and the code a client
# matches on to offer "proceed without a backup".
BACKUP_FAILED_CODE = "dispatcharr_backup_failed"

# A file name ECM will put in a Dispatcharr URL: one path segment, no dot
# segments. Dispatcharr's own names are ``dispatcharr-backup-<timestamp>.zip``.
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}\.zip$")
# A Celery task id is a UUID.
TASK_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


class BackupNotTaken(Exception):
    """A Dispatcharr backup could not be taken; ``reason`` is operator-facing."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _utcnow() -> datetime:
    return datetime.utcnow()


def destination_fingerprint(client) -> str:
    """A stable fingerprint of the Dispatcharr ``client`` talks to.

    Recorded with each backup so retention only ever deletes on the server
    the backup was taken on. The URL is not a secret; it is hashed only to
    keep the column short and free of anything a URL may carry.
    """
    base = str(getattr(client, "base_url", "") or "").strip().rstrip("/").lower()
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


def _session():
    from database import get_session

    return get_session()


# ---------------------------------------------------------------------------
# Upstream error mapping (never relays Dispatcharr's body)
# ---------------------------------------------------------------------------


def _refusal_reason(status: int, what: str) -> str:
    if status in (401, 403):
        return (
            f"Dispatcharr refused to {what} (HTTP {status}). Backups need ECM's "
            "Dispatcharr connection to use an admin user."
        )
    if status == 404:
        return f"Dispatcharr has no backup feature at this address (HTTP 404 when asked to {what})."
    if status == 429:
        return f"Dispatcharr is rate limiting ECM (HTTP 429); it did not {what}."
    if 400 <= status < 500:
        return f"Dispatcharr refused to {what} (HTTP {status})."
    return f"Dispatcharr failed to {what} (HTTP {status})."


def _transport_reason(exc: BaseException, what: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return _refusal_reason(exc.response.status_code, what)
    return f"ECM could not reach Dispatcharr to {what} ({type(exc).__name__})."


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def _record_dict(row) -> dict:
    return {
        "task_id": row.task_id,
        "kind": row.kind,
        "trigger": row.trigger,
        "status": row.status,
        "filename": row.filename,
        "size_bytes": row.size_bytes,
        "requested_at": row.requested_at.isoformat() + "Z" if row.requested_at else None,
        "completed_at": row.completed_at.isoformat() + "Z" if row.completed_at else None,
    }


def get_record(task_id: str) -> Optional[dict]:
    from models import DispatcharrBackupRecord

    session = _session()
    try:
        row = session.query(DispatcharrBackupRecord).filter_by(task_id=task_id).first()
        return _record_dict(row) if row is not None else None
    finally:
        session.close()


def records_by_filename(destination: str) -> dict[str, dict]:
    """Every completed backup ECM recorded on ``destination``, by file name."""
    from models import DispatcharrBackupRecord

    session = _session()
    try:
        rows = (
            session.query(DispatcharrBackupRecord)
            .filter(
                DispatcharrBackupRecord.destination == destination,
                DispatcharrBackupRecord.status == STATUS_COMPLETED,
                DispatcharrBackupRecord.filename.isnot(None),
            )
            .all()
        )
        return {row.filename: _record_dict(row) for row in rows}
    finally:
        session.close()


def _insert_record(task_id: str, *, kind: str, trigger: str, destination: str) -> None:
    from models import DispatcharrBackupRecord

    session = _session()
    try:
        session.add(DispatcharrBackupRecord(
            task_id=task_id, kind=kind, trigger=trigger, status=STATUS_PENDING,
            destination=destination, requested_at=_utcnow(),
        ))
        session.commit()
    finally:
        session.close()


def _update_record(task_id: str, **fields) -> None:
    from models import DispatcharrBackupRecord

    session = _session()
    try:
        row = session.query(DispatcharrBackupRecord).filter_by(task_id=task_id).first()
        if row is None:
            return
        for key, value in fields.items():
            setattr(row, key, value)
        session.commit()
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Create, status, wait
# ---------------------------------------------------------------------------

_create_lock = asyncio.Lock()
_last_create = {"at": 0.0}


async def start_backup(client, *, kind: str, trigger: str) -> str:
    """Ask Dispatcharr to start a backup and record it. Returns the task id.

    Raises :class:`BackupNotTaken` when the Dispatcharr is too old (or its
    version unreadable), refuses, or cannot be reached.
    """
    support = await dispatcharr_feature_support(client, DISPATCHARR_NATIVE_BACKUP)
    if not support.supported:
        raise BackupNotTaken(support.reason or "This Dispatcharr cannot take backups.")
    async with _create_lock:
        gap = _CREATE_SPACING_SECONDS - (time.monotonic() - _last_create["at"])
        if gap > 0:
            await asyncio.sleep(gap)
        try:
            created = await client.create_backup()
        except Exception as exc:  # noqa: BLE001 - mapped to an operator-facing reason
            logger.warning("[DISPATCHARR-BACKUP] Create refused or failed: %s", type(exc).__name__)
            raise BackupNotTaken(_transport_reason(exc, "start a backup")) from None
        finally:
            _last_create["at"] = time.monotonic()
    task_id = created.get("task_id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise BackupNotTaken("Dispatcharr started no backup task (its reply had no task id).")
    _insert_record(task_id, kind=kind, trigger=trigger, destination=destination_fingerprint(client))
    logger.info("[DISPATCHARR-BACKUP] Started %s backup (%s), task %s", kind, trigger, task_id)
    return task_id


async def read_status(client, task_id: str) -> dict:
    """The state of a backup ECM recorded: ``pending``, ``completed`` or ``failed``.

    A backup already recorded complete or failed answers from ECM's record,
    without asking Dispatcharr. Returns ``{"state", "filename", "size_bytes",
    "reason"}``. Raises :class:`BackupNotTaken` only when Dispatcharr cannot be
    asked; the caller decides whether that is final.
    """
    record = get_record(task_id)
    if record is None:
        raise KeyError(task_id)
    if record["status"] in (STATUS_COMPLETED, STATUS_PRUNED):
        return {"state": STATUS_COMPLETED, "filename": record["filename"],
                "size_bytes": record["size_bytes"], "reason": None}
    if record["status"] == STATUS_FAILED:
        return {"state": STATUS_FAILED, "filename": None, "size_bytes": None,
                "reason": "Dispatcharr reported that the backup failed. Its own log names the cause (lines tagged [BACKUP])."}
    try:
        body = await client.get_backup_status(task_id)
    except Exception as exc:  # noqa: BLE001 - mapped to an operator-facing reason
        logger.info("[DISPATCHARR-BACKUP] Status read of task %s failed: %s", task_id, type(exc).__name__)
        raise BackupNotTaken(_transport_reason(exc, "report the backup's status")) from None
    state = body.get("state")
    if state == STATUS_COMPLETED:
        result = body.get("result") if isinstance(body.get("result"), dict) else {}
        filename = result.get("filename")
        size = result.get("size")
        if not isinstance(filename, str) or not FILENAME_RE.fullmatch(filename):
            _update_record(task_id, status=STATUS_FAILED, completed_at=_utcnow())
            return {"state": STATUS_FAILED, "filename": None, "size_bytes": None,
                    "reason": "Dispatcharr reported the backup complete without a usable file name."}
        size_bytes = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None
        _update_record(task_id, status=STATUS_COMPLETED, filename=filename,
                       size_bytes=size_bytes, completed_at=_utcnow())
        return {"state": STATUS_COMPLETED, "filename": filename, "size_bytes": size_bytes, "reason": None}
    if state == STATUS_FAILED:
        # Dispatcharr's error text is an exception string from its dump
        # tooling; it is not relayed (it can name database hosts and users).
        _update_record(task_id, status=STATUS_FAILED, completed_at=_utcnow())
        return {"state": STATUS_FAILED, "filename": None, "size_bytes": None,
                "reason": "Dispatcharr reported that the backup failed. Its own log names the cause (lines tagged [BACKUP])."}
    return {"state": STATUS_PENDING, "filename": None, "size_bytes": None, "reason": None}


async def wait_for_backup(
    client, task_id: str, *, timeout: Optional[float] = None, interval: Optional[float] = None,
) -> dict:
    """Poll until the backup completes. Bounded: raises :class:`BackupNotTaken`
    on failure or when ``timeout`` (default :data:`BACKUP_WAIT_SECONDS`) runs out.

    Dispatcharr answers ``pending`` for an unknown task id rather than 404,
    so the bound is what stops a lost task from hanging the operation.
    """
    timeout = BACKUP_WAIT_SECONDS if timeout is None else timeout
    interval = BACKUP_POLL_INTERVAL_SECONDS if interval is None else interval
    deadline = time.monotonic() + timeout
    unreachable: Optional[str] = None
    while True:
        try:
            status = await read_status(client, task_id)
            unreachable = None
        except BackupNotTaken as exc:
            status = None
            unreachable = exc.reason
        if status is not None and status["state"] == STATUS_COMPLETED:
            return status
        if status is not None and status["state"] == STATUS_FAILED:
            raise BackupNotTaken(status["reason"])
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(interval)
    reason = (
        f"Dispatcharr did not finish the backup within {int(timeout)} seconds."
        + (f" The last status read failed: {unreachable}" if unreachable else "")
        + " It may still finish; it will then appear in the Dispatcharr backups list."
    )
    raise BackupNotTaken(reason)


def _journal(action_type: str, entity_name: str, description: str, *, user_initiated: bool,
             after_value: Optional[dict] = None):
    return journal.log_entry(
        category=JOURNAL_CATEGORY,
        action_type=action_type,
        entity_name=entity_name,
        description=description,
        after_value=after_value,
        user_initiated=user_initiated,
    )


async def take_backup_and_wait(client, *, kind: str, trigger: str) -> dict:
    """Start a backup, wait for it, prune old automatic ones, journal it.

    Returns the completed status (``filename``, ``size_bytes``). Raises
    :class:`BackupNotTaken`.
    """
    task_id = await start_backup(client, kind=kind, trigger=trigger)
    try:
        status = await wait_for_backup(client, task_id)
    except BackupNotTaken:
        raise
    label = TRIGGER_LABELS.get(trigger, trigger)
    _journal(
        "create", status["filename"],
        f"Dispatcharr backup {status['filename']} taken ({kind}, {label})",
        user_initiated=(kind == KIND_MANUAL),
        after_value={"kind": kind, "trigger": trigger, "size_bytes": status["size_bytes"]},
    )
    if kind == KIND_AUTOMATIC:
        await prune_automatic_backups(client)
    return {**status, "task_id": task_id}


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def prune_automatic_backups(client, keep: int = AUTOMATIC_BACKUP_RETENTION) -> list[str]:
    """Delete ECM's automatic backups beyond the newest ``keep`` on this Dispatcharr.

    Only files recorded in ``dispatcharr_backup_records`` as automatic, complete
    and taken on this Dispatcharr (by URL fingerprint) are candidates. A
    delete Dispatcharr answers 404 for (the file is already gone, e.g. pruned
    by Dispatcharr's own scheduled retention) counts as pruned. Any other
    failure is logged and left for the next prune; retention never blocks the
    operation that triggered it. Returns the file names pruned.
    """
    from models import DispatcharrBackupRecord

    destination = destination_fingerprint(client)
    session = _session()
    try:
        rows = (
            session.query(DispatcharrBackupRecord)
            .filter(
                DispatcharrBackupRecord.destination == destination,
                DispatcharrBackupRecord.kind == KIND_AUTOMATIC,
                DispatcharrBackupRecord.status == STATUS_COMPLETED,
                DispatcharrBackupRecord.filename.isnot(None),
            )
            .order_by(DispatcharrBackupRecord.completed_at.desc(), DispatcharrBackupRecord.id.desc())
            .all()
        )
        candidates = [(row.task_id, row.filename) for row in rows[keep:]]
    finally:
        session.close()
    pruned: list[str] = []
    for task_id, filename in candidates:
        if not FILENAME_RE.fullmatch(filename or ""):
            continue
        try:
            await client.delete_backup(filename)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                logger.warning(
                    "[DISPATCHARR-BACKUP] Retention could not delete an automatic backup (HTTP %s)",
                    exc.response.status_code,
                )
                continue
        except Exception as exc:  # noqa: BLE001 - retention is best effort
            logger.warning("[DISPATCHARR-BACKUP] Retention could not delete an automatic backup: %s",
                           type(exc).__name__)
            continue
        _update_record(task_id, status=STATUS_PRUNED, pruned_at=_utcnow())
        pruned.append(filename)
        _journal(
            "delete", filename,
            f"Dispatcharr backup {filename} deleted by ECM retention (keeps its newest {keep} automatic backups)",
            user_initiated=False,
        )
    if pruned:
        logger.info("[DISPATCHARR-BACKUP] Retention pruned %d automatic backup(s)", len(pruned))
    return pruned


# ---------------------------------------------------------------------------
# The pre-operation guard
# ---------------------------------------------------------------------------

# One Apply All in the UI is several bulk-commit requests sharing an
# X-ECM-Batch-Id. The first request takes the backup (or records the
# operator's choice to proceed without one); the rest of that batch is
# covered. Per process, bounded, and expiring.
_COVERAGE_TTL_SECONDS = 3600.0
_COVERAGE_MAX = 512
_coverage: dict[str, tuple[float, dict]] = {}


def _covered(key: Optional[str]) -> Optional[dict]:
    if not key:
        return None
    now = time.monotonic()
    for stale in [k for k, (expires, _) in _coverage.items() if expires <= now]:
        _coverage.pop(stale, None)
    entry = _coverage.get(key)
    return entry[1] if entry else None


def _cover(key: Optional[str], outcome: dict) -> None:
    if not key:
        return
    if len(_coverage) >= _COVERAGE_MAX:
        oldest = min(_coverage, key=lambda k: _coverage[k][0])
        _coverage.pop(oldest, None)
    _coverage[key] = (time.monotonic() + _COVERAGE_TTL_SECONDS, outcome)


def backup_failed_exception(operation: str, reason: str, override: str) -> HTTPException:
    """The 409 a risky operation answers when its backup could not be taken.

    ``detail.code`` is :data:`BACKUP_FAILED_CODE`; ``detail.override`` names
    the request field (or query parameter) that proceeds without a backup.
    """
    return HTTPException(
        status_code=409,
        detail={
            "code": BACKUP_FAILED_CODE,
            "message": (
                f"{operation} was not started: ECM could not take a Dispatcharr backup "
                f"first. {reason} Nothing was changed. To go ahead without a backup, "
                "choose to proceed without one."
            ),
            "reason": reason,
            "override": override,
        },
    )


async def ensure_backup_before(
    operation: str,
    *,
    trigger: str,
    proceed_without_backup: bool,
    override: str,
    coverage_key: Optional[str] = None,
    client=None,
) -> dict:
    """Take a Dispatcharr backup before a risky operation, or refuse it.

    Call from the operation's route before any change. ``operation`` names it
    for the operator ("The DBAS restore"). Returns the outcome:
    ``{"status": "taken", "filename", ...}``, ``{"status": "skipped"}``
    (the caller explicitly chose to proceed without a backup; journaled,
    attributed to the caller, MCP included) or ``{"status": "covered"}``
    (an earlier request of the same batch already took one or skipped).
    Raises the 409 of :func:`backup_failed_exception` when the backup could
    not be taken and the caller did not choose to proceed without one.
    """
    covered = _covered(coverage_key)
    if covered is not None:
        return {**covered, "status": "covered", "covered_by": covered.get("status")}
    if proceed_without_backup:
        _journal(
            "backup_skipped", "Dispatcharr backup",
            f"{operation} started without a Dispatcharr backup: the caller chose to proceed without one",
            user_initiated=True,
            after_value={"trigger": trigger},
        )
        logger.warning("[DISPATCHARR-BACKUP] %s proceeding without a backup by explicit choice", operation)
        outcome = {"status": "skipped"}
        _cover(coverage_key, outcome)
        return outcome
    if client is None:
        from dispatcharr_client import get_client

        client = get_client()
    try:
        status = await take_backup_and_wait(client, kind=KIND_AUTOMATIC, trigger=trigger)
    except BackupNotTaken as exc:
        logger.warning("[DISPATCHARR-BACKUP] %s refused: no backup (%s)", operation, exc.reason)
        _journal(
            "backup_failed", "Dispatcharr backup",
            f"{operation} was not started: the Dispatcharr backup before it failed. {exc.reason}",
            user_initiated=False,
            after_value={"trigger": trigger},
        )
        raise backup_failed_exception(operation, exc.reason, override) from None
    outcome = {"status": "taken", "filename": status["filename"], "size_bytes": status["size_bytes"]}
    _cover(coverage_key, outcome)
    return outcome


def describe_outcome(outcome: Optional[dict]) -> Optional[dict]:
    """What a route returns about its pre-operation backup (never a token)."""
    if not outcome:
        return None
    return {key: outcome.get(key) for key in ("status", "filename", "size_bytes", "covered_by") if key in outcome}


def bulk_operation_channel_ids(operations: list[Any]) -> tuple[set[int], int]:
    """The existing channels a bulk-commit touches, and how many it creates.

    Counts each distinct existing channel once, whatever the number of
    operations on it, plus one per created channel. Group operations count
    no channel (a group delete's channels are refused or handled by its own
    route's terms).
    """
    existing: set[int] = set()
    created = 0
    for op in operations:
        op_type = getattr(op, "type", None)
        if op_type == "createChannel":
            created += 1
            continue
        channel_id = getattr(op, "channelId", None)
        if isinstance(channel_id, int) and not isinstance(channel_id, bool) and channel_id >= 0:
            existing.add(channel_id)
        for many in ("channelIds",):
            ids = getattr(op, many, None)
            if isinstance(ids, (list, tuple)):
                existing.update(
                    i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i >= 0
                )
    return existing, created


def bulk_operation_channel_count(operations: list[Any]) -> int:
    existing, created = bulk_operation_channel_ids(operations)
    return len(existing) + created
