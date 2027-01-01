"""Dispatcharr-native backups: list, take, status and download (bead ppx8o).

Policy: ECM creates, reports the status of, lists and
downloads Dispatcharr's own backups. It never restores, uploads, deletes or
schedules one (retention's internal delete of ECM's own automatic backups is
in ``dispatcharr_backups.prune_automatic_backups`` and has no route).

* ``GET  /api/dispatcharr-backups`` lists Dispatcharr's backups, marking the
  ones ECM took. Admin; the MCP sidecar may call it.
* ``POST /api/dispatcharr-backups`` starts a backup (202 with its task id).
  Admin; the MCP sidecar may call it.
* ``GET  /api/dispatcharr-backups/status/{task_id}`` reports a backup ECM
  started (404 for any other task id). Admin; the MCP sidecar may call it, so
  a create can be followed to its end.
* ``GET  /api/dispatcharr-backups/{filename}/download`` streams one archive
  through ECM. A human administrator only: the MCP sidecar is refused by name
  in every posture, and with authentication off an anonymous caller is
  refused once the install has an operator identity. The archive is a full
  Dispatcharr database dump, provider credentials included.

No route ever answers, stores or logs a Dispatcharr download token or task
token, and the archive is streamed straight through: ECM keeps no copy on
ecm-config and logs nothing of its content.
"""

from __future__ import annotations

import contextlib
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

import dispatcharr_backups as backups
import journal
import journal_residue
from auth.dependencies import admin_only_refusal, require_admin_for, require_admin_if_enabled
from dispatcharr_client import get_client, upstream_http_exception
from dispatcharr_feature_gates import DISPATCHARR_NATIVE_BACKUP, dispatcharr_feature_support

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/dispatcharr-backups", tags=["Dispatcharr Backups"])

_ADMIN = require_admin_for("list or take Dispatcharr backups")

# The MCP refusal names this surface. Policy: downloads are kept
# away from MCP. ``enforce_when_auth_disabled``: the archive hands
# over every credential Dispatcharr stores, in clear, which is more than an
# auth-disabled install otherwise gives an anonymous caller (the second axis
# of ``require_admin_if_enabled``: stored credentials reaching the caller).
MCP_DOWNLOAD_DENIAL = (
    "The MCP service principal cannot download Dispatcharr backups. An archive "
    "is a full Dispatcharr database dump, provider credentials included, so only "
    "a signed-in human administrator downloads one, from Settings > Backup."
)
RequireHumanAdminForDispatcharrBackupDownload = Depends(
    require_admin_if_enabled(
        reject_mcp_service_principal=True,
        mcp_denial_detail=MCP_DOWNLOAD_DENIAL,
        enforce_when_auth_disabled=True,
        non_admin_detail=admin_only_refusal("download Dispatcharr backups"),
    )
)

_CHUNK = 256 * 1024


def _settings_summary() -> dict:
    return {
        "automatic_retention": backups.AUTOMATIC_BACKUP_RETENTION,
        "bulk_channel_threshold": backups.AUTO_BACKUP_CHANNEL_THRESHOLD,
        "wait_seconds": int(backups.BACKUP_WAIT_SECONDS),
    }


@router.get("", dependencies=[_ADMIN])
async def list_dispatcharr_backups():
    """Dispatcharr's backups, newest first, each marked when ECM took it.

    ``support`` says whether this Dispatcharr has backups (0.15+), with the
    reason when not; then ``backups`` is empty and nothing upstream is called.
    Each backup: ``name``, ``size``, ``created`` as Dispatcharr reports them,
    and ``taken_by_ecm`` (``null``, or ``{kind, trigger}``). Only automatic
    backups ECM took are ever pruned by ECM.
    """
    client = get_client()
    support = await dispatcharr_feature_support(client, DISPATCHARR_NATIVE_BACKUP)
    body = {"support": support.as_dict(), "settings": _settings_summary(), "backups": []}
    if not support.supported:
        return body
    try:
        listing = await client.list_backups()
    except Exception as exc:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(exc)
        if mapped is not None:
            logger.warning("[DISPATCHARR-BACKUP] List refused by Dispatcharr (%s)", mapped.status_code)
            raise mapped from None
        logger.error("[DISPATCHARR-BACKUP] List failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Dispatcharr could not list its backups.") from None
    ours = backups.records_by_filename(backups.destination_fingerprint(client))
    rows = []
    for item in listing:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not backups.FILENAME_RE.fullmatch(name):
            continue
        record = ours.get(name)
        rows.append({
            "name": name,
            "size": item.get("size") if isinstance(item.get("size"), int) else None,
            "created": item.get("created") if isinstance(item.get("created"), str) else None,
            "taken_by_ecm": (
                {"kind": record["kind"], "trigger": record["trigger"]} if record else None
            ),
        })
    body["backups"] = rows
    return body


@router.post("", status_code=202, dependencies=[_ADMIN])
async def create_dispatcharr_backup():
    """Ask Dispatcharr to take a backup now (a manual backup, never pruned by ECM).

    Answers 202 ``{task_id, status: "pending"}``; follow it with
    ``GET /status/{task_id}``. 409 with the reason before Dispatcharr 0.15 (or
    when its version cannot be read), 502 when Dispatcharr refuses or cannot be
    reached. Journaled when started.
    """
    client = get_client()
    try:
        task_id = await backups.start_backup(
            client, kind=backups.KIND_MANUAL, trigger=backups.TRIGGER_MANUAL,
        )
    except backups.BackupNotTaken as exc:
        support = await dispatcharr_feature_support(client, DISPATCHARR_NATIVE_BACKUP)
        status = 409 if not support.supported else 502
        raise HTTPException(status_code=status, detail=exc.reason) from None
    row = journal.log_entry(
        category=backups.JOURNAL_CATEGORY,
        action_type="start",
        entity_name="Dispatcharr backup",
        description="Asked Dispatcharr to take a backup (manual, taken from ECM on request)",
        after_value={"kind": backups.KIND_MANUAL, "trigger": backups.TRIGGER_MANUAL},
    )
    return journal_residue.respond(
        {"task_id": task_id, "status": backups.STATUS_PENDING},
        [row], context="Dispatcharr backup start", log_tag="DISPATCHARR-BACKUP",
    )


@router.get("/status/{task_id}", dependencies=[_ADMIN])
async def get_dispatcharr_backup_status(task_id: str):
    """The state of a backup ECM started: ``pending``, ``completed`` or ``failed``.

    404 for a task id ECM did not record (ECM never relays the status of other
    Dispatcharr tasks). ``completed`` carries ``filename`` and ``size_bytes``;
    ``failed`` carries ``reason``. A status Dispatcharr cannot be asked for
    right now answers ``pending`` with ``reason`` set.
    """
    if not backups.TASK_ID_RE.fullmatch(task_id) or backups.get_record(task_id) is None:
        raise HTTPException(status_code=404, detail="ECM did not start a Dispatcharr backup with this task id.")
    client = get_client()
    try:
        status = await backups.read_status(client, task_id)
    except backups.BackupNotTaken as exc:
        return {"task_id": task_id, "state": backups.STATUS_PENDING, "filename": None,
                "size_bytes": None, "reason": exc.reason}
    except KeyError:
        raise HTTPException(status_code=404, detail="ECM did not start a Dispatcharr backup with this task id.") from None
    return {"task_id": task_id, **status}


def _download_refusal(status: int) -> HTTPException:
    if status == 404:
        return HTTPException(status_code=404, detail="Dispatcharr has no backup with this name.")
    if status in (401, 403):
        return HTTPException(
            status_code=502,
            detail="Dispatcharr refused ECM's download (HTTP %d). Backups need ECM's Dispatcharr connection to use an admin user." % status,
        )
    return HTTPException(status_code=502, detail=f"Dispatcharr could not serve the backup (HTTP {status}).")


@router.get("/{filename}/download")
async def download_dispatcharr_backup(filename: str, _admin=RequireHumanAdminForDispatcharrBackupDownload):
    """Stream one Dispatcharr backup archive through ECM to a human administrator.

    The name must be one Dispatcharr currently lists; ECM asks Dispatcharr with
    its own admin authentication, never a download token, and relays the bytes
    as they arrive. Nothing is written to ECM's disk and nothing of the
    archive is logged. Journaled (the file name only).
    """
    if not backups.FILENAME_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Not a Dispatcharr backup file name.")
    client = get_client()
    support = await dispatcharr_feature_support(client, DISPATCHARR_NATIVE_BACKUP)
    if not support.supported:
        raise HTTPException(status_code=409, detail=support.reason)
    try:
        listing = await client.list_backups()
    except Exception as exc:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(exc)
        if mapped is not None:
            raise mapped from None
        logger.error("[DISPATCHARR-BACKUP] List before download failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Dispatcharr could not list its backups.") from None
    # Select the name from Dispatcharr's own listing, so the URL ECM builds
    # carries a value Dispatcharr gave, not the caller's.
    listed = {
        item["name"]: item for item in listing
        if isinstance(item, dict) and isinstance(item.get("name"), str)
        and backups.FILENAME_RE.fullmatch(item["name"])
    }
    entry = listed.get(filename)
    if entry is None:
        raise HTTPException(status_code=404, detail="Dispatcharr has no backup with this name.")
    name = entry["name"]

    stack = contextlib.AsyncExitStack()
    try:
        upstream = await stack.enter_async_context(client.stream_backup_download(name))
    except Exception as exc:  # noqa: BLE001 - router boundary; the text can carry the URL
        await stack.aclose()
        logger.warning("[DISPATCHARR-BACKUP] Download could not start: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="ECM could not reach Dispatcharr to download the backup.") from None
    if upstream.status_code != 200:
        status = upstream.status_code
        await stack.aclose()
        logger.warning("[DISPATCHARR-BACKUP] Download refused by Dispatcharr: HTTP %s", status)
        raise _download_refusal(status)

    headers = {
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    length = upstream.headers.get("Content-Length")
    if length and length.isdigit():
        headers["Content-Length"] = length

    journal.log_entry(
        category=backups.JOURNAL_CATEGORY,
        action_type="download",
        entity_name=name,
        description=f"Dispatcharr backup {name} downloaded through ECM",
    )
    logger.info("[DISPATCHARR-BACKUP] Streaming a backup download")

    async def body():
        try:
            async for chunk in upstream.aiter_raw(_CHUNK):
                yield chunk
        except httpx.HTTPError as exc:
            logger.warning("[DISPATCHARR-BACKUP] Download stream failed: %s", type(exc).__name__)
            # Headers are sent; abort the body without echoing the upstream URL.
            raise RuntimeError("Dispatcharr backup stream failed") from None
        finally:
            await stack.aclose()

    return StreamingResponse(body(), media_type="application/zip", headers=headers)
