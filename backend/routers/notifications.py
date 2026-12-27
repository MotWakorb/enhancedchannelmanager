"""
Notifications router — notification CRUD endpoints.

Extracted from main.py (Phase 3 of v0.13.0 backend refactor).
"""
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from database import get_session
from services.notification_service import create_notification_internal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/notifications", tags=["Notifications"])

# bead 5k016: notifications are stored once for the install, read state
# included, so every user sees the same list and the same unread count. Adding,
# deleting and marking them read are admin-only; the list read stays on
# ``router``. This module does not import ``auth``: ``main`` mounts the three
# routers below behind ``auth.require_admin_for`` with their actions, through
# ``routers.ADMIN_WRITE_ROUTERS``. The MCP principal is admitted by that gate;
# ``auth.mcp_capabilities`` lets it reach only the bulk delete and mark-all-read.
#
# Each router keeps its routes in their original order, which decides matching:
# ``/mark-all-read`` and ``/by-source`` are declared before ``/{notification_id}``.
notification_create_admin_router = APIRouter(prefix="/api/notifications", tags=["Notifications"])
NOTIFICATION_CREATE_ADMIN_ACTION = "add notifications"
notification_read_state_admin_router = APIRouter(prefix="/api/notifications", tags=["Notifications"])
NOTIFICATION_READ_STATE_ADMIN_ACTION = "mark notifications read or unread"
notification_delete_admin_router = APIRouter(prefix="/api/notifications", tags=["Notifications"])
NOTIFICATION_DELETE_ADMIN_ACTION = "delete notifications"


class CreateNotificationRequest(BaseModel):
    notification_type: str = "info"
    title: Optional[str] = None
    message: str
    source: Optional[str] = None
    source_id: Optional[str] = None
    action_label: Optional[str] = None
    action_url: Optional[str] = None
    metadata: Optional[dict] = None
    send_alerts: bool = True


class NotificationIdsRequest(BaseModel):
    notification_ids: list[int] = Field(default_factory=list, max_length=499)


@router.get("")
async def get_notifications(
    # Bounds enforced here (bead enhancedchannelmanager-g4z2h, systemic sibling
    # of 1a5mf): page<1 / page_size<1 previously produced an invalid SQL
    # OFFSET/LIMIT instead of a clean 422. Upper bound is generous — the only
    # real caller (NotificationCenter.tsx, and the MCP list_notifications tool)
    # requests page_size=20; default is 50.
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(50, ge=1, le=100, description="Results per page"),
    unread_only: bool = False,
    notification_type: Optional[str] = None,
):
    """Get notifications with pagination and filtering."""
    logger.debug("[NOTIFY] GET /notifications - page=%s unread_only=%s type=%s", page, unread_only, notification_type)
    from models import Notification

    session = get_session()
    try:
        query = session.query(Notification)

        # Filter by read status
        if unread_only:
            query = query.filter(Notification.read == False)

        # Filter by type
        if notification_type:
            query = query.filter(Notification.type == notification_type)

        # Order by most recent first
        query = query.order_by(Notification.created_at.desc())

        # Get total count
        total = query.count()

        # Apply pagination
        offset = (page - 1) * page_size
        notifications = query.offset(offset).limit(page_size).all()

        # Get unread count
        unread_count = session.query(Notification).filter(Notification.read == False).count()

        return {
            "notifications": [n.to_dict() for n in notifications],
            "total": total,
            "unread_count": unread_count,
            "page": page,
            "page_size": page_size,
        }
    finally:
        session.close()


@notification_create_admin_router.post("")
async def create_notification(request: CreateNotificationRequest):
    """Create a new notification (API endpoint).

    Args:
        send_alerts: If True (default), also dispatch to configured alert channels.
    """
    logger.debug("[NOTIFY] POST /notifications - type=%s source=%s", request.notification_type, request.source)
    if not request.message:
        raise HTTPException(status_code=400, detail="Message is required")

    if request.notification_type not in ("info", "success", "warning", "error"):
        raise HTTPException(status_code=400, detail="Invalid notification type")

    result = await create_notification_internal(
        notification_type=request.notification_type,
        title=request.title,
        message=request.message,
        source=request.source,
        alert_category="other",
        source_id=request.source_id,
        action_label=request.action_label,
        action_url=request.action_url,
        metadata=request.metadata,
        send_alerts=request.send_alerts,
    )

    if result is None:
        raise HTTPException(status_code=500, detail="Failed to create notification")

    logger.info("[NOTIFY] Created notification id=%s type=%s source=%s", result.get("id"), request.notification_type, request.source)
    return result


@notification_read_state_admin_router.patch("/mark-all-read")
async def mark_all_notifications_read(body: NotificationIdsRequest | None = None):
    """Mark all notifications as read."""
    logger.debug("[NOTIFY] PATCH /notifications/mark-all-read")
    from datetime import datetime
    from models import Notification

    session = get_session()
    try:
        query = session.query(Notification).filter(Notification.read == False)
        if body is not None:
            query = query.filter(Notification.id.in_(body.notification_ids))
        count = query.update(
            {"read": True, "read_at": datetime.utcnow()},
            synchronize_session=False
        )
        session.commit()
        logger.info("[NOTIFY] Marked all notifications read count=%s", count)
        return {"marked_read": count}
    finally:
        session.close()


@notification_read_state_admin_router.patch("/{notification_id}")
async def update_notification(notification_id: int, read: Optional[bool] = None):
    """Update a notification (mark as read/unread)."""
    logger.debug("[NOTIFY] PATCH /notifications/%s - read=%s", notification_id, read)
    from datetime import datetime
    from models import Notification

    session = get_session()
    try:
        notification = session.query(Notification).filter(Notification.id == notification_id).first()
        if not notification:
            raise HTTPException(status_code=404, detail="Notification not found")

        if read is not None:
            notification.read = read
            notification.read_at = datetime.utcnow() if read else None

        session.commit()
        session.refresh(notification)
        logger.info("[NOTIFY] Updated notification id=%s read=%s", notification_id, read)
        return notification.to_dict()
    finally:
        session.close()


# Declared before ``/{notification_id}``, which would otherwise match
# "by-source" as a notification id and answer 422 (bead f2a14).
@notification_delete_admin_router.delete("/by-source")
async def delete_notifications_by_source(source: str, source_id: Optional[str] = None):
    """Delete notifications matching source and optionally source_id."""
    logger.debug("[NOTIFY] DELETE /notifications/by-source - source=%s source_id=%s", source, source_id)
    from models import Notification

    session = get_session()
    try:
        query = session.query(Notification).filter(Notification.source == source)
        if source_id is not None:
            query = query.filter(Notification.source_id == source_id)

        count = query.delete(synchronize_session=False)
        session.commit()
        logger.info("[NOTIFY] Deleted notifications by source=%s source_id=%s count=%s", source, source_id, count)
        return {"deleted": count, "source": source, "source_id": source_id}
    finally:
        session.close()


@notification_delete_admin_router.delete("/{notification_id}")
async def delete_notification(notification_id: int):
    """Delete a specific notification."""
    logger.debug("[NOTIFY] DELETE /notifications/%s", notification_id)
    from models import Notification

    session = get_session()
    try:
        notification = session.query(Notification).filter(Notification.id == notification_id).first()
        if not notification:
            raise HTTPException(status_code=404, detail="Notification not found")

        session.delete(notification)
        session.commit()
        logger.info("[NOTIFY] Deleted notification id=%s", notification_id)
        return {"deleted": True}
    finally:
        session.close()


@notification_delete_admin_router.delete("")
async def clear_all_notifications(
    read_only: bool = True, body: NotificationIdsRequest | None = None
):
    """Clear notifications. By default only clears read notifications."""
    logger.debug("[NOTIFY] DELETE /notifications - read_only=%s", read_only)
    from models import Notification

    session = get_session()
    try:
        query = session.query(Notification)
        if body is not None:
            query = query.filter(Notification.id.in_(body.notification_ids))
        if read_only:
            query = query.filter(Notification.read == True)

        count = query.delete(synchronize_session=False)
        session.commit()
        logger.info("[NOTIFY] Cleared notifications count=%s read_only=%s", count, read_only)
        return {"deleted": count, "read_only": read_only}
    finally:
        session.close()
