"""Auto-hide channels whose streams all fail probes (bead vw2e3, GH #1269).

* ``GET /api/channel-health-visibility/settings``: the settings, plus whether
  the connected Dispatcharr can hide channels (0.25+) and why not.
* ``PATCH /api/channel-health-visibility/settings`` (admin): change them.
  Turning the feature on is refused (409, nothing saved) when Dispatcharr
  cannot hide channels, instead of saving a setting that would do nothing.
* ``GET /api/channel-health-visibility/preview``: what a complete probe run
  would hide and show now, by each stream's latest probe. Changes nothing.
* ``GET /api/channel-health-visibility/channels``: the channels ECM hid, with
  the reason, and the ones the operator has shown again (overrides).
* ``POST /api/channel-health-visibility/channels/{channel_id}/show`` (admin):
  show a channel ECM hid and record the operator override.

All five are on the MCP allow-list (the ``get_auto_hide_settings``,
``update_auto_hide_settings``, ``preview_auto_hide``,
``list_auto_hidden_channels`` and ``show_auto_hidden_channel`` tools) and no
field is refused to the MCP key: the settings route takes only the three
feature settings and refuses any other field by name (422) for every caller.
"""
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

import channel_health_visibility as visibility
import journal
from auth.dependencies import require_admin_for
from dispatcharr_client import get_client, upstream_http_exception
from log_utils import redact_exception

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channel-health-visibility", tags=["Channel Health Visibility"])

SETTINGS_ADMIN_ACTION = "change the auto-hide settings for channels whose streams fail probes"
SHOW_ADMIN_ACTION = "show a channel ECM auto-hid"
_SETTINGS_ADMIN = require_admin_for(SETTINGS_ADMIN_ACTION)
_SHOW_ADMIN = require_admin_for(SHOW_ADMIN_ACTION)

_ALLOWED_FIELDS = ("enabled", "broken_flags", "outage_guard_percent")
_UNREADABLE = "Could not read the channels from Dispatcharr. Nothing was changed."
_ChannelId = Annotated[int, Field(gt=0, le=2**31 - 1)]


class AutoHideSettingsUpdate(BaseModel):
    """Change one or more of the auto-hide settings."""

    model_config = ConfigDict(extra="forbid")
    enabled: Optional[StrictBool] = None
    broken_flags: Optional[list[str]] = Field(default=None, max_length=len(visibility.BROKEN_FLAGS))
    outage_guard_percent: Optional[int] = Field(
        default=None, strict=True, ge=visibility.OUTAGE_GUARD_MIN, le=visibility.OUTAGE_GUARD_MAX,
    )

    @field_validator("broken_flags")
    @classmethod
    def _known_flags(cls, value):
        if value is None:
            return value
        unknown = sorted(set(value) - set(visibility.BROKEN_FLAGS))
        if unknown:
            raise ValueError(
                f"unknown flag(s) {', '.join(unknown)}; choose from {', '.join(visibility.BROKEN_FLAGS)}"
            )
        return value


async def _support() -> dict:
    try:
        client = get_client()
    except Exception as exc:  # noqa: BLE001 - not configured yet
        logger.info("[AUTO-HIDE] No Dispatcharr client (%s)", type(exc).__name__)
        client = None
    if client is None:
        return await visibility.feature_support(_NoClient())
    return await visibility.feature_support(client)


class _NoClient:
    async def get_version(self, **_kwargs):
        raise RuntimeError("Dispatcharr is not configured")


@router.get("/settings")
async def get_auto_hide_settings():
    from config import get_settings

    return {**visibility.settings_view(get_settings()), "support": await _support()}


@router.patch("/settings", dependencies=[_SETTINGS_ADMIN])
async def update_auto_hide_settings(request: AutoHideSettingsUpdate):
    """Change the settings. Any other field is refused by name (422, extra=forbid)."""
    if request.enabled is None and request.broken_flags is None and request.outage_guard_percent is None:
        raise HTTPException(
            status_code=422,
            detail="Nothing to change: send enabled, broken_flags or outage_guard_percent.",
        )
    support = await _support()
    if request.enabled is True and not support["supported"]:
        raise HTTPException(
            status_code=409,
            detail=f"{support['reason']} Auto-hide was not turned on.",
        )
    before, after = visibility.save_feature_settings(
        enabled=request.enabled,
        broken_flags=request.broken_flags,
        outage_guard_percent=request.outage_guard_percent,
    )
    if before != after:
        journal.log_entry(
            category="settings",
            action_type="update",
            entity_name="Auto-hide broken channels",
            description=(
                f"Auto-hide channels whose streams all fail probes: "
                f"{'on' if after['enabled'] else 'off'}, broken flags "
                f"{', '.join(after['broken_flags']) or 'none (failed probes only)'}, "
                f"outage guard {after['outage_guard_percent']}%"
            ),
            before_value={key: before[key] for key in _ALLOWED_FIELDS},
            after_value={key: after[key] for key in _ALLOWED_FIELDS},
        )
    return {**after, "support": support}


@router.get("/preview")
async def preview_auto_hide():
    try:
        result = await visibility.preview(get_client())
    except Exception as e:  # noqa: BLE001
        logger.error("[AUTO-HIDE] Preview failed: %s", redact_exception(e))
        raise HTTPException(status_code=503, detail=_UNREADABLE.replace(" Nothing was changed.", ""))
    return {**result, "support": await _support()}


@router.get("/channels")
async def list_auto_hidden_channels():
    return {"channels": visibility.list_rows()}


@router.post("/channels/{channel_id}/show", dependencies=[_SHOW_ADMIN])
async def show_auto_hidden_channel(channel_id: _ChannelId):
    try:
        row = await visibility.show_now(get_client(), channel_id)
    except visibility.AutoHideUnavailable as e:
        raise HTTPException(status_code=409, detail=f"{e} Nothing was changed.")
    except visibility.AutoHideNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:  # noqa: BLE001
        upstream = upstream_http_exception(e)
        if upstream is not None:
            raise upstream
        logger.error("[AUTO-HIDE] Show failed: %s", redact_exception(e))
        raise HTTPException(status_code=503, detail=_UNREADABLE)
    return row
