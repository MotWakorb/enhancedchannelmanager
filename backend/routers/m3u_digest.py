"""
M3U Digest router — M3U change tracking, snapshots, digest settings,
and test digest delivery.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import logging
import re
from typing import Optional, List

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from auth import (
    RequireAdminIfEnabled,
    RequireHumanAdminForOutboundTest,
    ResolveIsMcpServicePrincipalIfEnabled,
    request_presents_mcp_service_credential,
)
from auth.mcp_capabilities import (
    MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS,
    mcp_m3u_digest_settings_refusal_detail,
)
from database import get_session
from log_utils import redact_exception
from m3u_change_exclusions import (
    M3UChangeExclusionsUpdate, list_exclusions, list_groups, update_exclusions, visible_changes,
)
import journal
import journal_residue
import safe_regex

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/m3u", tags=["M3U Digest"])

# Patterns one include or exclude list may hold (w17a3 L4).
MAX_DIGEST_PATTERNS = 100


def _cleaned_patterns(patterns: List[str], label: str) -> List[str]:
    """A pattern list as stored: blanks dropped, exact duplicates dropped
    (first kept), at most :data:`MAX_DIGEST_PATTERNS`, each one compiled.

    A blank pattern would turn include scoping on and match nothing useful,
    and a duplicate breaks the settings page's list keys. Other patterns
    are kept exactly as written: whitespace is significant in a regex.

    Raises:
        HTTPException: 400 for too many patterns or one that does not compile.
    """
    cleaned = list(dict.fromkeys(p for p in patterns if p.strip()))
    if len(cleaned) > MAX_DIGEST_PATTERNS:
        raise HTTPException(
            status_code=400,
            detail=f"Use at most {MAX_DIGEST_PATTERNS} {label} regex patterns",
        )
    for pattern in cleaned:
        # safe_regex.compile: the same length cap (DEFAULT_MAX_PATTERN_LEN=500)
        # and compile-error surface as the runtime evaluator in
        # tasks/m3u_digest.py (bd-3u6p0; safe_regex shipped in bd-eio04.5).
        try:
            safe_regex.compile(pattern)
        except safe_regex.SafeRegexError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {label} regex '{pattern}': {e}"
            )
    return cleaned


# -------------------------------------------------------------------------
# Pydantic models
# -------------------------------------------------------------------------

class M3UDigestSettingsUpdate(BaseModel):
    """Request model for updating M3U digest settings."""
    enabled: Optional[bool] = None
    frequency: Optional[str] = None  # immediate, hourly, daily, weekly
    email_recipients: Optional[List[str]] = None
    include_group_changes: Optional[bool] = None
    include_stream_changes: Optional[bool] = None
    show_detailed_list: Optional[bool] = None  # Show detailed list vs just summary
    min_changes_threshold: Optional[int] = None
    send_to_discord: Optional[bool] = None  # Send digest to every Discord alert method that accepts Info / M3U refreshes
    send_to_webhook: Optional[bool] = None  # Send digest to every generic webhook alert method that accepts Info / M3U refreshes
    exclude_group_patterns: Optional[List[str]] = None  # Regex patterns to exclude groups
    exclude_stream_patterns: Optional[List[str]] = None  # Regex patterns to exclude streams
    # GH #1069: regex patterns that scope the digest to chosen groups/streams;
    # empty = no include scoping. Exclude patterns still win over these.
    include_group_patterns: Optional[List[str]] = None
    include_stream_patterns: Optional[List[str]] = None
    account_ids: Optional[List[int]] = None  # M3U accounts to include in digest notifications; empty = all


# -------------------------------------------------------------------------
# M3U Change Tracking API
# -------------------------------------------------------------------------

@router.get("/changes/exclusions")
async def get_m3u_change_exclusions():
    """Read the shared view exclusions (not digest notification patterns)."""
    db = get_session()
    try:
        return list_exclusions(db)
    finally:
        db.close()


@router.patch("/changes/exclusions", dependencies=[RequireAdminIfEnabled])
async def patch_m3u_change_exclusions(request: M3UChangeExclusionsUpdate):
    """Atomically add/remove exact account/group identities, or clear the list."""
    db = get_session()
    try:
        return update_exclusions(db, request)
    finally:
        db.close()


@router.get("/changes/groups")
async def get_m3u_change_groups(
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=200),
    m3u_account_id: Optional[int] = Query(None, gt=0, le=2**63 - 1),
    search: str = Query("", max_length=255),
):
    """Discover recorded groups plus saved exclusions, independently of view filters."""
    db = get_session()
    try:
        return list_groups(db, page, page_size, m3u_account_id, search)
    finally:
        db.close()


@router.get("/changes")
async def get_m3u_changes(
    # Bounds enforced here (bead enhancedchannelmanager-g4z2h, systemic sibling
    # of 1a5mf): page<1 / page_size<1 previously produced an invalid SQL
    # OFFSET/LIMIT instead of a clean 422. Upper bound is generous — the
    # M3UChangesTab UI's largest page-size option is 100 (M3UChangesTab.tsx).
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(50, ge=1, le=200, description="Results per page"),
    m3u_account_id: Optional[int] = None,
    change_type: Optional[str] = None,
    enabled: Optional[bool] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = "desc",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_excluded: bool = False,
):
    """
    Get paginated list of M3U change logs.

    Args:
        page: Page number (1-indexed)
        page_size: Number of items per page
        m3u_account_id: Filter by M3U account ID
        change_type: Filter by change type (group_added, group_removed, streams_added, streams_removed)
        enabled: Filter by enabled status (true/false)
        sort_by: Column to sort by (change_time, m3u_account_id, change_type, group_name, count, enabled)
        sort_order: Sort order (asc or desc, default: desc)
        date_from: Filter changes from this date (ISO format)
        date_to: Filter changes until this date (ISO format)
    """
    logger.debug("[M3U-DIGEST] GET /api/m3u/changes - page=%s m3u_account_id=%s change_type=%s", page, m3u_account_id, change_type)
    from datetime import datetime as dt
    from models import M3UChangeLog

    db = get_session()
    try:
        query = db.query(M3UChangeLog)
        if not include_excluded:
            query = visible_changes(query)

        # Apply filters
        if m3u_account_id:
            query = query.filter(M3UChangeLog.m3u_account_id == m3u_account_id)
        if change_type:
            query = query.filter(M3UChangeLog.change_type == change_type)
        if enabled is not None:
            query = query.filter(M3UChangeLog.enabled == enabled)
        if date_from:
            try:
                date_from_dt = dt.fromisoformat(date_from.replace("Z", "+00:00"))
                query = query.filter(M3UChangeLog.change_time >= date_from_dt)
            except ValueError:
                pass  # Invalid date format from client; ignore filter
        if date_to:
            try:
                date_to_dt = dt.fromisoformat(date_to.replace("Z", "+00:00"))
                query = query.filter(M3UChangeLog.change_time <= date_to_dt)
            except ValueError:
                pass  # Invalid date format from client; ignore filter

        # Get total count
        total = query.count()

        # Apply sorting
        sort_columns = {
            "change_time": M3UChangeLog.change_time,
            "m3u_account_id": M3UChangeLog.m3u_account_id,
            "change_type": M3UChangeLog.change_type,
            "group_name": M3UChangeLog.group_name,
            "count": M3UChangeLog.count,
            "enabled": M3UChangeLog.enabled,
        }
        sort_column = sort_columns.get(sort_by, M3UChangeLog.change_time)
        if sort_order == "asc":
            query = query.order_by(sort_column.asc())
        else:
            query = query.order_by(sort_column.desc())

        # Apply pagination
        changes = (
            query.offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        return {
            "results": [c.to_dict() for c in changes],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
        }
    finally:
        db.close()


@router.get("/changes/summary")
async def get_m3u_changes_summary(
    hours: int = 24,
    m3u_account_id: Optional[int] = None,
    include_excluded: bool = False,
):
    """
    Get aggregated summary of M3U changes.

    Args:
        hours: Look back this many hours (default: 24)
        m3u_account_id: Filter by M3U account ID
    """
    logger.debug("[M3U-DIGEST] GET /api/m3u/changes/summary - hours=%s m3u_account_id=%s", hours, m3u_account_id)
    from datetime import datetime as dt, timedelta
    from m3u_change_detector import M3UChangeDetector

    db = get_session()
    try:
        detector = M3UChangeDetector(db)
        since = dt.utcnow() - timedelta(hours=hours)
        summary = detector.get_change_summary(since, m3u_account_id, apply_view_exclusions=not include_excluded)
        return summary
    finally:
        db.close()


@router.get("/accounts/{account_id}/changes")
async def get_m3u_account_changes(
    account_id: int,
    # Bounds enforced here (bead enhancedchannelmanager-g4z2h, systemic sibling
    # of 1a5mf): page<1 / page_size<1 previously produced an invalid SQL
    # OFFSET/LIMIT instead of a clean 422. No caller currently found (frontend
    # or MCP) — ceiling mirrors the sibling GET /api/m3u/changes endpoint.
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(50, ge=1, le=200, description="Results per page"),
    change_type: Optional[str] = None,
):
    """
    Get change history for a specific M3U account.

    Args:
        account_id: M3U account ID
        page: Page number (1-indexed)
        page_size: Number of items per page
        change_type: Filter by change type
    """
    logger.debug("[M3U-DIGEST] GET /api/m3u/accounts/%s/changes - page=%s change_type=%s", account_id, page, change_type)
    from models import M3UChangeLog

    db = get_session()
    try:
        query = db.query(M3UChangeLog).filter(M3UChangeLog.m3u_account_id == account_id)

        if change_type:
            query = query.filter(M3UChangeLog.change_type == change_type)

        total = query.count()

        changes = (
            query.order_by(M3UChangeLog.change_time.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        return {
            "results": [c.to_dict() for c in changes],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
            "m3u_account_id": account_id,
        }
    finally:
        db.close()


@router.get("/snapshots")
async def get_m3u_snapshots(
    m3u_account_id: Optional[int] = None,
    limit: int = 10,
):
    """
    Get recent M3U snapshots.

    Args:
        m3u_account_id: Filter by M3U account ID
        limit: Maximum number of snapshots to return
    """
    logger.debug("[M3U-DIGEST] GET /api/m3u/snapshots - m3u_account_id=%s limit=%s", m3u_account_id, limit)
    from models import M3USnapshot

    db = get_session()
    try:
        query = db.query(M3USnapshot)

        if m3u_account_id:
            query = query.filter(M3USnapshot.m3u_account_id == m3u_account_id)

        snapshots = query.order_by(M3USnapshot.snapshot_time.desc()).limit(limit).all()

        return [s.to_dict() for s in snapshots]
    finally:
        db.close()


# -------------------------------------------------------------------------
# M3U Digest Settings API
# -------------------------------------------------------------------------

@router.get("/digest/settings")
async def get_m3u_digest_settings():
    """Get M3U digest email settings."""
    logger.debug("[M3U-DIGEST] GET /api/m3u/digest/settings")
    from tasks.m3u_digest import get_or_create_digest_settings

    db = get_session()
    try:
        settings = get_or_create_digest_settings(db)
        return settings.to_dict()
    finally:
        db.close()


def _stored_delivery_value(settings, field: str):
    if field == "email_recipients":
        return settings.get_email_recipients()
    return getattr(settings, field)


def _reject_mcp_delivery_change(
    update: M3UDigestSettingsUpdate, settings, caller_is_mcp: bool, http_request: Request,
) -> None:
    """Refuse the MCP sidecar any change to the digest's delivery settings.

    ``auth.mcp_capabilities.MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS`` says why
    (bead 0wttx). A field sent with its stored value is not a change. The
    sidecar is recognised by its credential as well as by the principal, so
    the refusal holds in every auth posture, as the middleware's allow-list
    does. Runs before any field is applied, so a refused request writes nothing.
    """
    if not (caller_is_mcp or request_presents_mcp_service_credential(http_request)):
        return
    refused = [
        field
        for field in MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS
        if getattr(update, field) is not None
        and getattr(update, field) != _stored_delivery_value(settings, field)
    ]
    if refused:
        logger.warning(
            "[M3U-DIGEST] MCP service principal refused a digest delivery change: %s",
            ", ".join(refused),
        )
        raise HTTPException(status_code=403, detail=mcp_m3u_digest_settings_refusal_detail(refused))


@router.put("/digest/settings")
async def update_m3u_digest_settings(
    request: M3UDigestSettingsUpdate,
    http_request: Request,
    _admin=RequireAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Update M3U digest email settings.

    Admin-gated (bead enhancedchannelmanager-f88y3.10; a trade-off): the
    settings name the digest e-mail recipients,
    so a non-admin could redirect every digest. Plain admin tier: the 04c0u.4
    matrix admits the MCP principal here for ``update_m3u_digest_settings``,
    but not to change the delivery settings (bead 0wttx,
    :func:`_reject_mcp_delivery_change`).
    """
    logger.debug("[M3U-DIGEST] PUT /api/m3u/digest/settings")
    from tasks.m3u_digest import get_or_create_digest_settings

    db = get_session()
    try:
        settings = get_or_create_digest_settings(db)
        _reject_mcp_delivery_change(request, settings, caller_is_mcp, http_request)

        # Validate and apply updates
        if request.enabled is not None:
            settings.enabled = request.enabled

        if request.frequency is not None:
            if request.frequency not in ("immediate", "hourly", "daily", "weekly"):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid frequency. Must be: immediate, hourly, daily, or weekly"
                )
            settings.frequency = request.frequency

        if request.email_recipients is not None:
            # Validate email addresses
            email_pattern = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
            for email in request.email_recipients:
                if not email_pattern.match(email):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid email address: {email}"
                    )
            settings.set_email_recipients(request.email_recipients)

        if request.include_group_changes is not None:
            settings.include_group_changes = request.include_group_changes

        if request.include_stream_changes is not None:
            settings.include_stream_changes = request.include_stream_changes

        if request.show_detailed_list is not None:
            settings.show_detailed_list = request.show_detailed_list

        if request.min_changes_threshold is not None:
            if request.min_changes_threshold < 1:
                raise HTTPException(
                    status_code=400,
                    detail="min_changes_threshold must be at least 1"
                )
            settings.min_changes_threshold = request.min_changes_threshold

        if request.send_to_discord is not None:
            settings.send_to_discord = request.send_to_discord

        if request.send_to_webhook is not None:
            settings.send_to_webhook = request.send_to_webhook

        # Exclude patterns, and the GH #1069 include patterns: one write-time
        # check for all four lists (_cleaned_patterns).
        for field, label, setter in (
            ("exclude_group_patterns", "group exclude", settings.set_exclude_group_patterns),
            ("exclude_stream_patterns", "stream exclude", settings.set_exclude_stream_patterns),
            ("include_group_patterns", "group include", settings.set_include_group_patterns),
            ("include_stream_patterns", "stream include", settings.set_include_stream_patterns),
        ):
            patterns = getattr(request, field)
            if patterns is not None:
                setter(_cleaned_patterns(patterns, label))

        if request.account_ids is not None:
            settings.set_account_ids(request.account_ids)

        db.commit()
        db.refresh(settings)

        # Log to journal
        journaled = journal.log_entry(
            category="m3u",
            action_type="update",
            entity_id=settings.id,
            entity_name="M3U Digest Settings",
            description="Updated M3U digest email settings",
            after_value=settings.to_dict(),
        )

        return journal_residue.respond(
            settings.to_dict(), [journaled], context="update m3u digest settings", log_tag="M3U-DIGEST",
        )
    finally:
        db.close()


@router.post("/digest/test")
async def send_test_m3u_digest(_admin=RequireHumanAdminForOutboundTest):
    """Send a test M3U digest email.

    bead 9kwzp.6: admin-gated, and the static MCP service principal is
    refused. This endpoint carried NO route dependency. It runs the real
    digest task with ``force=True``, which sends to the STORED recipient list
    over the STORED SMTP credentials and the STORED Discord webhook — the
    caller supplies nothing and learns the delivery verdict, the same class as
    ``/api/settings/test-smtp`` that bead i4qrp closed.

    ``RequireAdminIfEnabled`` would NOT do here: the MCP principal carries
    ``is_admin=True``, so the plain admin gate leaves exactly the half this
    bead is about open. The gate no-ops when ``require_auth`` is False or
    setup is incomplete, so first-run configuration is untouched.
    """
    logger.debug("[M3U-DIGEST] POST /api/m3u/digest/test")
    from tasks.m3u_digest import M3UDigestTask, get_or_create_digest_settings

    db = get_session()
    try:
        settings = get_or_create_digest_settings(db)

        has_email = bool(settings.get_email_recipients())
        has_discord = bool(settings.send_to_discord)
        has_webhook = bool(settings.send_to_webhook)
        if not has_email and not has_discord and not has_webhook:
            raise HTTPException(
                status_code=400,
                detail=(
                    "No notification targets configured. Please add email recipients "
                    "or enable Discord or webhook delivery."
                ),
            )

        task = M3UDigestTask()
        result = await task.execute(force=True)

        return {
            "success": result.success,
            "message": result.message,
            "details": result.details,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[M3U-DIGEST] Failed to send test digest: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        db.close()
