"""
Profiles router — stream and channel profile endpoints.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import hmac
import logging
import time

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from auth import ResolveIsMcpServicePrincipalIfEnabled, request_presents_mcp_service_credential
from auth.mcp_capabilities import (
    mcp_channel_profile_create_refusal_detail,
    mcp_channel_profile_create_refused_fields,
)
from dispatcharr_client import DispatcharrClient, get_client, upstream_http_exception
from dispatcharr_feature_gates import CHANNEL_PROFILE_START_EMPTY, dispatcharr_feature_support
from locked_stream_profiles import locked_stream_profile_report
from log_utils import redact_exception, redact_exception_text
from profile_recovery import recovery_binding, recovery_destination_matches, recovery_operator

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Stream Profiles"])

# bead vrjwg: stream and channel profiles live in Dispatcharr and are shared by
# every user, so every write here is admin-only. The reads stay on ``router``.
# The writes are on the two routers below, which ``main`` mounts behind
# ``auth.require_admin_for`` with their actions (``routers.ADMIN_WRITE_ROUTERS``),
# so this module need not import ``auth``. The MCP principal is admitted by
# that gate; ``auth.mcp_capabilities`` decides which routes it reaches.
stream_profile_admin_router = APIRouter(tags=["Stream Profiles"])
STREAM_PROFILE_ADMIN_ACTION = "create stream profiles"
channel_profile_admin_router = APIRouter(tags=["Stream Profiles"])
CHANNEL_PROFILE_ADMIN_ACTION = "change channel profiles"


# Stream Profiles
@router.get("/api/stream-profiles")
async def get_stream_profiles():
    """List available stream profiles."""
    logger.debug("[PROFILES] GET /stream-profiles")
    client = get_client()
    try:
        start = time.time()
        result = await client.get_stream_profiles()
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[PROFILES] Fetched stream profiles in %.1fms", elapsed_ms)
        return result
    except Exception as e:
        logger.error("[PROFILES] Failed to fetch stream profiles: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/stream-profiles/locked-report")
async def get_locked_stream_profile_report():
    """Name the locked stream profiles that are not Dispatcharr built-ins.

    Earlier ECM restores could create such profiles and Dispatcharr refuses to
    delete them (bead owwh7). Read-only: nothing is sent to Dispatcharr but the
    profile list read.
    """
    logger.debug("[PROFILES] GET /stream-profiles/locked-report")
    client = get_client()
    try:
        profiles = await client.get_stream_profiles()
    except Exception as e:
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Locked stream profile report rejected by Dispatcharr: %s", redact_exception_text(e))
            raise mapped
        logger.error("[PROFILES] Failed to read stream profiles for the locked report: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    report = locked_stream_profile_report(profiles)
    if report["profiles"]:
        logger.info(
            "[PROFILES] %d locked stream profile(s) are not Dispatcharr built-ins: ids %s",
            len(report["profiles"]),
            [p["id"] for p in report["profiles"]],
        )
    return report


@stream_profile_admin_router.post("/api/stream-profiles")
async def create_stream_profile(request: Request):
    """Create a new stream profile in Dispatcharr."""
    logger.debug("[PROFILES] POST /stream-profiles")
    client = get_client()
    try:
        body = await request.json()
        if isinstance(body, dict):
            # Dispatcharr refuses to edit or delete a locked profile, so a
            # forwarded ``locked`` let a caller create one nobody can remove.
            # ECM never creates locked profiles (bead shx57).
            body = {key: value for key, value in body.items() if key != "locked"}
        start = time.time()
        result = await client.create_stream_profile(body)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Created stream profile id=%s name=%s in %.1fms", result.get("id"), result.get("name"), elapsed_ms)
        return result
    except Exception as e:
        logger.error("[PROFILES] Failed to create stream profile: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# Channel Profiles
@router.get("/api/channel-profiles", tags=["Channel Profiles"])
async def get_channel_profiles():
    """Get all channel profiles."""
    return await _get_channel_profiles(get_client())


async def _get_channel_profiles(client: DispatcharrClient):
    logger.debug("[PROFILES] GET /channel-profiles")
    try:
        start = time.time()
        result = await client.get_channel_profiles()
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[PROFILES] Fetched channel profiles in %.1fms", elapsed_ms)
        return result
    except Exception as e:
        # An upstream 4xx (e.g. auth/validation) surfaces the actionable status
        # + detail instead of an opaque 500 (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Fetch channel profiles rejected by Dispatcharr: %s", redact_exception_text(e))
            raise mapped
        logger.error("[PROFILES] Failed to fetch channel profiles: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


class ChannelProfileCreateRequest(BaseModel):
    """Body of ``POST /api/channel-profiles`` (bead 2qhk4).

    ``start_empty`` true creates the profile with no channels enabled
    (Dispatcharr 0.30+). Omitted, null or false enables every existing channel,
    as profile creation always has. Other fields still reach Dispatcharr for a
    human caller; the MCP sidecar may send only ``name`` and ``start_empty``.
    """

    model_config = ConfigDict(extra="allow")

    name: str
    start_empty: Optional[StrictBool] = None


@router.get("/api/channel-profiles/create-options", tags=["Channel Profiles"])
async def get_channel_profile_create_options():
    """Say whether a new channel profile may start empty on this Dispatcharr.

    Read-only. ``start_empty.supported`` is false, with a ``reason``, when
    Dispatcharr is older than 0.30 or its version cannot be read (bead 2qhk4).
    """
    support = await dispatcharr_feature_support(get_client(), CHANNEL_PROFILE_START_EMPTY)
    return {"start_empty": support.as_dict()}


def _reject_mcp_profile_fields(data: dict, caller_is_mcp: bool, http_request: Request) -> None:
    """Refuse the MCP sidecar any create field but ``name`` and ``start_empty``.

    The sidecar is recognised by its credential as well as by the principal,
    so the refusal holds in every auth posture. Runs before Dispatcharr is
    called, so a refused request creates nothing.
    """
    if not (caller_is_mcp or request_presents_mcp_service_credential(http_request)):
        return
    refused = mcp_channel_profile_create_refused_fields(data)
    if refused:
        logger.warning(
            "[PROFILES] MCP service principal refused channel profile fields: %s",
            ", ".join(refused),
        )
        raise HTTPException(status_code=403, detail=mcp_channel_profile_create_refusal_detail(refused))


@channel_profile_admin_router.post("/api/channel-profiles", tags=["Channel Profiles"])
async def create_channel_profile(
    body: ChannelProfileCreateRequest,
    http_request: Request,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Create a new channel profile, with every channel enabled or with none."""
    logger.debug("[PROFILES] POST /channel-profiles")
    _reject_mcp_profile_fields(body.model_dump(exclude_unset=True), caller_is_mcp, http_request)
    client = get_client()
    data = body.model_dump(exclude_unset=True)
    start_empty = data.pop("start_empty", None)
    if start_empty is True:
        # Dispatcharr before 0.30 ignores start_empty and enables every
        # channel, the opposite of what was asked, so refuse instead.
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        if not support.supported:
            logger.info("[PROFILES] Refused an empty channel profile: %s", support.reason)
            raise HTTPException(status_code=409, detail=support.reason)
        data["start_empty"] = True
    try:
        start = time.time()
        result = await client.create_channel_profile(data)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Created channel profile id=%s name=%s in %.1fms", result.get("id"), result.get("name"), elapsed_ms)
        return result
    except Exception as e:
        # An upstream 4xx (e.g. validation, name conflict) surfaces the
        # actionable status + detail instead of an opaque 500 (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Create channel profile rejected by Dispatcharr: %s", redact_exception_text(e))
            raise mapped
        logger.error("[PROFILES] Failed to create channel profile: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/channel-profiles/{profile_id}", tags=["Channel Profiles"])
async def get_channel_profile(profile_id: int):
    """Get a single channel profile."""
    return await _get_channel_profile(get_client(), profile_id)


async def _get_channel_profile(client: DispatcharrClient, profile_id: int):
    logger.debug("[PROFILES] GET /channel-profiles/%s", profile_id)
    try:
        start = time.time()
        result = await client.get_channel_profile(profile_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[PROFILES] Fetched channel profile id=%s in %.1fms", profile_id, elapsed_ms)
        return result
    except Exception as e:
        # An upstream 4xx (e.g. a 404 for a missing profile) surfaces the
        # actionable status + detail instead of an opaque 500 (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Fetch channel profile %s rejected by Dispatcharr: %s", profile_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[PROFILES] Failed to fetch channel profile id=%s: %s", profile_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@channel_profile_admin_router.patch("/api/channel-profiles/{profile_id}", tags=["Channel Profiles"])
async def update_channel_profile(profile_id: int, request: Request):
    """Update a channel profile."""
    logger.debug("[PROFILES] PATCH /channel-profiles/%s", profile_id)
    client = get_client()
    try:
        data = await request.json()
        start = time.time()
        result = await client.update_channel_profile(profile_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Updated channel profile id=%s in %.1fms", profile_id, elapsed_ms)
        return result
    except Exception as e:
        # An upstream 4xx (e.g. validation, name conflict, missing profile)
        # surfaces the actionable status + detail instead of an opaque 500
        # (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Update channel profile %s rejected by Dispatcharr: %s", profile_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[PROFILES] Failed to update channel profile id=%s: %s", profile_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@channel_profile_admin_router.delete("/api/channel-profiles/{profile_id}", tags=["Channel Profiles"])
async def delete_channel_profile(profile_id: int):
    """Delete a channel profile."""
    logger.debug("[PROFILES] DELETE /channel-profiles/%s", profile_id)
    client = get_client()
    try:
        start = time.time()
        await client.delete_channel_profile(profile_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Deleted channel profile id=%s in %.1fms", profile_id, elapsed_ms)
        return {"status": "deleted"}
    except Exception as e:
        # An upstream 4xx (e.g. a 404 for a missing profile, or a conflict)
        # surfaces the actionable status + detail instead of an opaque 500
        # (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Delete channel profile %s rejected by Dispatcharr: %s", profile_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[PROFILES] Failed to delete channel profile id=%s: %s", profile_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@channel_profile_admin_router.patch(
    "/api/channel-profiles/{profile_id}/channels/bulk-update", tags=["Channel Profiles"],
)
async def bulk_update_profile_channels(profile_id: int, request: Request):
    """Bulk enable/disable channels for a profile."""
    return await _bulk_update_profile_channels(get_client(), profile_id, request)


async def _bulk_update_profile_channels(client: DispatcharrClient, profile_id: int, request: Request):
    logger.debug("[PROFILES] PATCH /channel-profiles/%s/channels/bulk-update", profile_id)
    try:
        data = await request.json()
        start = time.time()
        result = await client.bulk_update_profile_channels(profile_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Bulk updated channels for profile id=%s in %.1fms", profile_id, elapsed_ms)
        return result
    except Exception as e:
        # A missing profile id (or invalid channel id) surfaces as an upstream
        # 4xx — map it to a clean 4xx instead of an opaque 500 (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Bulk update profile %s channels rejected by Dispatcharr: %s", profile_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[PROFILES] Failed to bulk update profile channels id=%s: %s",
            profile_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@channel_profile_admin_router.patch(
    "/api/channel-profiles/{profile_id}/channels/{channel_id}", tags=["Channel Profiles"],
)
async def update_profile_channel(profile_id: int, channel_id: int, request: Request):
    """Enable/disable a single channel for a profile."""
    return await _update_profile_channel(get_client(), profile_id, channel_id, request)


async def _update_profile_channel(client: DispatcharrClient, profile_id: int, channel_id: int, request: Request):
    logger.debug("[PROFILES] PATCH /channel-profiles/%s/channels/%s", profile_id, channel_id)
    try:
        data = await request.json()
        start = time.time()
        result = await client.update_profile_channel(profile_id, channel_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[PROFILES] Updated channel %s in profile %s in %.1fms", channel_id, profile_id, elapsed_ms)
        return result
    except Exception as e:
        # An upstream 4xx (e.g. a missing profile/channel id, or validation)
        # surfaces the actionable status + detail instead of an opaque 500
        # (bd-lsctv, GH #720).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[PROFILES] Update profile %s channel %s rejected by Dispatcharr: %s", profile_id, channel_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[PROFILES] Failed to update profile channel profile_id=%s channel_id=%s: %s",
            profile_id, channel_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


async def _recovery_client(request: Request) -> DispatcharrClient:
    binding = request.headers.get("X-ECM-Profile-Recovery", "")
    if len(binding) == 64 and binding.isascii():
        operator = await recovery_operator(request)
        client = get_client()
        if hmac.compare_digest(binding, recovery_binding(client, operator)):
            return client
    raise HTTPException(409, "Profile recovery requires the original ECM operator and Dispatcharr connection.")


# Separate routes fail closed when the binding is missing or when a new
# frontend talks to an older backend. Ordinary profile callers are unchanged.
@router.get("/api/created-channel-profiles/catalog", tags=["Channel Profiles"])
async def get_recovery_catalog(request: Request, response: Response):
    """Load the picker catalog from the same destination as the tab's settings."""
    client = get_client()
    if not recovery_destination_matches(request.headers.get("X-ECM-Profile-Destination", ""), client):
        raise HTTPException(409, "The Dispatcharr destination changed. Reload the channel manager.")
    response.headers["Cache-Control"] = "private, no-store"
    return await _get_channel_profiles(client)


@router.get("/api/created-channel-profiles", tags=["Channel Profiles"])
async def get_recovery_profiles(response: Response, client: DispatcharrClient = Depends(_recovery_client)):
    response.headers["Cache-Control"] = "private, no-store"
    return await _get_channel_profiles(client)


@router.get("/api/created-channel-profiles/{profile_id}", tags=["Channel Profiles"])
async def get_recovery_profile(profile_id: int, response: Response, client: DispatcharrClient = Depends(_recovery_client)):
    response.headers["Cache-Control"] = "private, no-store"
    return await _get_channel_profile(client, profile_id)


@channel_profile_admin_router.patch(
    "/api/created-channel-profiles/{profile_id}/channels/bulk-update", tags=["Channel Profiles"],
)
async def bulk_update_recovery_profile(profile_id: int, request: Request, client: DispatcharrClient = Depends(_recovery_client)):
    return await _bulk_update_profile_channels(client, profile_id, request)


@channel_profile_admin_router.patch(
    "/api/created-channel-profiles/{profile_id}/channels/{channel_id}", tags=["Channel Profiles"],
)
async def update_recovery_profile(
    profile_id: int, channel_id: int, request: Request, client: DispatcharrClient = Depends(_recovery_client),
):
    return await _update_profile_channel(client, profile_id, channel_id, request)
