"""
Channel Groups router — group CRUD, hide/restore, orphaned detection/deletion,
auto-created detection, and with-streams endpoints.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import json
import logging
import time
import uuid

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel

from auth import (
    ResolveIsMcpServicePrincipalIfEnabled,
    request_presents_mcp_service_credential,
)
from auth.dependencies import require_admin_for
from auth.mcp_capabilities import (
    mcp_channel_group_update_refusal_detail,
    mcp_channel_group_update_refused_fields,
)
from channel_group_delete import (
    group_delete_failure_detail,
    hide_associated_group,
    read_group_name,
)
from operator_names import UNREAD_GROUP, display_name, name_phrase
from channel_group_custom import (
    CUSTOM_EFFECT_LABEL,
    blocking_channels,
    is_upstream_release_refusal,
    release_refusal_detail,
)
from dispatcharr_feature_gates import (
    CHANNEL_GROUP_CUSTOM,
    CHANNEL_GROUP_ORDER,
    dispatcharr_feature_support,
)
from channel_group_order import GroupOrderError, effective_group_order, merge_group_order
from channel_group_reparent import (
    UNGROUPED_TARGET_GROUP_NAME,
    UngroupedTargetUnavailable,
    delete_group_channels,
    reparent_group_channels,
)
from config import get_settings
from database import get_session
import stream_warning_exclusions
from dispatcharr_client import get_client, upstream_http_exception
from log_utils import (
    exception_type_text,
    redact_exception,
    redact_exception_text,
)
# The ONE journal writer, which CHECKS both of `journal`'s return values (bead
# …-kz089, fix round 5). Imported from the channels router rather than
# reimplemented here for the same reason `reparent_group_channels` lives in its
# own module: a second implementation is a second thing to keep in step, and the
# two delete paths drifting is the defect bead …-jd3kn exists for. No import
# cycle — `routers.channels` does not import this module.
from routers.channels import write_journal_rows
import journal
import journal_residue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channel-groups", tags=["Channel Groups"])

# bead vrjwg: channel groups live in Dispatcharr and the hidden-group list is
# ECM's, both shared by every user, so every write here is admin-only. The
# reads stay open. The MCP principal is admitted by this gate; its effective
# authority is ``auth.mcp_capabilities``.
_ADMIN_GROUP_WRITE = require_admin_for("change channel groups")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class CreateChannelGroupRequest(BaseModel):
    name: str


class DeleteOrphanedGroupsRequest(BaseModel):
    group_ids: list[int] | None = None  # Optional list of group IDs to delete

    class Config:
        # Allow extra fields to be ignored (for future compatibility)
        extra = "ignore"


# ---------------------------------------------------------------------------
# Channel Groups list / create / update
# ---------------------------------------------------------------------------

@router.get("")
async def get_channel_groups():
    """List all channel groups (excluding hidden)."""
    logger.debug("[GROUPS] GET /channel-groups")
    client = get_client()
    try:
        start = time.time()
        groups = await client.get_channel_groups()

        # Filter out hidden groups, but validate the stored name still matches
        # Dispatcharr's current name for that ID. After moving to a new
        # Dispatcharr instance (or restoring an ECM backup against a fresh
        # Dispatcharr), the numeric IDs in hidden_channel_groups can collide
        # with unrelated groups on the new server. Auto-prune stale records.
        from models import HiddenChannelGroup

        groups_by_id = {g.get("id"): g for g in groups}
        with get_session() as db:
            hidden_records = db.query(HiddenChannelGroup).all()
            valid_hidden_ids: set[int] = set()
            stale_to_delete: list[HiddenChannelGroup] = []
            for h in hidden_records:
                live = groups_by_id.get(h.group_id)
                if live is not None and live.get("name") == h.group_name:
                    valid_hidden_ids.add(h.group_id)
                else:
                    stale_to_delete.append(h)
            if stale_to_delete:
                logger.warning(
                    "[GROUPS] Pruning %s stale hidden_channel_groups records "
                    "(IDs reassigned by Dispatcharr or no longer present): %s",
                    len(stale_to_delete),
                    [(h.group_id, h.group_name) for h in stale_to_delete],
                )
                for h in stale_to_delete:
                    db.delete(h)
                db.commit()

        # Get M3U group settings to identify auto-sync groups
        m3u_group_settings = await client.get_all_m3u_group_settings()
        auto_sync_group_ids = {
            gid for gid, settings in m3u_group_settings.items()
            if settings.get("auto_channel_sync")
        }

        # Return groups with is_auto_sync flag, filtered by hidden status
        result = []
        for g in groups:
            if g.get("id") not in valid_hidden_ids:
                group_data = dict(g)
                group_data["is_auto_sync"] = g.get("id") in auto_sync_group_ids
                result.append(group_data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[GROUPS] Fetched %s channel groups in %.1fms", len(result), elapsed_ms)
        return result
    except Exception as e:
        logger.error("[GROUPS] Failed to fetch channel groups: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("", dependencies=[_ADMIN_GROUP_WRITE])
async def create_channel_group(request: CreateChannelGroupRequest):
    """Create a channel group."""
    logger.debug("[GROUPS] POST /channel-groups - name=%s", request.name)
    client = get_client()
    try:
        start = time.time()
        result = await client.create_channel_group(request.name)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[GROUPS] Created channel group id=%s name=%s in %.1fms", result.get('id'), result.get('name'), elapsed_ms)
        return result
    except Exception as e:
        error_str = str(e)
        # Check if this is a "group already exists" error from Dispatcharr
        if "400" in error_str or "already exists" in error_str.lower():
            try:
                # Look up the existing group by name
                groups = await client.get_channel_groups()
                for group in groups:
                    if group.get("name") == request.name:
                        logger.info("[GROUPS] Found existing channel group id=%s name=%s", group.get('id'), group.get('name'))
                        return group
                logger.warning("[GROUPS] Group exists error but could not find group by name: %s", request.name)
            except Exception as search_err:
                logger.error(
                    "[GROUPS] Error searching for existing group: %s",
                    redact_exception_text(search_err),
                )
        logger.error("[GROUPS] Channel group creation failed: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


def _reject_mcp_fields_other_than_name(data: dict, caller_is_mcp: bool, http_request: Request) -> None:
    """Refuse the MCP sidecar any channel group field but the name.

    ``auth.mcp_capabilities.MCP_CHANNEL_GROUP_UPDATE_FIELDS`` says why (bead
    spdn1). The sidecar is recognised by its credential as well as by the
    principal, so the refusal holds in every auth posture, as the middleware's
    allow-list does. Runs before Dispatcharr is called, so a refused request
    changes nothing.
    """
    if not (caller_is_mcp or request_presents_mcp_service_credential(http_request)):
        return
    refused = mcp_channel_group_update_refused_fields(data)
    if refused:
        logger.warning(
            "[GROUPS] MCP service principal refused channel group fields: %s",
            ", ".join(refused),
        )
        raise HTTPException(status_code=403, detail=mcp_channel_group_update_refusal_detail(refused))


@router.patch("/{group_id}", dependencies=[_ADMIN_GROUP_WRITE])
async def update_channel_group(
    group_id: int,
    data: dict,
    http_request: Request,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Update a channel group. The MCP sidecar may change only its name."""
    _reject_mcp_fields_other_than_name(data, caller_is_mcp, http_request)
    logger.debug("[GROUPS] PATCH /channel-groups/%s - data=%s", group_id, data)
    client = get_client()
    # bead r8wd3: a group excluded from the channels-without-streams warning
    # stays excluded when renamed here. Its name before the rename is read only
    # when it is on that list, and the stored entry follows only if it matched.
    renaming_excluded = "name" in data and stream_warning_exclusions.is_excluded(get_settings(), group_id)
    name_before = await read_group_name(client, group_id) if renaming_excluded else None
    try:
        start = time.time()
        result = await client.update_channel_group(group_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[GROUPS] Updated channel group id=%s in %.1fms", group_id, elapsed_ms)
        if renaming_excluded:
            new_name = result.get("name") if isinstance(result, dict) else None
            try:
                await stream_warning_exclusions.record_rename(group_id, name_before, new_name or data.get("name"))
            except Exception as e:  # noqa: BLE001 - the rename itself landed
                logger.warning(
                    "[GROUPS] Renamed group %s but could not update the stream-warning exclusion: %s",
                    group_id, redact_exception(e),
                )
        return result
    except Exception as e:
        logger.error(
            "[GROUPS] Failed to update channel group id=%s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Custom groups (bead 7bn6e)
# ---------------------------------------------------------------------------

async def _refuse_body_fields(http_request: Request, allowed: frozenset[str]) -> dict:
    """Read a JSON object body and refuse, by name, every field not in ``allowed``.

    For every caller, the MCP sidecar included, before Dispatcharr is called.
    An absent or empty body is an empty object.
    """
    raw = await http_request.body()
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    refused = sorted(set(body) - allowed)
    if refused:
        accepted = ", ".join(sorted(allowed)) if allowed else "no fields"
        raise HTTPException(
            status_code=422,
            detail=f"Refused field(s): {', '.join(refused)}. This route accepts {accepted}.",
        )
    return body


async def _require_feature(client, feature: str) -> None:
    """409 with the reason when this Dispatcharr cannot do ``feature``; nothing is sent."""
    support = await dispatcharr_feature_support(client, feature)
    if not support.supported:
        logger.info("[GROUPS] Refused: %s", support.reason)
        raise HTTPException(status_code=409, detail=support.reason)


def _custom_journal_row(group_id: int, group: dict, *, claimed: bool) -> object:
    name = display_name(group, "") or f"Group {group_id}"
    if claimed:
        action, text = "group_claim_custom", f"Claimed '{name}' as custom ({CUSTOM_EFFECT_LABEL})"
    else:
        action, text = "group_release_custom", f"Released '{name}' (no longer {CUSTOM_EFFECT_LABEL.lower()})"
    return journal.log_entry(
        category="channel",
        action_type=action,
        entity_id=group_id,
        entity_name=name,
        description=text,
        before_value={"is_custom": not claimed},
        after_value={"is_custom": claimed},
        user_initiated=True,
    )


@router.get("/capabilities")
async def get_channel_group_capabilities():
    """Which group features this Dispatcharr has, each with the reason when not.

    Read-only. ``custom_groups``: claim and release (0.33+). ``group_order``:
    saving the group order (0.35+, bead cajrr).
    """
    client = get_client()
    custom = await dispatcharr_feature_support(client, CHANNEL_GROUP_CUSTOM)
    order = await dispatcharr_feature_support(client, CHANNEL_GROUP_ORDER)
    return {"custom_groups": custom.as_dict(), "group_order": order.as_dict()}


# ---------------------------------------------------------------------------
# Group order (bead cajrr)
# ---------------------------------------------------------------------------

def _requested_group_ids(body: dict) -> list[int]:
    ids = body.get("group_ids")
    if not isinstance(ids, list) or not all(
        isinstance(gid, int) and not isinstance(gid, bool) for gid in ids
    ):
        raise HTTPException(status_code=422, detail="group_ids must be a list of channel group ids.")
    return ids


async def _send_group_order(client, group_ids: list[int], what: str) -> None:
    try:
        await client.reorder_channel_groups(group_ids)
    except Exception as e:
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[GROUPS] %s refused by Dispatcharr: %s", what, redact_exception_text(e))
            raise mapped
        logger.error("[GROUPS] %s failed: %s", what, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


async def _current_group_order(client) -> list[int]:
    try:
        return effective_group_order(await client.get_channel_groups())
    except Exception as e:
        logger.error("[GROUPS] Could not read the channel groups to order them: %s", redact_exception(e))
        mapped = upstream_http_exception(e)
        raise mapped if mapped is not None else HTTPException(status_code=500, detail="Internal server error")


@router.post("/order", dependencies=[_ADMIN_GROUP_WRITE])
async def save_channel_group_order(http_request: Request):
    """Save the channel group order to Dispatcharr (0.35+): the category order IPTV apps show.

    Body ``{"group_ids": [...]}``: the groups to place, in order. They take the
    slots they hold in the complete current order and every other group,
    hidden and empty ones included, keeps its slot; the complete list is
    always sent, never a partial or empty one. Reset is its own route.
    """
    body = await _refuse_body_fields(http_request, frozenset({"group_ids"}))
    requested = _requested_group_ids(body)
    client = get_client()
    await _require_feature(client, CHANNEL_GROUP_ORDER)
    current = await _current_group_order(client)
    try:
        new_order = merge_group_order(current, requested)
    except GroupOrderError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await _send_group_order(client, new_order, "Group order save")
    logger.info("[GROUPS] Saved the order of %s channel group(s)", len(new_order))
    row = journal.log_entry(
        category="channel",
        action_type="group_reorder",
        entity_id=None,
        entity_name="Channel group order",
        description=f"Saved the order of {len(new_order)} channel groups",
        before_value={"group_ids": current},
        after_value={"group_ids": new_order},
        user_initiated=True,
    )
    return journal_residue.respond(
        {"status": "saved", "group_ids": new_order}, [row],
        context="save channel group order", log_tag="GROUPS",
    )


@router.post("/order/reset", dependencies=[_ADMIN_GROUP_WRITE])
async def reset_channel_group_order(http_request: Request):
    """Reset the channel group order (0.35+): every group loses its rank.

    Groups then follow their lowest channel number, as before any order was
    saved. The only route that sends Dispatcharr an empty list.
    """
    await _refuse_body_fields(http_request, frozenset())
    client = get_client()
    await _require_feature(client, CHANNEL_GROUP_ORDER)
    current = await _current_group_order(client)
    await _send_group_order(client, [], "Group order reset")
    logger.info("[GROUPS] Reset the channel group order")
    row = journal.log_entry(
        category="channel",
        action_type="group_order_reset",
        entity_id=None,
        entity_name="Channel group order",
        description="Reset the channel group order; groups follow their lowest channel number",
        before_value={"group_ids": current},
        after_value={"group_ids": []},
        user_initiated=True,
    )
    return journal_residue.respond(
        {"status": "reset"}, [row], context="reset channel group order", log_tag="GROUPS",
    )


@router.post("/{group_id}/claim-custom", dependencies=[_ADMIN_GROUP_WRITE])
async def claim_custom_channel_group(group_id: int, http_request: Request):
    """Mark a group custom, so an M3U refresh never removes it (Dispatcharr 0.33+)."""
    await _refuse_body_fields(http_request, frozenset())
    client = get_client()
    await _require_feature(client, CHANNEL_GROUP_CUSTOM)
    try:
        group = await client.claim_custom_channel_group(group_id)
    except Exception as e:
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[GROUPS] Claim of group %s refused by Dispatcharr: %s", group_id, redact_exception_text(e))
            raise mapped
        logger.error("[GROUPS] Claim of group %s failed: %s", group_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    logger.info("[GROUPS] Claimed channel group %s as custom", group_id)
    group = dict(group) if isinstance(group, dict) else {"id": group_id}
    row = _custom_journal_row(group_id, group, claimed=True)
    return journal_residue.respond(group, [row], context="claim custom channel group", log_tag="GROUPS")


@router.post("/{group_id}/release-custom", dependencies=[_ADMIN_GROUP_WRITE])
async def release_custom_channel_group(group_id: int, http_request: Request):
    """Remove a group's custom mark (Dispatcharr 0.33+). Only an empty group can be released.

    A refusal answers 409 naming the channels that block it, capped, with the
    total; Dispatcharr's own refusal names none.
    """
    await _refuse_body_fields(http_request, frozenset())
    client = get_client()
    await _require_feature(client, CHANNEL_GROUP_CUSTOM)
    try:
        group = await client.unclaim_custom_channel_group(group_id)
    except Exception as e:
        if is_upstream_release_refusal(e):
            name = await read_group_name(client, group_id) or f"Group {group_id}"
            members = await blocking_channels(client, group_id)
            logger.info(
                "[GROUPS] Release of group %s refused: %s channel(s) remain",
                group_id, len(members) if members is not None else "unknown",
            )
            raise HTTPException(status_code=409, detail=release_refusal_detail(name, members))
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[GROUPS] Release of group %s refused by Dispatcharr: %s", group_id, redact_exception_text(e))
            raise mapped
        logger.error("[GROUPS] Release of group %s failed: %s", group_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    logger.info("[GROUPS] Released channel group %s from custom", group_id)
    group = dict(group) if isinstance(group, dict) else {"id": group_id}
    row = _custom_journal_row(group_id, group, claimed=False)
    return journal_residue.respond(group, [row], context="release custom channel group", log_tag="GROUPS")


# ---------------------------------------------------------------------------
# Static routes — MUST be defined before /api/channel-groups/{group_id}
# ---------------------------------------------------------------------------

def build_channel_groups_diagnostic(groups: list[dict], channels: list[dict]) -> dict:
    """Build the Channel Manager group/channel diagnostic from pre-fetched data.

    Logs the analysis at INFO under [GROUPS-DIAG] and returns a JSON-serializable
    dict. Investigates four hypotheses at once:

    1. Stale hidden_channel_groups records (IDs reassigned by a server move)
    2. Duplicate channel groups by name in Dispatcharr
    3. Channels whose channel_group_id has no match in /api/channel-groups
    4. Channels with channel_group_id null but a non-null channel_group_name
    """
    from collections import Counter, defaultdict
    from models import HiddenChannelGroup

    logger.info("[GROUPS-DIAG] === Channel groups diagnostic START ===")

    groups_by_id = {g.get("id"): g for g in groups}
    logger.info("[GROUPS-DIAG] Dispatcharr returned %s channel groups total", len(groups))

    name_counts = Counter(g.get("name") for g in groups)
    duplicate_names = {n: c for n, c in name_counts.items() if c > 1}
    if duplicate_names:
        logger.info("[GROUPS-DIAG] Duplicate group names in Dispatcharr (%s):", len(duplicate_names))
        for name, count in sorted(duplicate_names.items(), key=lambda x: -x[1]):
            ids = [g.get("id") for g in groups if g.get("name") == name]
            logger.info("[GROUPS-DIAG]   %r x%s ids=%s", name, count, ids)
    else:
        logger.info("[GROUPS-DIAG] No duplicate group names in Dispatcharr")

    with get_session() as db:
        hidden_records = db.query(HiddenChannelGroup).all()
        hidden_analysis = []
        for h in hidden_records:
            live = groups_by_id.get(h.group_id)
            if live is None:
                status = "MISSING_FROM_DISPATCHARR"
            elif live.get("name") == h.group_name:
                status = "VALID"
            else:
                status = "STALE_NAME_MISMATCH"
            hidden_analysis.append({
                "id": h.group_id,
                "stored_name": h.group_name,
                "live_name": live.get("name") if live else None,
                "status": status,
            })
    logger.info("[GROUPS-DIAG] hidden_channel_groups records: %s total", len(hidden_analysis))
    for h in hidden_analysis:
        logger.info(
            "[GROUPS-DIAG]   id=%s stored=%r live=%r status=%s",
            h["id"], h["stored_name"], h["live_name"], h["status"],
        )

    by_group_id: dict = defaultdict(list)
    null_id_with_name: list[dict] = []
    orphaned: list[dict] = []
    for ch in channels:
        gid = ch.get("channel_group_id")
        gname = ch.get("channel_group_name")
        entry = {"id": ch.get("id"), "name": ch.get("name"), "channel_number": ch.get("channel_number"), "channel_group_name": gname}
        if gid is None:
            if gname:
                null_id_with_name.append(entry)
            continue
        by_group_id[gid].append(entry)
        if gid not in groups_by_id:
            orphaned.append({**entry, "channel_group_id": gid})

    logger.info("[GROUPS-DIAG] Channels indexed by channel_group_id: %s distinct ids", len(by_group_id))
    for gid, chans in sorted(by_group_id.items(), key=lambda x: -len(x[1])):
        live_name = groups_by_id.get(gid, {}).get("name", "<NOT IN /api/channel-groups>")
        sample = [f"#{c['channel_number']} {c['name']}" for c in chans[:3]]
        logger.info("[GROUPS-DIAG]   gid=%s name=%r count=%s sample=%s", gid, live_name, len(chans), sample)

    if orphaned:
        logger.warning("[GROUPS-DIAG] %s channels reference a channel_group_id NOT in /api/channel-groups:", len(orphaned))
        for o in orphaned[:30]:
            logger.warning(
                "[GROUPS-DIAG]   channel id=%s #%s %r -> gid=%s (group_name from Dispatcharr=%r)",
                o["id"], o["channel_number"], o["name"], o["channel_group_id"], o["channel_group_name"],
            )
    else:
        logger.info("[GROUPS-DIAG] No orphaned channel_group_id references")

    if null_id_with_name:
        logger.warning(
            "[GROUPS-DIAG] %s channels have channel_group_id=null but channel_group_name is set "
            "(Dispatcharr denormalization quirk):", len(null_id_with_name),
        )
        for n in null_id_with_name[:20]:
            logger.warning(
                "[GROUPS-DIAG]   channel id=%s #%s %r group_name=%r",
                n["id"], n["channel_number"], n["name"], n["channel_group_name"],
            )

    by_group_name: dict = defaultdict(list)
    for ch in channels:
        gname = ch.get("channel_group_name")
        if gname:
            by_group_name[gname].append(ch.get("id"))
    logger.info("[GROUPS-DIAG] Channels indexed by channel_group_name: %s distinct names", len(by_group_name))

    logger.info("[GROUPS-DIAG] === Channel groups diagnostic END ===")

    return {
        "dispatcharr_group_count": len(groups),
        # The shape the rule analyzer reads for MERGE_STREAMS_NO_TARGET_CHANNELS
        # (enhancedchannelmanager-0la8g). channels_by_group_id below cannot
        # stand in for it: it only holds groups that HAVE channels, so an empty
        # target group is absent, not zero. channel_count is Dispatcharr's own
        # per-group field, the source /rules/analyze-body also uses, and not a
        # count of ``channels``: a partially fetched catalog would turn a
        # skipped page into false zeros. A missing upstream count stays None,
        # which the analyzer treats as unknown.
        "groups": [
            {
                "id": g.get("id"),
                "name": g.get("name"),
                "channel_count": (
                    g.get("channel_count")
                    if isinstance(g.get("channel_count"), int)
                    and not isinstance(g.get("channel_count"), bool)
                    else None
                ),
            }
            for g in groups
            if isinstance(g, dict)
        ],
        "duplicate_group_names": duplicate_names,
        "hidden_records": hidden_analysis,
        "channel_count": len(channels),
        "channels_by_group_id": {
            str(gid): {
                "live_name": groups_by_id.get(gid, {}).get("name"),
                "count": len(chans),
                "sample": [f"#{c['channel_number']} {c['name']}" for c in chans[:3]],
            }
            for gid, chans in by_group_id.items()
        },
        "channels_by_group_name_count": {n: len(ids) for n, ids in by_group_name.items()},
        "orphaned_channel_group_id_count": len(orphaned),
        "orphaned_sample": orphaned[:30],
        "null_id_with_name_count": len(null_id_with_name),
        "null_id_with_name_sample": null_id_with_name[:20],
    }


@router.get("/diagnostic")
async def diagnose_channel_groups():
    """Run the Channel Manager group/channel diagnostic and return JSON.

    Also called by the debug bundle generator to write channel_groups_diagnostic.json.
    """
    client = get_client()
    try:
        groups = await client.get_channel_groups() or []

        channels: list[dict] = []
        page = 1
        while True:
            result = await client.get_channels(page=page, page_size=500)
            page_channels = result.get("results", [])
            channels.extend(page_channels)
            if not result.get("next") or len(page_channels) < 500:
                break
            page += 1
            if page > 50:
                logger.warning("[GROUPS-DIAG] Pagination safety stop at page 50")
                break

        return build_channel_groups_diagnostic(groups, channels)
    except Exception as e:
        logger.error("[GROUPS-DIAG] Diagnostic failed: %s", redact_exception(e))
        # Fixed text only: the exception can quote a provider URL or a
        # credential (enhancedchannelmanager-f88y3.21). The chain is logged above.
        raise HTTPException(
            status_code=500, detail="Diagnostic failed: %s" % exception_type_text(e)
        )


@router.get("/hidden")
async def get_hidden_channel_groups():
    """Get list of all hidden channel groups."""
    logger.debug("[GROUPS] GET /channel-groups/hidden")
    try:
        from models import HiddenChannelGroup

        with get_session() as db:
            hidden_groups = db.query(HiddenChannelGroup).all()
            return [g.to_dict() for g in hidden_groups]
    except Exception as e:
        logger.error("[GROUPS] Failed to get hidden channel groups: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/orphaned")
async def get_orphaned_channel_groups():
    """Find channel groups that are truly orphaned.

    A group is considered orphaned if it has no streams AND no channels.
    M3U groups contain streams, manual groups contain channels.
    """
    logger.debug("[GROUPS-ORPHAN] GET /channel-groups/orphaned")
    client = get_client()
    start = time.time()
    try:
        # Get all channel groups from Dispatcharr
        all_groups = await client.get_channel_groups()

        # Get M3U group settings to see which M3U accounts groups were associated with
        m3u_group_settings = await client.get_all_m3u_group_settings()

        # Get all streams (paginated) to check which groups have streams
        streams = []
        page = 1
        while True:
            result = await client.get_streams(page=page, page_size=500)
            page_streams = result.get("results", [])
            streams.extend(page_streams)

            # Check if there are more pages
            if len(page_streams) < 500:
                break
            page += 1

        # Get all channels (paginated) to check which groups have channels
        channels = []
        page = 1
        while True:
            result = await client.get_channels(page=page, page_size=500)
            page_channels = result.get("results", [])
            channels.extend(page_channels)

            # Check if there are more pages
            if len(page_channels) < 500:
                break
            page += 1

        # Build map of group_id -> stream count (streams use group ID, not name)
        group_stream_count = {}
        for stream in streams:
            group_id = stream.get("channel_group")
            if group_id:
                group_stream_count[group_id] = group_stream_count.get(group_id, 0) + 1

        # Build map of group_id -> channel count
        group_channel_count = {}
        for channel in channels:
            group_id = channel.get("channel_group_id")
            if group_id:
                group_channel_count[group_id] = group_channel_count.get(group_id, 0) + 1

        # Build a set of group IDs that are targets of group_override from auto_channel_sync M3U groups
        # These groups may be empty now but will be populated by Auto Channel Sync
        group_override_targets = set()
        for group_id, m3u_info in m3u_group_settings.items():
            if m3u_info.get("auto_channel_sync"):
                custom_props = m3u_info.get("custom_properties", {})
                if custom_props and isinstance(custom_props, dict):
                    group_override = custom_props.get("group_override")
                    if group_override:
                        group_override_targets.add(group_override)

        logger.debug("[GROUPS-ORPHAN] Total streams fetched: %s", len(streams))
        logger.debug("[GROUPS-ORPHAN] Total channels fetched: %s", len(channels))
        logger.debug("[GROUPS-ORPHAN] Groups with streams: %s", len(group_stream_count))
        logger.debug("[GROUPS-ORPHAN] Groups with channels: %s", len(group_channel_count))
        logger.debug("[GROUPS-ORPHAN] Groups that are group_override targets: %s", len(group_override_targets))

        # Find orphaned groups
        # A group is orphaned if it has no streams AND no channels AND is NOT in any M3U account
        # AND is NOT a target of group_override from an auto_channel_sync M3U group
        orphaned_groups = []
        for group in all_groups:
            group_id = group["id"]
            group_name = group["name"]

            stream_count = group_stream_count.get(group_id, 0)
            channel_count = group_channel_count.get(group_id, 0)

            # Check if this group is associated with any M3U account
            m3u_info = m3u_group_settings.get(group_id)

            # Check if this group is a target of group_override (will be populated by Auto Channel Sync)
            is_override_target = group_id in group_override_targets

            # Only consider it orphaned if:
            # 1. It has no streams AND no channels
            # 2. AND it's not in any M3U account (truly orphaned from deleted M3U)
            # 3. AND it's not a target of group_override from an auto_channel_sync M3U group
            if stream_count == 0 and channel_count == 0 and m3u_info is None and not is_override_target:
                # Group is truly orphaned - not in any M3U and has no content
                orphaned_groups.append({
                    "id": group_id,
                    "name": group_name,
                    "reason": "No streams, channels, or M3U association",
                })

        # Sort by name for consistent display
        orphaned_groups.sort(key=lambda g: g["name"].lower())

        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[GROUPS-ORPHAN] Found %s orphaned channel groups out of %s total in %.1fms", len(orphaned_groups), len(all_groups), elapsed_ms)
        return {
            "orphaned_groups": orphaned_groups,
            "total_groups": len(all_groups),
            "groups_with_content": len(set(list(group_stream_count.keys()) + list(str(gid) for gid in group_channel_count.keys()))),
        }
    except Exception as e:
        logger.error(
            "[GROUPS-ORPHAN] Failed to find orphaned channel groups: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/orphaned", dependencies=[_ADMIN_GROUP_WRITE])
async def delete_orphaned_channel_groups(request: DeleteOrphanedGroupsRequest | None = Body(None)):
    """Delete channel groups that are truly orphaned.

    A group is deleted if it has no streams AND no channels.
    M3U groups contain streams, manual groups contain channels.

    Args:
        request: Optional request body with group_ids list. If None or empty, all orphaned groups are deleted.
    """
    logger.debug("[GROUPS-ORPHAN] Request received: %s", request)
    logger.debug("[GROUPS-ORPHAN] Request type: %s", type(request))

    client = get_client()
    group_ids = request.group_ids if request else None
    logger.debug("[GROUPS-ORPHAN] Extracted group_ids: %s", group_ids)

    try:
        # Use the same logic as GET to find orphaned groups
        logger.debug("[GROUPS-ORPHAN] Fetching all channel groups...")
        all_groups = await client.get_channel_groups()
        logger.debug("[GROUPS-ORPHAN] Found %s total channel groups", len(all_groups))

        # Get M3U group settings to see which groups are still in M3U accounts
        m3u_group_settings = await client.get_all_m3u_group_settings()

        # Get all streams (paginated)
        streams = []
        page = 1
        while True:
            result = await client.get_streams(page=page, page_size=500)
            page_streams = result.get("results", [])
            streams.extend(page_streams)

            # Check if there are more pages
            if len(page_streams) < 500:
                break
            page += 1

        # Get all channels (paginated)
        channels = []
        page = 1
        while True:
            result = await client.get_channels(page=page, page_size=500)
            page_channels = result.get("results", [])
            channels.extend(page_channels)

            # Check if there are more pages
            if len(page_channels) < 500:
                break
            page += 1

        # Build map of group_id -> stream count (streams use group ID, not name)
        group_stream_count = {}
        for stream in streams:
            group_id = stream.get("channel_group")
            if group_id:
                group_stream_count[group_id] = group_stream_count.get(group_id, 0) + 1

        # Build map of group_id -> channel count
        group_channel_count = {}
        for channel in channels:
            group_id = channel.get("channel_group_id")
            if group_id:
                group_channel_count[group_id] = group_channel_count.get(group_id, 0) + 1

        # Build a set of group IDs that are targets of group_override from auto_channel_sync M3U groups
        # These groups may be empty now but will be populated by Auto Channel Sync
        group_override_targets = set()
        for group_id, m3u_info in m3u_group_settings.items():
            if m3u_info.get("auto_channel_sync"):
                custom_props = m3u_info.get("custom_properties", {})
                if custom_props and isinstance(custom_props, dict):
                    group_override = custom_props.get("group_override")
                    if group_override:
                        group_override_targets.add(group_override)

        # Find orphaned groups
        # A group is orphaned if it has no streams AND no channels AND is NOT in any M3U account
        # AND is NOT a target of group_override from an auto_channel_sync M3U group
        logger.debug("[GROUPS-ORPHAN] Identifying orphaned groups...")
        orphaned_groups = []
        for group in all_groups:
            group_id = group["id"]
            group_name = group["name"]

            stream_count = group_stream_count.get(group_id, 0)
            channel_count = group_channel_count.get(group_id, 0)

            # Check if this group is associated with any M3U account
            m3u_info = m3u_group_settings.get(group_id)

            # Check if this group is a target of group_override (will be populated by Auto Channel Sync)
            is_override_target = group_id in group_override_targets

            # Only consider it orphaned if:
            # 1. It has no streams AND no channels
            # 2. AND it's not in any M3U account (truly orphaned from deleted M3U)
            # 3. AND it's not a target of group_override from an auto_channel_sync M3U group
            if stream_count == 0 and channel_count == 0 and m3u_info is None and not is_override_target:
                # Group is truly orphaned - not in any M3U and has no content
                orphaned_groups.append({
                    "id": group_id,
                    "name": group_name,
                    "reason": "No streams, channels, or M3U association",
                })
                logger.debug("[GROUPS-ORPHAN] Group %s (%s) is orphaned: streams=%s, channels=%s, m3u=%s, override_target=%s", group_id, group_name, stream_count, channel_count, m3u_info is not None, is_override_target)

        logger.debug("[GROUPS-ORPHAN] Found %s orphaned groups", len(orphaned_groups))

        if not orphaned_groups:
            logger.debug("[GROUPS-ORPHAN] No orphaned groups found, returning early")
            return {
                "status": "ok",
                "message": "No orphaned channel groups found",
                "deleted_groups": [],
                "failed_groups": [],
            }

        # Filter to only the specified group IDs if provided
        groups_to_delete = orphaned_groups
        if group_ids is not None:
            logger.debug("[GROUPS-ORPHAN] Filtering to specified group IDs: %s", group_ids)
            groups_to_delete = [g for g in orphaned_groups if g["id"] in group_ids]
            logger.debug("[GROUPS-ORPHAN] After filtering: %s groups to delete", len(groups_to_delete))
            if not groups_to_delete:
                logger.debug("[GROUPS-ORPHAN] No matching groups to delete, returning early")
                return {
                    "status": "ok",
                    "message": "No matching orphaned groups to delete",
                    "deleted_groups": [],
                    "failed_groups": [],
                }

        # Delete each orphaned group
        logger.debug("[GROUPS-ORPHAN] Deleting %s orphaned groups...", len(groups_to_delete))
        deleted_groups = []
        failed_groups = []
        for orphan in groups_to_delete:
            group_id = orphan["id"]
            group_name = orphan["name"]
            try:
                logger.debug("[GROUPS-ORPHAN] Attempting to delete group %s (%s)...", group_id, group_name)
                await client.delete_channel_group(group_id)
                deleted_groups.append({"id": group_id, "name": group_name, "reason": orphan["reason"]})
                logger.info("[GROUPS-ORPHAN] Successfully deleted orphaned channel group: %s (%s) - %s", group_id, group_name, orphan['reason'])
            except Exception as group_err:
                # Journaled below and returned: fixed, scrubbed prose naming the
                # group and any known Dispatcharr refusal, such as 0.33+'s
                # M3U-association 400 (beads f88y3.14, iu79c).
                failed_groups.append({
                    "id": group_id, "name": group_name,
                    "error": group_delete_failure_detail(
                        group_err, group_id, group_name=group_name,
                    ),
                })
                logger.error(
                    "[GROUPS-ORPHAN] Failed to delete orphaned channel group %s (%s): %s",
                    group_id, group_name, redact_exception(group_err),
                )

        # Log to journal
        journaled: list = []
        if deleted_groups:
            journaled.append(journal.log_entry(
                category="channel",
                action_type="cleanup",
                entity_id=None,
                entity_name="Orphaned Groups Cleanup",
                description=f"Deleted {len(deleted_groups)} orphaned channel groups",
                after_value={
                    "deleted_groups": deleted_groups,
                    "failed_groups": failed_groups,
                },
            ))

        # Same journalRowsUnwritten contract as this router's single-group
        # delete (bead ftidn); the no-op exits above owe no row.
        return journal_residue.respond({
            "status": "ok",
            "message": f"Deleted {len(deleted_groups)} orphaned channel groups",
            "deleted_groups": deleted_groups,
            "failed_groups": failed_groups,
        }, journaled, context="delete orphaned channel groups", log_tag="GROUPS-ORPHAN")
    except Exception as e:
        logger.error(
            "[GROUPS-ORPHAN] Failed to delete orphaned channel groups: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/auto-created")
async def get_groups_with_auto_created_channels():
    """Find channel groups that contain auto_created channels.

    Returns groups with at least one channel that has auto_created=True.
    """
    logger.debug("[GROUPS] GET /channel-groups/auto-created")
    client = get_client()
    start = time.time()
    try:
        # Get all channel groups
        all_groups = await client.get_channel_groups()
        group_map = {g["id"]: g for g in all_groups}

        # Fetch all channels (paginated) and find auto_created ones
        auto_created_by_group: dict[int, list[dict]] = {}
        page = 1
        total_auto_created = 0

        while True:
            result = await client.get_channels(page=page, page_size=500)
            page_channels = result.get("results", [])

            for channel in page_channels:
                if channel.get("auto_created"):
                    total_auto_created += 1
                    group_id = channel.get("channel_group_id")
                    if group_id is not None:
                        if group_id not in auto_created_by_group:
                            auto_created_by_group[group_id] = []
                        auto_created_by_group[group_id].append({
                            "id": channel.get("id"),
                            "name": channel.get("name"),
                            "channel_number": channel.get("channel_number"),
                            "auto_created_by": channel.get("auto_created_by"),
                            "auto_created_by_name": channel.get("auto_created_by_name"),
                        })

            if not result.get("next"):
                break
            page += 1
            if page > 50:  # Safety limit
                break

        # Build result with group info
        groups_with_auto_created = []
        for group_id, channels in auto_created_by_group.items():
            group_info = group_map.get(group_id, {})
            groups_with_auto_created.append({
                "id": group_id,
                "name": group_info.get("name", f"Unknown Group {group_id}"),
                # Total membership of the group, straight from the Dispatcharr
                # group object (same ``channel_count`` field that the plain
                # /channel-groups list surfaces). This is NOT the auto-created
                # subset — a group can have 170 channels of which only 12 were
                # auto-created (bd-0hjrk.3).
                "channel_count": group_info.get("channel_count", 0),
                "auto_created_count": len(channels),
                "sample_channels": channels[:5],  # First 5 as samples
            })

        # Sort by name
        groups_with_auto_created.sort(key=lambda g: g["name"].lower())

        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[GROUPS] Found %s groups with %s total auto_created channels in %.1fms", len(groups_with_auto_created), total_auto_created, elapsed_ms)
        return {
            "groups": groups_with_auto_created,
            "total_auto_created_channels": total_auto_created,
        }
    except Exception as e:
        logger.error(
            "[GROUPS] Failed to find groups with auto_created channels: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/with-streams")
async def get_channel_groups_with_streams():
    """Get all channel groups that have channels with streams.

    Returns groups that have at least one channel containing at least one stream.
    These are the groups that can be probed.
    """
    logger.debug("[GROUPS] GET /channel-groups/with-streams")
    client = get_client()
    start = time.time()
    try:
        # Get all channel groups first
        all_groups = await client.get_channel_groups()
        logger.debug("[GROUPS] Found %s total channel groups", len(all_groups))

        # Build a map of group_id -> group info for easy lookup
        group_map = {g["id"]: g for g in all_groups}

        # Track which groups have channels with streams
        groups_with_streams_ids = set()

        # Fetch all channels and check which groups have channels with streams
        page = 1
        total_channels = 0
        channels_with_streams = 0
        channels_without_streams = 0
        auto_created_count = 0
        sample_channel_groups = []  # Track first 5 for debugging
        sample_channels_no_streams = []  # Track channels without streams
        channels_by_group_id: dict = {}  # Track channel count per group for debugging
        sample_auto_created = []  # Track auto-created channels for debugging

        while True:
            result = await client.get_channels(page=page, page_size=500)
            page_channels = result.get("results", [])
            total_channels += len(page_channels)

            for channel in page_channels:
                channel_group_id = channel.get("channel_group_id")
                channel_number = channel.get("channel_number")
                channel_name = channel.get("name")
                is_auto_created = channel.get("auto_created", False)

                # Track auto-created channels
                if is_auto_created:
                    auto_created_count += 1
                    if len(sample_auto_created) < 10:
                        group_name = group_map.get(channel_group_id, {}).get("name", "Unknown")
                        sample_auto_created.append({
                            "channel_id": channel.get("id"),
                            "channel_name": channel_name,
                            "channel_number": channel_number,
                            "channel_group_id": channel_group_id,
                            "group_name": group_name,
                            "auto_created_by": channel.get("auto_created_by"),
                            "auto_created_by_name": channel.get("auto_created_by_name")
                        })

                # Track channels per group
                if channel_group_id is not None:
                    if channel_group_id not in channels_by_group_id:
                        channels_by_group_id[channel_group_id] = {"count": 0, "with_streams": 0, "samples": []}
                    channels_by_group_id[channel_group_id]["count"] += 1
                    if len(channels_by_group_id[channel_group_id]["samples"]) < 3:
                        channels_by_group_id[channel_group_id]["samples"].append(f"#{channel_number} {channel_name}")

                # Check if channel has any streams
                stream_ids = channel.get("streams", [])
                if stream_ids:  # Has at least one stream
                    channels_with_streams += 1
                    if channel_group_id is not None:
                        channels_by_group_id[channel_group_id]["with_streams"] += 1

                    # Collect samples for debugging - dump first channel completely
                    if len(sample_channel_groups) == 0:
                        logger.debug("[GROUPS] First channel with streams (FULL DATA): %s", channel)

                    if len(sample_channel_groups) < 5:
                        sample_channel_groups.append({
                            "channel_id": channel.get("id"),
                            "channel_name": channel_name,
                            "channel_number": channel_number,
                            "channel_group_id": channel_group_id,
                            "channel_group_type": type(channel_group_id).__name__,
                            "stream_count": len(stream_ids)
                        })

                    # IMPORTANT: Check for not None instead of truthy to handle group ID 0
                    if channel_group_id is not None:
                        groups_with_streams_ids.add(channel_group_id)
                else:
                    # Track channels WITHOUT streams for debugging
                    channels_without_streams += 1
                    if len(sample_channels_no_streams) < 10:
                        sample_channels_no_streams.append({
                            "channel_id": channel.get("id"),
                            "channel_name": channel_name,
                            "channel_number": channel_number,
                            "channel_group_id": channel_group_id,
                            "streams_field": stream_ids,
                            "streams_field_type": type(stream_ids).__name__
                        })

            if not result.get("next"):
                break
            page += 1
            if page > 50:  # Safety limit
                break

        # Log samples for debugging
        if sample_channel_groups:
            logger.debug("[GROUPS] Sample channels with streams (first 5): %s", sample_channel_groups)

        # Log channels without streams
        if sample_channels_no_streams:
            logger.warning("[GROUPS] Found %s channels WITHOUT streams. Samples: %s", channels_without_streams, sample_channels_no_streams)

        # Log auto-created channels summary
        logger.debug("[GROUPS] Auto-created channels: %s out of %s total", auto_created_count, total_channels)
        if sample_auto_created:
            logger.debug("[GROUPS] Sample auto-created channels: %s", sample_auto_created)

        # Log groups that have channels but NO streams
        groups_with_channels_no_streams = []
        for gid, data in channels_by_group_id.items():
            if data["with_streams"] == 0 and data["count"] > 0:
                group_name = group_map.get(gid, {}).get("name", "Unknown")
                groups_with_channels_no_streams.append({
                    "group_id": gid,
                    "group_name": group_name,
                    "channel_count": data["count"],
                    "samples": data["samples"]
                })

        if groups_with_channels_no_streams:
            logger.warning("[GROUPS] Groups with channels but NO streams (%s): %s", len(groups_with_channels_no_streams), groups_with_channels_no_streams[:20])

        logger.debug("[GROUPS] Scanned %s channels, found %s with streams", total_channels, channels_with_streams)
        logger.debug("[GROUPS] Found %s groups with channels containing streams", len(groups_with_streams_ids))
        logger.debug("[GROUPS] Group IDs found: %s", sorted(list(groups_with_streams_ids)))

        # Log group names for groups with streams
        groups_with_streams_names = []
        for gid in sorted(groups_with_streams_ids):
            group_name = group_map.get(gid, {}).get("name", "Unknown")
            groups_with_streams_names.append(f"{gid}:{group_name}")
        logger.debug("[GROUPS] Groups with streams (id:name): %s", groups_with_streams_names)

        # Log any groups named "Entertainment" specifically
        entertainment_groups = [g for g in all_groups if "entertainment" in g.get("name", "").lower()]
        logger.debug("[GROUPS] Groups containing 'Entertainment' in name: %s", entertainment_groups)
        logger.debug("[GROUPS] Group IDs in group_map: %s", sorted(list(group_map.keys())))

        # Build the result list
        groups_with_streams = []
        not_in_map = []
        for group_id in groups_with_streams_ids:
            if group_id in group_map:
                group = group_map[group_id]
                groups_with_streams.append({
                    "id": group["id"],
                    "name": group["name"]
                })
            else:
                not_in_map.append(group_id)

        if not_in_map:
            logger.warning("[GROUPS] Found %s group IDs in channels but not in group_map: %s", len(not_in_map), not_in_map)

        # Sort by name for consistent display
        groups_with_streams.sort(key=lambda g: g["name"].lower())

        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[GROUPS] Returning %s groups with streams in %.1fms", len(groups_with_streams), elapsed_ms)
        return {
            "groups": groups_with_streams,
            "total_groups": len(all_groups)
        }
    except Exception as e:
        logger.error(
            "[GROUPS] Failed to get channel groups with streams: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Parameterized routes — must come after all static routes
# ---------------------------------------------------------------------------

def _delete_failure_status(error: Exception) -> int:
    """The status a failed group delete answers with.

    An actionable upstream 4xx stays a 4xx (bd-1wq7z.22); anything else is a
    500. Split out from the message so the two cannot drift.
    """
    mapped = upstream_http_exception(error)
    return mapped.status_code if mapped is not None else 500


def _delete_failure_detail(
    error: Exception, channels_moved: int, channels_deleted: int = 0,
) -> str:
    """What the operator is told when a group delete fails.

    Names the reparent that already LANDED, when one did. A group delete moves
    the group's channels out first, and those moves are not undone by the
    delete failing — the operator sent one action and half of it happened. A
    bare "cannot delete group" leaves them to discover that themselves, and to
    retry against a membership that has already changed (bead
    ``enhancedchannelmanager-jd3kn``, designed with ``…-1e4at``).

    Only an upstream 4xx's own text is relayed; anything else answers with a
    fixed string, so a server fault cannot put a stack trace on the wire
    (CodeQL ``py/stack-trace-exposure``).
    """
    mapped = upstream_http_exception(error)
    detail = mapped.detail if mapped is not None else "Internal server error"
    if channels_deleted:
        # ``delete_channels=true`` (bead hjtln.11). A deletion cannot be undone,
        # so the advisory says so rather than "stay moved".
        moved_too = (
            f" and {channels_moved} had been moved to '{UNGROUPED_TARGET_GROUP_NAME}'"
            if channels_moved else ""
        )
        return (
            f"{detail} — the group still exists, but {channels_deleted} of its "
            f"channel(s) had already been deleted{moved_too} before the group "
            f"delete failed. The deletions are permanent. Check the Journal for "
            f"which ones before retrying."
        )
    if not channels_moved:
        return detail
    return (
        f"{detail} — the group still exists, but {channels_moved} of its "
        f"channel(s) had already been moved to "
        f"'{UNGROUPED_TARGET_GROUP_NAME}' before the delete failed and they "
        f"stay moved. Check the Journal for which ones before retrying."
    )


@router.delete("/{group_id}", dependencies=[_ADMIN_GROUP_WRITE])
async def delete_channel_group(
    group_id: int,
    delete_channels: bool = False,
):
    """Delete a channel group (hides M3U-synced groups instead).

    ``delete_channels=true`` deletes the group's channels instead of moving
    them to the fallback group, and does so ONLY on the path that goes on to
    delete the group (bead ``enhancedchannelmanager-hjtln.11``). The
    association guard runs first; when it hides the group, no channel is
    touched and the answer says so. A caller that deleted the channels itself
    and then asked for the group delete lost them whenever the group was only
    hidden, which is why the route owns the whole operation. The whole route is
    admin-only (bead vrjwg), so the channel delete is never a way around the
    gate on ``DELETE /api/channels/{id}``. The answer carries
    ``channels_deleted`` alongside ``channels_moved``.

    Answers with ``{status, channels_moved, journalRowsUnwritten}``: the last is
    the number of this request's journal rows that could NOT be written, always
    present so a caller checks the number rather than probing for a key. It is
    the same advisory the bulk-commit envelope and ``PATCH /api/channels/{id}``
    carry, and it rides on the ``200`` for the same reason — the delete LANDED,
    and reporting a failure to a caller whose change already applied is what
    makes an integrator retry it.

    JOURNAL DISCIPLINE, matching the bulk-commit path (bead
    ``enhancedchannelmanager-jd3kn``). This route used to write no row at all —
    not for the channels it reparents, not for the deletion — while the Edit
    Mode bulk commit wrote both under one batch id. The same operator-visible
    action left a full trail through one route and silence through the other,
    and the silent one is the route the MCP ``delete_channel_group`` tool and
    any direct API client take. Each move is recorded as it LANDS rather than
    summarised after the delete succeeds, because the moves are N independent
    writes and any of them can be the last: a move that landed is a fact
    whatever fails next, including a delete that Dispatcharr rejects and a
    request that ends as a 4xx.
    """
    logger.debug("[GROUPS] DELETE /channel-groups/%s", group_id)
    client = get_client()
    try:
        start = time.time()
        hidden = await hide_associated_group(client, group_id)
        if hidden is not None:
            elapsed_ms = (time.time() - start) * 1000
            logger.debug("[GROUPS] Hid channel group %s in %.1fms", group_id, elapsed_ms)
            # Name the association that blocked the delete. Any association
            # hides, whatever its sync flag, so the answer must not call it
            # "sync settings" (bead enhancedchannelmanager-3ot61).
            message = hidden.reason
            if delete_channels:
                # The guard ran before any channel write, so nothing was
                # deleted; the caller asked for deletions and must hear why
                # they did not happen (bead hjtln.11).
                message += (
                    " Its channels were not deleted: ECM deletes a group's "
                    "channels only when it deletes the group itself."
                )
            return {
                "status": "hidden",
                "message": message,
                "m3u_account_id": hidden.m3u_account_id,
                "m3u_account_name": hidden.m3u_account_name,
                "auto_channel_sync": hidden.auto_channel_sync,
                "channels_deleted": 0,
            }
        else:
            # No M3U sync, safe to delete — once the group is EMPTY. Dispatcharr
            # refuses to delete a group that still has channels, and refuses a
            # null channel_group_id, so the members have to be moved to a real
            # group first. This is the same helper, and therefore the same
            # semantics, as the Edit Mode bulk commit (bead
            # enhancedchannelmanager-auocn, sharing …-ayfn9's fix): both paths
            # reach one confirm dialog that promises the move, so one
            # implementation keeps that promise.
            #
            # One id over the whole action, as the bulk run uses its own, so the
            # moves and the delete read as one thing in the Journal instead of
            # three rows an operator has to correlate by timestamp.
            batch_id = str(uuid.uuid4())[:8]
            pending_rows: list[dict] = []
            # Journal rows name the group, never its ID number (ly1ns); read
            # before the delete, while the group still exists.
            group_name = await read_group_name(client, group_id)
            group_text = name_phrase(
                {"name": group_name} if group_name else None, "channel group"
            )

            def journal_moved_channel(
                channel_id: int, channel_name: str, target_group: dict,
            ) -> None:
                """Queue a row the moment a channel's PATCH returns.

                Called by ``reparent_group_channels`` per channel. Queued HERE
                rather than after the delete succeeds because the move is
                already true by the time this runs, and the delete is a
                separate write that may never happen.
                """
                target_name = target_group.get("name") or UNGROUPED_TARGET_GROUP_NAME
                pending_rows.append({
                    "category": "channel",
                    "action_type": "update",
                    "entity_id": channel_id,
                    "entity_name": channel_name,
                    "description": (
                        f"Moved channel '{channel_name}' to '{target_name}' "
                        f"before {group_text} was deleted"
                    ),
                    "before_value": {"channel_group_id": group_id},
                    "after_value": {"channel_group_id": target_group.get("id")},
                    "batch_id": batch_id,
                })

            def flush_rows() -> int:
                """Write what is queued and return how many could not be written.

                Idempotent by construction — the queue is emptied before the
                write, so the ``finally`` below cannot write a row the success
                path has already written.
                """
                if not pending_rows:
                    return 0
                draining = list(pending_rows)
                pending_rows.clear()
                return write_journal_rows(
                    draining, batch_id=batch_id, log_tag="GROUPS",
                )

            deleted = 0

            def journal_deleted_channel(
                channel_id: int, channel_name: str, channel_number,
            ) -> None:
                """Queue a row the moment a channel's DELETE returns (hjtln.11).

                The channel is gone upstream, so this row is the only record of
                what it was, and it must survive a later failure.
                """
                nonlocal deleted
                deleted += 1
                pending_rows.append({
                    "category": "channel",
                    "action_type": "delete",
                    "entity_id": channel_id,
                    "entity_name": channel_name,
                    "description": (
                        f"Deleted channel '{channel_name}' with {group_text}"
                    ),
                    "before_value": {
                        "name": channel_name,
                        "channel_number": channel_number,
                        "channel_group_id": group_id,
                    },
                    "batch_id": batch_id,
                })

            try:
                if delete_channels:
                    try:
                        await delete_group_channels(
                            client, group_id, on_channel_deleted=journal_deleted_channel,
                        )
                    except Exception as channel_err:
                        logger.error(
                            "[GROUPS] Deleting the channels of group %s FAILED "
                            "after %s had been deleted; the group was not "
                            "deleted: %s",
                            group_id, deleted, redact_exception_text(channel_err),
                        )
                        raise HTTPException(
                            status_code=_delete_failure_status(channel_err),
                            detail=_delete_failure_detail(channel_err, 0, deleted),
                        ) from channel_err
                try:
                    moved = await reparent_group_channels(
                        client, group_id, on_channel_moved=journal_moved_channel,
                    )
                except UngroupedTargetUnavailable as reparent_err:
                    # The operator can act on this, and the reason is the whole
                    # value of the answer, so it must not become an opaque 500.
                    # Raised BEFORE any move. Channels deleted by
                    # ``delete_channels`` before it are reported with it.
                    logger.warning(
                        "[GROUPS] Refusing to delete channel group %s: %s",
                        group_id, redact_exception_text(reparent_err),
                    )
                    detail = str(reparent_err)
                    if deleted:
                        detail += (
                            f" The group still exists, but {deleted} of its "
                            "channel(s) had already been deleted. The deletions "
                            "are permanent. Check the Journal for which ones."
                        )
                    raise HTTPException(status_code=400, detail=detail)

                try:
                    await client.delete_channel_group(group_id)
                except Exception as delete_err:
                    # The moves LANDED and the group is still there. Reporting
                    # only "cannot delete" sends the operator back to a group
                    # whose membership has already silently changed under them —
                    # the same defect the bulk envelope's
                    # `operationsPartiallyApplied` names on its own path.
                    #
                    # Logged as well as returned, because a genuine server fault
                    # answers 500 and `main.sanitized_http_exception_handler`
                    # replaces the detail of every 500 to keep internals off the
                    # wire. On that exit the log is the only place the advisory
                    # can go, and it must still go somewhere a human will see it.
                    if moved:
                        logger.error(
                            "[GROUPS] Delete of channel group %s FAILED after "
                            "%s of its channel(s) had already been moved to "
                            "'%s'; they stay moved and the group still exists: %s",
                            group_id, moved, UNGROUPED_TARGET_GROUP_NAME,
                            redact_exception_text(delete_err),
                        )
                    else:
                        logger.warning(
                            "[GROUPS] Delete of channel group %s failed: %s",
                            group_id, redact_exception_text(delete_err),
                        )
                    raise HTTPException(
                        status_code=_delete_failure_status(delete_err),
                        detail=_delete_failure_detail(delete_err, moved, deleted),
                    ) from delete_err

                pending_rows.append({
                    "category": "channel",
                    "action_type": "group_delete",
                    "entity_id": group_id,
                    "entity_name": group_name or UNREAD_GROUP,
                    "description": (
                        f"Deleted {group_text}"
                        + (f" (deleted {deleted} channel(s))" if deleted else "")
                        + (
                            f" (moved {moved} channel(s) to "
                            f"'{UNGROUPED_TARGET_GROUP_NAME}')" if moved else ""
                        )
                    ),
                    "before_value": {
                        "group_id": group_id,
                        "channels_moved": moved,
                        "channels_deleted": deleted,
                    },
                    "batch_id": batch_id,
                })

                elapsed_ms = (time.time() - start) * 1000
                logger.debug("[GROUPS] Deleted channel group %s via API in %.1fms", group_id, elapsed_ms)
                logger.info(
                    "[GROUPS] Deleted channel group id=%s (deleted %s channel(s), "
                    "moved %s channel(s) to '%s')",
                    group_id, deleted, moved, UNGROUPED_TARGET_GROUP_NAME,
                )
                return {
                    "status": "deleted",
                    "channels_moved": moved,
                    "channels_deleted": deleted,
                    "journalRowsUnwritten": flush_rows(),
                }
            finally:
                # Every other exit: a reparent that raised partway, a delete
                # Dispatcharr rejected, a cancellation. Whatever moved, moved.
                # `flush_rows` has already emptied the queue on the success
                # path, so this writes only what that path never reached.
                unwritten = flush_rows()
                if unwritten:
                    logger.error(
                        "[GROUPS] %s journal row(s) for channel group %s could "
                        "not be written and this request is not returning a "
                        "body to carry the count; the rows are logged above",
                        unwritten, group_id,
                    )
    except HTTPException:
        raise
    except Exception as e:
        # Surface actionable Dispatcharr 4xx (e.g. group still has channels /
        # protected) instead of masking it as a generic 500 (bd-1wq7z.22).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[GROUPS] Delete channel group %s rejected by Dispatcharr: %s", group_id, redact_exception_text(e))
            raise mapped
        logger.error(
            "[GROUPS] Failed to delete/hide channel group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/{group_id}/restore", dependencies=[_ADMIN_GROUP_WRITE])
async def restore_channel_group(group_id: int):
    """Restore a hidden channel group back to the visible list."""
    logger.debug("[GROUPS] POST /channel-groups/%s/restore", group_id)
    try:
        from models import HiddenChannelGroup

        with get_session() as db:
            hidden_group = db.query(HiddenChannelGroup).filter_by(group_id=group_id).first()
            if hidden_group:
                db.delete(hidden_group)
                db.commit()
                logger.info("[GROUPS] Restored channel group id=%s name=%s", group_id, hidden_group.group_name)
                return {"status": "restored", "message": f"Group '{hidden_group.group_name}' restored"}
            else:
                raise HTTPException(status_code=404, detail="Group not found in hidden list")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[GROUPS] Failed to restore channel group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")
