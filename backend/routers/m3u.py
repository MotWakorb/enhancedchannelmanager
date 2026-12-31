"""
M3U router — M3U account CRUD, upload, refresh, filters, profiles,
group settings, and server groups.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import asyncio
import logging
import re
import time
from typing import Optional
from urllib.parse import urlencode

import httpx  # ssrf-ok: provider fetches go through security.stream_outbound.stream_request
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from auth import RequireAdminIfEnabled, ResolveIsHumanAdminIfEnabled
from auth.dependencies import require_admin_for
import upload_intake
from cache import get_cache
from config import (
    CONFIG_DIR,
    MCPApiKeyStorageError,
    get_settings,
    save_settings,
    validate_url_scheme,
)
from channel_group_delete import group_delete_failure_detail, read_group_name
from dispatcharr_client import get_client, upstream_http_exception
from dispatcharr_feature_gates import (
    M3U_ACCOUNT_HASH_KEY,
    M3U_AUTO_CREATED_CHANNELS_COUNT,
    M3U_REFRESH_ACCOUNT_INFO,
    dispatcharr_feature_support,
)
from log_utils import (
    journal_url_origin,
    redact_exception,
    redact_exception_text,
    redact_log_diagnostic,
)
from m3u_locked_account import is_locked_m3u_account
from operator_names import name_phrase
from security.ssrf import SSRFError, outbound_source_refusal_message
from security.stream_outbound import stream_request
from services.bounded_body import (
    BodyDecodeError,
    BodyTooLargeError,
    FetchDeadlineError,
    deadline_text,
    fetch_deadline,
    fetch_deadline_seconds,
    read_bounded,
)
from services.m3u_account_info import (
    EXPIRY_WARNING_DAYS,
    account_info_rows,
    is_xc_account,
    profile_account_info,
    utc_now,
)
from services.m3u_hash_key import (
    HASH_KEY_FIELD_ORDER,
    REHASH_EFFECT,
    HashKeyError,
    describe as describe_hash_key,
    global_default_from_core_settings,
    requested_hash_key,
    same_hash_key,
    stored_hash_key,
)
from services.m3u_account_read import (
    is_password_placeholder,
    m3u_account_read_shape,
    m3u_profile_read_shape,
    m3u_profiles_read_shape,
    server_url_as_sent,
    server_url_holds_mask,
)
from alert_methods import send_alert
from tasks.m3u_digest import send_immediate_digest
from tasks.m3u_refresh import (
    M3U_REFRESH_MAX_WAIT_SECONDS as _SHARED_M3U_REFRESH_MAX_WAIT_SECONDS,
    REFRESH_ASSUMED_COMPLETE,
    REFRESH_COMPLETE,
    LAST_MESSAGE_UNREAD,
    REFRESH_FAILED,
    account_refresh_timestamp,
    capture_m3u_changes,
    classify_refresh_poll,
    refresh_is_running,
    invalidate_refreshed_stream_caches,
)
from services.m3u_group_state import (
    acquire_effective_group_locks,
    coerce_profile_id,
    merge_group_settings_row,
)
import journal
import journal_residue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/m3u", tags=["M3U"])

# The stream-metadata read of an account's M3U playlist (bead nhwb1). The
# connect timeout also bounds the pinned transport's lookup of the provider's
# name (bead 2of26), so a dead resolver fails the read in seconds, not minutes.
M3U_FETCH_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
# The most the stream-metadata read takes from a provider (bead eyjxn): raw
# bytes off the wire, and bytes the playlist may inflate to when gzipped. The
# whole playlist is parsed (every #EXTINF line's tvg-id), so it cannot stop
# early; an Xtream Codes m3u_plus playlist with VOD and series runs to tens of
# MB, and 200 MB leaves room for the largest while bounding memory.
M3U_FETCH_MAX_BYTES = 200 * 1024 * 1024
# The read timeout above is per read; this is the whole fetch (bead hdhms).
# The cap at the floor rate plus the start allowance is 860 s, so it is the
# ten-minute ceiling: a 200 MB playlist needs about 350 KiB/s on average.
M3U_FETCH_DEADLINE_SECONDS = fetch_deadline_seconds(M3U_FETCH_MAX_BYTES)

# The request-body keys a journal row may carry (enhancedchannelmanager-f88y3.20).
# An allowlist, not a denylist: the account body also carries the password,
# the username and a server URL with credentials, and a new credential field
# must not reach the journal by default. Trade-off: the PATCH
# row records the two fields its description names.
_M3U_ACCOUNT_PATCH_JOURNAL_KEYS = ("name", "is_active")
_SERVER_GROUP_JOURNAL_KEYS = ("name", "account_ids")


class _DispatcharrPassThroughBody(BaseModel):
    """A write body forwarded to Dispatcharr as sent (enhancedchannelmanager-2vqp5).

    Typing the body makes FastAPI answer a malformed or non-object body, or a
    known field of the wrong type, with 422 and the field's location before
    Dispatcharr is called. Before, the route read ``request.json()`` inside its
    catch-all and answered 500. Every field is optional and only the keys the
    caller sent are forwarded (``exclude_unset``), so partial updates stay
    partial and Dispatcharr still owns which fields are required. Fields ECM
    does not model pass through untouched (``extra="allow"``).
    """

    model_config = ConfigDict(extra="allow")

    def forwarded(self) -> dict:
        return self.model_dump(exclude_unset=True)


def _require_password_for_new_xc_destination(data: dict, current: dict) -> None:
    """400 when an M3U account write would send the stored password somewhere new.

    Bead ekmum, the secret-destination rule of ivxuv/vbbhy for a secret
    Dispatcharr holds. Dispatcharr keeps the stored password when a PUT or
    PATCH leaves it out, and for an Xtream Codes (``XC``) account sends it, as
    a query value, to ``server_url`` on every refresh. A ``STD`` account's
    playlist URL is fetched as typed, with no username or password, so its
    stored password goes nowhere.

    So the body must carry a non-empty ``password`` when the account is XC
    after the write, a password is stored, and either the server URL moves
    (``server_url``, or the legacy ``url`` the MCP tool sends; compared by
    :func:`routers.settings.destination_changed` with the path, as a sync
    target base URL) or the account becomes XC (it never sent the password
    before). ``current`` is the account as Dispatcharr returned it just now.
    A username-only change is not a move: the password still goes to the
    stored server. Raises before anything is forwarded; names fields only.
    """
    from routers.settings import M3U_ACCOUNT_SERVER_URL, destination_changed

    if data.get("password") or not current.get("password"):
        return
    account_type = data.get("account_type") or current.get("account_type")
    if account_type != "XC":
        return
    stored_url = current.get("server_url")
    moved = any(
        destination_changed(M3U_ACCOUNT_SERVER_URL, data.get(field), stored_url)
        for field in ("server_url", "url")
    )
    becomes_xc = current.get("account_type") != "XC"
    if not (moved or becomes_xc):
        return
    logger.warning(
        "[M3U] Account update refused: password required for a changed server URL or account type",
    )
    if moved:
        detail = (
            "The account password is required when changing its server URL: "
            "send password with the new server_url"
        )
    else:
        detail = (
            "The account password is required when changing the account to Xtream Codes: "
            "send password with account_type XC"
        )
    raise HTTPException(status_code=400, detail=detail)


def _account_write_data(body: "M3UAccountBody") -> dict:
    """The account write body to forward, with the password rules applied.

    Bead nqob0: no read returns the password, so a client that edits an
    account and saves it has none to send. An empty or null ``password``
    is therefore not forwarded, and Dispatcharr keeps the stored one, as it
    does when the key is left out. A placeholder (see
    :func:`services.m3u_account_read.is_password_placeholder`) is a 400 before
    Dispatcharr is called. Names the field, never the value.
    """
    data = body.forwarded()
    if "password" in data and not data["password"]:
        del data["password"]
    if is_password_placeholder(data.get("password")):
        logger.warning("[M3U] Account save refused: password holds a placeholder")
        raise HTTPException(
            status_code=400,
            detail=(
                "password holds a placeholder ECM shows (\"***REDACTED***\", or \"***\" "
                "and up to 4 characters), not the password. Enter the real password, "
                "or leave password out to keep the stored one."
            ),
        )
    return data


def _keep_shown_server_url(data: dict, current: dict | None) -> dict:
    """``data`` with the server URL rules of bead 5ke10 applied.

    A read shows ``server_url`` without its credentials
    (:func:`services.m3u_account_read.shown_server_url`) and the edit form
    sends that text back on Save: exactly the shown URL keeps the stored one.
    A URL that still holds the mask but is not the shown URL is a 400 before
    Dispatcharr is called. ``current`` is the account as Dispatcharr returned
    it just now, or None on create. Names the field, never the value.
    """
    if "server_url" not in data:
        return data
    stored = current.get("server_url") if isinstance(current, dict) else None
    sent = server_url_as_sent(data["server_url"], stored)
    if server_url_holds_mask(sent, stored):
        logger.warning("[M3U] Account save refused: server_url holds the read mask")
        raise HTTPException(
            status_code=400,
            detail=(
                "server_url still holds ***REDACTED***, the mask ECM shows in place of "
                "the credentials in the URL. Enter the whole URL with the real values, "
                "or send the URL back exactly as shown to keep the stored one."
            ),
        )
    return {**data, "server_url": sent}


class M3UFilterBody(_DispatcharrPassThroughBody):
    filter_type: str | None = None
    regex_pattern: str | None = None
    exclude: bool | None = None
    order: int | None = None


class M3UProfileBody(_DispatcharrPassThroughBody):
    name: str | None = None
    max_streams: int | None = None
    is_active: bool | None = None
    search_pattern: str | None = None
    replace_pattern: str | None = None
    custom_properties: dict | None = None


class ServerGroupBody(_DispatcharrPassThroughBody):
    name: str | None = None
    account_ids: list[int] | None = None


class M3UAccountBody(_DispatcharrPassThroughBody):
    """Account create, PUT and PATCH body (enhancedchannelmanager-j0be1).

    The fields are those the frontend (M3UAccountModal, the M3U Manager
    toggle) and the MCP account tools send; ``url`` and ``server_type`` are
    the MCP tools' legacy names (``url`` is promoted to ``server_url`` on
    create).
    """

    name: str | None = None
    url: str | None = None
    server_type: str | None = None
    server_url: str | None = None
    account_type: str | None = None
    file_path: str | None = None
    server_group: int | None = None
    max_streams: int | None = None
    is_active: bool | None = None
    refresh_interval: int | None = None
    username: str | None = None
    password: str | None = None
    stale_stream_days: int | None = None
    enable_vod: bool | None = None
    auto_enable_new_groups_live: bool | None = None
    auto_enable_new_groups_vod: bool | None = None
    auto_enable_new_groups_series: bool | None = None
    # Bead p85z2: the fields that identify this account's streams (Dispatcharr
    # 0.33+). A comma-separated list of name, url, tvg_id, m3u_id, group; null
    # for Dispatcharr's global default. Checked by _prepare_hash_key.
    hash_key: str | None = None


class M3UGroupSettingsRow(_DispatcharrPassThroughBody):
    """One group-settings row (enhancedchannelmanager-j0be1).

    ``auto_sync_channel_start``/``_end`` take an int or a float and keep
    whichever was sent: Dispatcharr stores them as floats (``101.0``) and the
    callers echo that back. ``custom_properties.channel_profile_ids`` keeps
    its own check in the route, which coerces legacy numeric strings.
    """

    id: int | None = None
    channel_group: int | None = None
    enabled: bool | None = None
    auto_channel_sync: bool | None = None
    auto_sync_channel_start: int | float | None = None
    auto_sync_channel_end: int | float | None = None
    custom_properties: dict | None = None


class M3UGroupSettingsBody(_DispatcharrPassThroughBody):
    group_settings: list[M3UGroupSettingsRow] | None = None


class M3UGroupSettingsSaveResponse(BaseModel):
    """The 200 body of a group-settings save (bead nlea5).

    Built by ECM, not passed through from Dispatcharr: its view answers
    ``{"message": ...}``, and a reply that embedded the account would
    otherwise reach the caller with the stored password and playlist URL
    (the leak bead nqob0 closed on every other M3U account response).
    ``message`` is Dispatcharr's text when it sent a string, else null.
    ``ecm_profile_apply`` is the per-group channel-profile outcome the modal
    warns on; ``journalRowsUnwritten`` is the ftidn count.
    """

    message: str | None = None
    ecm_profile_apply: list[dict] = []
    journalRowsUnwritten: int = 0


def _group_settings_save_response(upstream, profile_apply_summary: list[dict]) -> dict:
    """The fields of :class:`M3UGroupSettingsSaveResponse`, from Dispatcharr's reply."""
    message = upstream.get("message") if isinstance(upstream, dict) else None
    return {
        "message": message if isinstance(message, str) else None,
        "ecm_profile_apply": profile_apply_summary,
    }


# Polling configuration for manual refresh endpoints. The completion rule and
# its 900s bound are shared with the scheduled task (bead hjtln.12).
REFRESH_POLL_INTERVAL_SECONDS = 5
M3U_REFRESH_MAX_WAIT_SECONDS = _SHARED_M3U_REFRESH_MAX_WAIT_SECONDS


# -------------------------------------------------------------------------
# Helper functions (used only by M3U refresh endpoints)
# -------------------------------------------------------------------------

async def _capture_m3u_changes_after_refresh(
    account_id: int, account_name: str, account: Optional[dict] = None,
) -> Optional[dict]:
    """Capture M3U state changes after a manual refresh finished.

    Runs the shared ``capture_m3u_changes`` (bead hjtln.16), so a manual
    refresh is captured exactly as the scheduled task and the change monitor
    capture one: under the per-account lock, keyed on the refresh's timestamp
    (a refresh already captured is skipped), never over a running or errored
    refresh, and with the same data collection. ``account`` is the poll
    reading that showed the refresh finished; its timestamp is recorded on the
    snapshot so the change monitor does not capture this refresh again.

    Returns the change set when changes were found, None otherwise, including
    on failure: a failed capture writes nothing, so the change monitor retries
    it. Best-effort; never raises.
    """
    try:
        return await capture_m3u_changes(
            account_id,
            account_name,
            dispatcharr_updated_at=account_refresh_timestamp(account) if account else None,
            account_data=account,
        )
    except Exception as e:  # noqa: BLE001 - best-effort; log the scrubbed chain
        logger.warning(
            "[M3U-CHANGE] Failed to capture changes for %s; the change monitor will retry: %s",
            account_name, redact_exception(e),
        )
        return None


def _advance_refresh_watermark() -> None:
    """ADR-011 (bd-ka7j9): mark that an M3U refresh just completed successfully.

    Replaces the old per-account hard chain to ``run_auto_creation_after_refresh``.
    The interval-scheduled ``ChannelPipelineTask`` reads this watermark FRESH on each
    tick and auto-fires when it is newer than the consumed watermark, so a single
    failed account never suppresses auto-creation for the batch. Per Q1 it
    advances on EVERY successful refresh (NOT change-gated). Best-effort.
    """
    from datetime import datetime as _dt
    try:
        settings = get_settings()
        settings.last_m3u_refresh_completed_at = _dt.utcnow().isoformat()
        save_settings(settings)
        # Don't claim auto-creation "picks it up" when the task is gated OFF —
        # the parent scheduled_tasks.enabled gate must be on for the interval
        # tick to ever consume this watermark (epic vkktd). Annotate the log so
        # operators aren't misled into thinking matching will run (vkktd.1).
        from task_registry import auto_creation_parent_enabled
        parent_enabled = auto_creation_parent_enabled()
        if parent_enabled is False:
            logger.info(
                "[M3U-REFRESH] Advanced refresh watermark to %s (auto_creation task "
                "is currently DISABLED — it will NOT pick this up; enable the task to "
                "run matching on refresh)",
                settings.last_m3u_refresh_completed_at,
            )
        elif parent_enabled is True:
            logger.info(
                "[M3U-REFRESH] Advanced refresh watermark to %s (auto-creation picks it up on its next tick)",
                settings.last_m3u_refresh_completed_at,
            )
        else:
            # Unknown gate state (DB unreadable / no scheduled_tasks row) — stay
            # neutral rather than make the optimistic claim we're trying to kill
            # (review Minor 3).
            logger.info(
                "[M3U-REFRESH] Advanced refresh watermark to %s",
                settings.last_m3u_refresh_completed_at,
            )
    except Exception as e:  # pragma: no cover — watermark write is best-effort
        logger.warning("[M3U-REFRESH] Failed to advance refresh watermark: %s", redact_log_diagnostic(str(e)))


async def _reconcile_profiles_after_refresh(client, account_name: str):
    """GH #720 Part B (bead y3m6o): reinforcing instant reconcile after an
    M3U refresh completes.

    An ECM-triggered refresh may have created auto-sync channels; re-apply each
    group's channel_profile_ids selection so the operator's choice takes effect
    immediately (the change monitor is the converging backbone). Best-effort —
    a reconcile failure never fails the refresh. Extracted (Nit 8) so the two
    poll-completion branches share one copy that cannot drift.

    Finding 6 (accepted): if a monitor sweep is mid-flight this call COALESCES
    (returns immediately) and the just-refreshed group may not be reconciled
    until the in-flight/next sweep. That is acceptable — the change monitor
    sweeps every ~5 minutes and the newly-created channels converge then; not
    worth bypassing the coalescing guard (which exists to avoid redundant
    concurrent full sweeps).
    """
    try:
        from services.profile_reconcile import reconcile_all_selected_groups
        recon = await reconcile_all_selected_groups(client)
        # B2&B3: a coalesced follower returns {status: "queued"} — the reconcile
        # did NOT run this call. Do NOT announce success; surface a soft
        # "in progress" note (the running + scheduled sweeps converge it).
        if recon.get("status") == "queued":
            logger.info(
                "[M3U-REFRESH] Post-refresh reconcile for '%s' coalesced (queued) — "
                "another sweep is running; it converges on the scheduled sync",
                account_name,
            )
            return ("a channel-profile reconcile is already running — it will "
                    "complete on the next scheduled sync")
        # B3: an INCOMPLETE sweep (degraded/partial/errored groups or a failed
        # normalize) must not read as an unqualified success. These are
        # idempotent/transient, so the scheduled sweep retries them.
        incomplete = (
            recon.get("groups_partial_failure", 0)
            + recon.get("groups_degraded", 0)
            + recon.get("groups_errored", 0)
            + recon.get("groups_conflicted", 0)
            + recon.get("accounts_normalize_failed", 0)
        )
        if incomplete:
            reason = (
                f"the channel-profile apply was incomplete "
                f"({recon.get('groups_partial_failure', 0)} partial_failure, "
                f"{recon.get('groups_degraded', 0)} degraded, "
                f"{recon.get('groups_errored', 0)} errored, "
                f"{recon.get('groups_conflicted', 0)} pending review, "
                f"{recon.get('accounts_normalize_failed', 0)} account(s) not normalized) "
                f"— it will retry on the next scheduled sync"
            )
            logger.warning(
                "[M3U-REFRESH] Post-refresh profile reconcile for '%s' INCOMPLETE: %s",
                account_name, reason,
            )
            return reason
    except Exception as e:
        logger.warning("[M3U-REFRESH] Profile reconcile failed for '%s': %s", account_name, redact_log_diagnostic(str(e)))
        return ("the channel-profile reconcile failed — it will retry on "
                "the next scheduled sync")
    return None


async def _rebind_restore_placeholders(account_name: str) -> None:
    """Rebind leftover DBAS-restore placeholders now that this refresh has streams.

    Bead ``enhancedchannelmanager-2o0cz`` residual. Restoring a STANDARD
    (redacted) backup leaves every channel bound to a URL-less placeholder,
    because the M3U account has no credential yet and its refresh materializes
    nothing. Re-entering the credential and refreshing is the recovery an
    operator reaches for first, and until this hook existed it changed nothing
    they could see — the real streams appeared BESIDE the placeholders and not
    one channel was rebound. This is the hook that makes that step sufficient.

    Costs one ``get_m3u_accounts`` call and stays silent on any instance with no
    synthetic custom-stream account, which is every instance that has never
    restored (see ``dbas.placeholder_rebind`` for both no-op gates). Imported
    lazily so the M3U router keeps no import-time dependency on the DBAS
    subsystem. Best-effort — a failure here never affects the refresh.
    """
    try:
        from dbas.placeholder_rebind import rebind_placeholders_after_refresh

        await rebind_placeholders_after_refresh(
            client=get_client(), trigger=f"M3U refresh of '{account_name}'",
        )
    except Exception as e:
        logger.warning(
            "[M3U-REFRESH] Placeholder rebind after '%s' failed: %s",
            account_name, redact_log_diagnostic(str(e)),
        )


def _invalidate_refreshed_stream_caches() -> None:
    """Drop every cache entry that holds pre-refresh stream data.

    A refresh changes which streams exist and which groups they are in, so
    the stream pages, the group counts and the channel-group list are all
    stale at once. Invalidating only the group counts (as before bead 3p7jg)
    left the other two served from cache for up to the default TTL. The set
    of entries is shared with the scheduled task (bead hjtln.12).
    """
    invalidate_refreshed_stream_caches(get_cache())


async def _poll_m3u_refresh_completion(
    account_id: int, account_name: str, initial_updated, initial_status=None,
    initial_last_message=LAST_MESSAGE_UNREAD,
):
    """
    Background task to poll Dispatcharr until M3U refresh completes.

    Polls every REFRESH_POLL_INTERVAL_SECONDS for up to M3U_REFRESH_MAX_WAIT_SECONDS.
    Sends success notification when the refresh has finished, warning on timeout.

    Finished means ``updated_at`` moved AND the status is no longer
    ``fetching``/``parsing``. Dispatcharr saves the account when a refresh
    starts, so a moved timestamp alone fired "complete" at the start: the
    success alert went out early and caches were dropped before any new
    stream data existed (bead enhancedchannelmanager-3p7jg). An account with
    no ``status`` field still completes on the timestamp alone.
    """
    from datetime import datetime

    client = get_client()
    wait_start = datetime.utcnow()
    seen_running = False

    try:
        while True:
            elapsed = (datetime.utcnow() - wait_start).total_seconds()
            if elapsed >= M3U_REFRESH_MAX_WAIT_SECONDS:
                logger.warning("[M3U-REFRESH] Timeout waiting for '%s' refresh after %.0fs", account_name, elapsed)
                # Whatever state the refresh is in, the cached pre-refresh
                # data is no longer trustworthy, so drop it. Change capture
                # and the watermark advance are skipped: the data may be
                # mid-refresh (review S1 on bead 3p7jg).
                _invalidate_refreshed_stream_caches()
                await send_alert(
                    title=f"M3U Refresh: {account_name}",
                    message=f"M3U refresh for '{account_name}' timed out after {int(elapsed)}s - refresh may still be in progress",
                    notification_type="warning",
                    source="M3U Refresh",
                    metadata={"account_id": account_id, "account_name": account_name, "timeout": True},
                    alert_category="m3u_refresh",
                    entity_id=account_id,
                )
                return

            await asyncio.sleep(REFRESH_POLL_INTERVAL_SECONDS)

            try:
                current_account = await client.get_m3u_account(account_id)
            except Exception as e:
                # Account may have been deleted during refresh
                logger.warning("[M3U-REFRESH] Could not fetch account %s during polling: %s", account_id, redact_log_diagnostic(str(e)))
                return

            # The completion rule is shared with the scheduled refresh task
            # (bead hjtln.12), so the two cannot drift.
            seen_running = seen_running or refresh_is_running(current_account)
            outcome = classify_refresh_poll(
                current_account, initial_updated, elapsed,
                initial_status=initial_status, seen_running=seen_running,
                initial_last_message=initial_last_message,
            )

            if outcome is None:
                logger.debug(
                    "[M3U-REFRESH] '%s' still %s; waiting for the refresh to finish",
                    account_name, current_account.get("status"),
                )
            elif outcome == REFRESH_FAILED:
                # The refresh ended, but failed: not a completed refresh. Drop
                # the caches (the import may have changed part of the data),
                # say so, and skip change capture, reconcile and the
                # watermark advance (review S2 on bead 3p7jg).
                wait_duration = (datetime.utcnow() - wait_start).total_seconds()
                logger.warning(
                    "[M3U-REFRESH] '%s' refresh ended in error after %.1fs", account_name, wait_duration,
                )
                _invalidate_refreshed_stream_caches()
                await send_alert(
                    title=f"M3U Refresh: {account_name}",
                    message=(f"M3U refresh for '{account_name}' failed after {wait_duration:.1f}s. "
                             "Check the account in M3U Manager."),
                    notification_type="error",
                    source="M3U Refresh",
                    metadata={"account_id": account_id, "account_name": account_name, "error": "refresh status error"},
                    alert_category="m3u_refresh",
                    entity_id=account_id,
                )
                return
            elif outcome == REFRESH_COMPLETE:
                wait_duration = (datetime.utcnow() - wait_start).total_seconds()
                logger.info("[M3U-REFRESH] '%s' refresh complete in %.1fs", account_name, wait_duration)

                # Drop cached stream pages, group counts and channel groups so
                # the UI picks up the refreshed inventory.
                _invalidate_refreshed_stream_caches()

                # Capture M3U changes after refresh, through the shared
                # capture (bead hjtln.16), recording this reading's timestamp.
                change_set = await _capture_m3u_changes_after_refresh(
                    account_id, account_name, current_account,
                )

                # Bead …-2o0cz residual: the streams this refresh just
                # materialized are the first thing a leftover restore
                # placeholder can be rebound onto. No-ops (and stays silent) on
                # any instance with no synthetic custom-stream account.
                await _rebind_restore_placeholders(account_name)

                # GH #720 Part B (bead y3m6o): reinforcing instant reconcile
                # of every auto-sync group's channel_profile_ids selection.
                reconcile_incomplete = await _reconcile_profiles_after_refresh(client, account_name)

                # Send the immediate digest (if configured) only when this
                # capture found changes, as the scheduled task and the
                # change monitor do (bead hjtln.16).
                if change_set:
                    try:
                        await send_immediate_digest(account_id)
                    except Exception as e:
                        logger.warning("[M3U-REFRESH] Failed to send immediate digest for '%s': %s", account_name, redact_log_diagnostic(str(e)))

                # The refresh landed upstream and nobody is waiting on a
                # response: a lost row amends this path's own alert below
                # (bead ftidn, rule 2).
                refresh_journaled = journal_residue.note(
                    journal.log_entry(
                        category="m3u",
                        action_type="refresh",
                        entity_id=account_id,
                        entity_name=account_name,
                        description=f"Refreshed M3U account '{account_name}' in {wait_duration:.1f}s",
                    ),
                    kind=journal_residue.MUTATION,
                    context=f"m3u refresh account {account_id}",
                    log_tag="M3U-REFRESH",
                )

                # B3: gate the success alert on the reconcile outcome — the helper
                # returns a full, outcome-accurate message (queued / incomplete /
                # failed) which must NOT read as an unqualified success.
                alert_type, alert_message = journal_residue.amend_alert(
                    refresh_journaled,
                    "warning" if reconcile_incomplete else "success",
                    (f"Refreshed M3U account '{account_name}' in {wait_duration:.1f}s, but "
                     f"{reconcile_incomplete}.")
                    if reconcile_incomplete
                    else f"Successfully refreshed M3U account '{account_name}' in {wait_duration:.1f}s",
                )
                await send_alert(
                    title=f"M3U Refresh: {account_name}",
                    message=alert_message,
                    notification_type=alert_type,
                    source="M3U Refresh",
                    metadata={"account_id": account_id, "account_name": account_name, "duration": wait_duration},
                    alert_category="m3u_refresh",
                    entity_id=account_id,
                )

                # ADR-011 (bd-ka7j9): no more hard chain. Advance the refresh
                # watermark; the interval-scheduled ChannelPipelineTask self-fires.
                _advance_refresh_watermark()

                return
            elif outcome == REFRESH_ASSUMED_COMPLETE:
                # After 30 seconds, assume complete if no timestamp field available
                wait_duration = (datetime.utcnow() - wait_start).total_seconds()
                logger.info("[M3U-REFRESH] '%s' - assuming complete after %.0fs (no timestamp field)", account_name, wait_duration)

                _invalidate_refreshed_stream_caches()

                # Capture M3U changes after refresh (shared capture, bead
                # hjtln.16). This reading has no timestamp to record.
                change_set = await _capture_m3u_changes_after_refresh(
                    account_id, account_name, current_account,
                )

                # Bead …-2o0cz residual: the streams this refresh just
                # materialized are the first thing a leftover restore
                # placeholder can be rebound onto. No-ops (and stays silent) on
                # any instance with no synthetic custom-stream account.
                await _rebind_restore_placeholders(account_name)

                # GH #720 Part B (bead y3m6o): reinforcing instant reconcile
                # of every auto-sync group's channel_profile_ids selection.
                reconcile_incomplete = await _reconcile_profiles_after_refresh(client, account_name)

                # Immediate digest only for real changes (bead hjtln.16).
                if change_set:
                    try:
                        await send_immediate_digest(account_id)
                    except Exception as e:
                        logger.warning("[M3U-REFRESH] Failed to send immediate digest for '%s': %s", account_name, redact_log_diagnostic(str(e)))

                refresh_journaled = journal_residue.note(
                    journal.log_entry(
                        category="m3u",
                        action_type="refresh",
                        entity_id=account_id,
                        entity_name=account_name,
                        description=f"Refreshed M3U account '{account_name}'",
                    ),
                    kind=journal_residue.MUTATION,
                    context=f"m3u refresh account {account_id}",
                    log_tag="M3U-REFRESH",
                )

                # B3: gate the success alert on the reconcile outcome (the helper
                # returns a full, outcome-accurate message).
                alert_type, alert_message = journal_residue.amend_alert(
                    refresh_journaled,
                    "warning" if reconcile_incomplete else "success",
                    (f"M3U account '{account_name}' refresh completed, but "
                     f"{reconcile_incomplete}.")
                    if reconcile_incomplete
                    else f"M3U account '{account_name}' refresh completed",
                )
                await send_alert(
                    title=f"M3U Refresh: {account_name}",
                    message=alert_message,
                    notification_type=alert_type,
                    source="M3U Refresh",
                    metadata={"account_id": account_id, "account_name": account_name},
                    alert_category="m3u_refresh",
                    entity_id=account_id,
                )

                # ADR-011 (bd-ka7j9): no more hard chain. Advance the refresh
                # watermark; the interval-scheduled ChannelPipelineTask self-fires.
                _advance_refresh_watermark()

                return

    except Exception as e:  # noqa: BLE001 - background task entry; log the scrubbed chain
        logger.error("[M3U-REFRESH] Error polling for '%s' completion: %s", account_name, redact_exception(e))


# -------------------------------------------------------------------------
# Stream identity fields (hash_key), bead p85z2
# -------------------------------------------------------------------------

# Named admin gate for the hash-key-only route. The MCP sidecar may call it
# (Policy: MCP has full access to it); see auth.mcp_capabilities.
_ADMIN_HASH_KEY = require_admin_for("change which fields identify an M3U account's streams")

# Dispatcharr refuses a hash_key change while the account refreshes (409,
# recorded on 0.35.1). Its own text is not relayed.
_HASH_KEY_BUSY_DETAIL = (
    "Dispatcharr is refreshing this M3U account, and it does not change which fields "
    "identify the account's streams during a refresh. Wait for the refresh to finish, "
    "then try again. Nothing was changed."
)


async def _require_hash_key_support(client) -> None:
    """409 with the reason when this Dispatcharr cannot store a hash key.

    Dispatcharr before 0.33 ignores ``hash_key`` without an error, so sending
    it anyway would be a silent no-op.
    """
    support = await dispatcharr_feature_support(client, M3U_ACCOUNT_HASH_KEY)
    if not support.supported:
        logger.info("[M3U] Refused a hash key: %s", support.reason)
        raise HTTPException(status_code=409, detail=support.reason)


async def _prepare_hash_key(client, data: dict, before_account: dict | None) -> tuple[dict, dict | None]:
    """``data`` with its ``hash_key`` checked, and the change it makes.

    ``before_account`` is the account as Dispatcharr returned it just now, or
    ``None`` on create. A value that names the same field set as the stored one
    is removed, so the write does not rehash. ``None`` (the global default) is
    sent on update as ``""``, which clears the override (recorded on 0.35.1),
    and on create is not sent at all. Returns ``(data, change)`` where
    ``change`` is ``{"before": ..., "after": ...}`` for a real change on
    update, else ``None``. Raises 400 (unknown fields by name, empty
    selection) or 409 (Dispatcharr too old) before Dispatcharr is written.
    """
    if "hash_key" not in data:
        return data, None
    try:
        wanted = requested_hash_key(data["hash_key"])
    except HashKeyError as e:
        logger.warning("[M3U] Account save refused: unusable hash_key")
        raise HTTPException(status_code=400, detail=e.detail) from None
    data = dict(data)
    if before_account is None:
        if wanted is None:
            del data["hash_key"]
            return data, None
        await _require_hash_key_support(client)
        data["hash_key"] = wanted
        return data, None
    current = stored_hash_key(before_account)
    if same_hash_key(current, wanted):
        del data["hash_key"]
        return data, None
    await _require_hash_key_support(client)
    data["hash_key"] = wanted or ""
    return data, {"before": current, "after": wanted}


def _journal_hash_key_change(account_id: int, account_name, change: dict):
    """Journal a hash key change with its before and after values."""
    name = account_name if isinstance(account_name, str) and account_name else "Unknown"
    return journal.log_entry(
        category="m3u",
        action_type="update",
        entity_id=account_id,
        entity_name=name,
        description=(
            f"Changed which fields identify the streams of M3U account '{name}' from "
            f"{describe_hash_key(change['before'])} to {describe_hash_key(change['after'])}; "
            "Dispatcharr rehashes this account's streams"
        ),
        before_value={"hash_key": change["before"]},
        after_value={"hash_key": change["after"]},
    )


async def _write_account(write, account_id: int, data: dict, change: dict | None):
    """Call ``write(account_id, data)``; a 409 during a hash key change is ours."""
    try:
        return await write(account_id, data)
    except httpx.HTTPStatusError as e:
        if change is not None and e.response.status_code == 409:
            logger.warning("[M3U] Hash key change of account %s refused: account refreshing", account_id)
            raise HTTPException(status_code=409, detail=_HASH_KEY_BUSY_DETAIL) from None
        raise


# -------------------------------------------------------------------------
# M3U Account Management
# -------------------------------------------------------------------------

@router.get("/accounts/{account_id}")
async def get_m3u_account(account_id: int, sees_locators: bool = ResolveIsHumanAdminIfEnabled):
    """Get a single M3U account by ID, without its password (bead nqob0)."""
    logger.debug("[M3U] GET /api/m3u/accounts/%s", account_id)
    client = get_client()
    start = time.time()
    try:
        result = await client.get_m3u_account(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched M3U account id=%s in %.1fms", account_id, elapsed_ms)
        return m3u_account_read_shape(result, sees_locators=sees_locators)
    except HTTPException:
        # Deliberate validation rejections (e.g. 422 non-integer
        # channel_profile_ids) must reach the client, not be masked as 500.
        raise
    except Exception as e:
        # A missing account id surfaces as an upstream 404 — return 404, not 500
        # (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Fetch M3U account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to fetch M3U account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/accounts/{account_id}/stream-metadata")
async def get_m3u_stream_metadata(account_id: int):
    """Fetch and parse M3U file to extract stream metadata (tvg-id -> tvc-guide-stationid mapping).

    This parses the M3U file directly to get attributes like tvc-guide-stationid
    that Dispatcharr doesn't expose via its API.
    """
    logger.debug("[M3U] GET /api/m3u/accounts/%s/stream-metadata", account_id)
    client = get_client()
    try:
        # Get the M3U account details
        start = time.time()
        account = await client.get_m3u_account(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched M3U account %s in %.1fms", account_id, elapsed_ms)

        # Construct the M3U URL based on account type
        account_type = account.get("account_type", "M3U")
        server_url = account.get("server_url")

        if not server_url:
            raise HTTPException(status_code=400, detail="M3U account has no server URL")

        if account_type == "XC":
            # XtreamCodes: construct M3U URL from credentials
            username = account.get("username", "")
            password = account.get("password", "")
            # Remove trailing slash from server_url if present
            base_url = server_url.rstrip("/")
            # Encoded (bead 40t4k): a password with &, # or a line break stays
            # one query value instead of splitting the URL.
            query = urlencode({
                "username": username, "password": password,
                "type": "m3u_plus", "output": "ts",
            })
            m3u_url = f"{base_url}/get.php?{query}"
        else:
            # Standard M3U: server_url is the direct URL
            m3u_url = server_url

        # Fetch the M3U file. The URL can carry Xtream Codes credentials, and
        # httpx error text quotes it, so the response names only the status.
        # stream_request checks the address of every request and every
        # redirect hop against the live outbound mode before it connects, and
        # connects to the checked address (bead nhwb1): a provider name that
        # rebinds, or a redirect, cannot point ECM at the metadata address or,
        # under Public internet only, at the LAN. An https to http redirect is
        # refused, as for every outbound path but stream media.
        subject = name_phrase(account, "M3U account")
        try:
            # One deadline over the connect, the headers and the body (bead
            # hdhms); leaving stream_request on it closes the connection.
            async with fetch_deadline(M3U_FETCH_DEADLINE_SECONDS), stream_request(
                m3u_url,
                headers={"Accept-Encoding": "gzip"},
                timeout=M3U_FETCH_TIMEOUT,
                refuse_public_to_lan_redirect=True,
            ) as response:
                response.raise_for_status()
                body = await read_bounded(
                    response,
                    max_download=M3U_FETCH_MAX_BYTES,
                    max_output=M3U_FETCH_MAX_BYTES,
                )
                try:
                    m3u_content = body.decode(response.charset_encoding or "utf-8", errors="replace")
                except LookupError:  # a charset Python does not know
                    m3u_content = body.decode("utf-8", errors="replace")
        except BodyTooLargeError:
            logger.warning("[M3U] M3U file for account %s is over the size cap", account_id)
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Failed to fetch M3U file: {subject} sent more than "
                    f"{M3U_FETCH_MAX_BYTES // (1024 * 1024)} MB, so ECM stopped reading it."
                ),
            ) from None
        except FetchDeadlineError as exc:
            logger.warning(
                "[M3U] M3U file for account %s passed its %s s deadline", account_id, exc.seconds,
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Failed to fetch M3U file: {subject} took longer than "
                    f"{deadline_text(exc.seconds)} to send its playlist, so ECM stopped reading it."
                ),
            ) from None
        except BodyDecodeError:
            logger.warning("[M3U] M3U file for account %s did not decompress", account_id)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch M3U file: {subject} sent a compressed file ECM could not read.",
            ) from None
        except SSRFError as e:
            # The chokepoint's text names the host and address, never the
            # query; it is scrubbed anyway. The answer is the fixed text.
            logger.warning(
                "[M3U] Fetch of the M3U file for account %s refused before connecting: %s",
                account_id, redact_exception_text(e),
            )
            reason = outbound_source_refusal_message(subject, e)
            raise HTTPException(status_code=502, detail=f"Failed to fetch M3U file: {reason}") from None
        except httpx.HTTPError as e:
            logger.error(
                "[M3U] Failed to fetch M3U file for account %s: %s",
                account_id, redact_log_diagnostic(str(e)),
            )
            if isinstance(e, httpx.HTTPStatusError):
                reason = f"the provider answered HTTP {e.response.status_code}."
            else:
                reason = "the provider could not be reached."
            raise HTTPException(status_code=502, detail=f"Failed to fetch M3U file: {reason}") from None

        # Parse EXTINF lines to extract metadata
        # Format: #EXTINF:-1 tvg-id="ID" tvc-guide-stationid="12345" ...,Channel Name
        metadata = {}

        # Regex to match key="value" or key=value patterns in EXTINF lines
        attr_pattern = re.compile(r'([\w-]+)=["\']?([^"\'>\s,]+)["\']?')

        lines = m3u_content.split('\n')
        for line in lines:
            line = line.strip()
            if line.startswith('#EXTINF:'):
                # Extract all attributes from the EXTINF line
                attrs = dict(attr_pattern.findall(line))

                tvg_id = attrs.get('tvg-id')
                tvc_station_id = attrs.get('tvc-guide-stationid')

                # Only include entries that have a tvg-id (needed for matching)
                if tvg_id:
                    entry = {}
                    if tvc_station_id:
                        entry['tvc-guide-stationid'] = tvc_station_id
                    # Include other useful attributes
                    if 'tvg-name' in attrs:
                        entry['tvg-name'] = attrs['tvg-name']
                    if 'tvg-logo' in attrs:
                        entry['tvg-logo'] = attrs['tvg-logo']
                    if 'group-title' in attrs:
                        entry['group-title'] = attrs['group-title']

                    if entry:  # Only add if we have at least one attribute
                        metadata[tvg_id] = entry

        logger.info("[M3U] Parsed M3U metadata for account %s: %s entries with tvg-id", account_id, len(metadata))
        return {"metadata": metadata, "count": len(metadata)}

    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Stream metadata account %s rejected by Dispatcharr: %s",
                account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.error("[M3U] Failed to parse M3U metadata for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/accounts")
async def create_m3u_account(
    body: M3UAccountBody,
    _admin=RequireAdminIfEnabled,
    sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Create a new M3U account."""
    logger.debug("[M3U] POST /api/m3u/accounts")
    client = get_client()
    start = time.time()
    try:
        data = _account_write_data(body)
        # Normalize: callers (including MCP) may send `url`; Dispatcharr
        # expects `server_url`.  Promote `url` → `server_url` when only
        # `url` is supplied so the round-trip works for standard accounts
        # (bd-znc76.4 / bd-ma5qn).
        if data.get("url") and not data.get("server_url"):
            url_val = data["url"]
            data = {k: v for k, v in data.items() if k != "url"}
            data["server_url"] = url_val
        data = _keep_shown_server_url(data, None)
        if data.get("server_url"):
            validate_url_scheme(data["server_url"], "server URL")
        data, _ = await _prepare_hash_key(client, data, None)
        result = await client.create_m3u_account(data)
        elapsed_ms = (time.time() - start) * 1000

        # Log to journal. Only where the URL points (scheme://host[:port]): a
        # provider can put the credentials in the query, the path or userinfo
        # (enhancedchannelmanager-f88y3.20, SEC-10 S10-1).
        journaled = journal.log_entry(
            category="m3u",
            action_type="create",
            entity_id=result.get("id"),
            entity_name=result.get("name", data.get("name", "Unknown")),
            description=f"Created M3U account '{result.get('name', data.get('name'))}'",
            after_value={
                "name": result.get("name"),
                "server_url": journal_url_origin(data.get("server_url")),
                **({"hash_key": data["hash_key"]} if data.get("hash_key") else {}),
            },
        )

        logger.info("[M3U] Created M3U account id=%s name='%s' in %.1fms", result.get("id"), result.get("name"), elapsed_ms)
        return journal_residue.respond(
            m3u_account_read_shape(result, sees_locators=sees_locators), [journaled],
            context=f"create m3u account {result.get('id')}", log_tag="M3U",
        )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        # A rejected field (bad URL, duplicate name) is an upstream 4xx: the
        # caller sees the safe detail, not an opaque 500 (ooli5).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Create M3U account rejected by Dispatcharr: %s", redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to create M3U account: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/upload",
    openapi_extra=upload_intake.multipart_openapi({"file": True}, title="M3uUpload"),
)
async def upload_m3u_file(
    request: Request,
    _admin=RequireAdminIfEnabled,
):
    """Upload an M3U file and return the path for use with M3U accounts.

    The file is saved to /config/m3u_uploads/ directory.

    Admin-gated (bead enhancedchannelmanager-f88y3.8): the upload writes to the
    config partition and is read into memory whole, bounded at 512 MiB by the
    request-body limit (bead d5ck7).
    Returns the full path that can be used as file_path when creating/updating M3U accounts.

    The upload is read here, after the admin gate (bead 73cht).
    """
    async with upload_intake.upload_form(request, max_files=1) as form:
        return await _save_m3u_upload(upload_intake.form_file(form, "file"))


async def _save_m3u_upload(file):
    """Write one uploaded M3U file under /config/m3u_uploads/ and journal it."""
    logger.debug("[M3U] POST /api/m3u/upload - filename=%s", file.filename)
    import aiofiles
    from pathlib import Path
    import uuid

    # Create uploads directory if it doesn't exist
    uploads_dir = CONFIG_DIR / "m3u_uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    # Validate file extension
    original_name = file.filename or "upload.m3u"
    if not original_name.lower().endswith(('.m3u', '.m3u8')):
        raise HTTPException(
            status_code=400,
            detail="Invalid file type. Only .m3u and .m3u8 files are allowed."
        )

    # Create a unique filename to avoid collisions
    # Use original name with a short UUID prefix for uniqueness
    safe_name = re.sub(r'[^\w\-_\.]', '_', original_name)
    unique_prefix = str(uuid.uuid4())[:8]
    final_name = f"{unique_prefix}_{safe_name}"
    file_path = uploads_dir / final_name

    try:
        # Read and save the file
        content = await file.read()
        async with aiofiles.open(file_path, 'wb') as f:
            await f.write(content)

        logger.info("[M3U] M3U file uploaded: %s (%s bytes)", file_path, len(content))

        # Log to journal
        journaled = journal.log_entry(
            category="m3u",
            action_type="upload",
            entity_name=original_name,
            description=f"Uploaded M3U file '{original_name}' ({len(content)} bytes)",
        )

        return journal_residue.respond({
            "file_path": str(file_path),
            "original_name": original_name,
            "size": len(content)
        }, [journaled], context="upload m3u file", log_tag="M3U")
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        logger.error("[M3U] Failed to upload M3U file: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.put("/accounts/{account_id}")
async def update_m3u_account(
    account_id: int,
    body: M3UAccountBody,
    _admin=RequireAdminIfEnabled,
    sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Update an M3U account (full update)."""
    logger.debug("[M3U] PUT /api/m3u/accounts/%s", account_id)
    client = get_client()
    start = time.time()
    try:
        before_account = await client.get_m3u_account(account_id)
        data = _keep_shown_server_url(_account_write_data(body), before_account)
        if data.get("server_url"):
            validate_url_scheme(data["server_url"], "server URL")
        _require_password_for_new_xc_destination(data, before_account)
        data, hash_key_change = await _prepare_hash_key(client, data, before_account)
        result = await _write_account(client.update_m3u_account, account_id, data, hash_key_change)

        # Log to journal
        journaled = journal.log_entry(
            category="m3u",
            action_type="update",
            entity_id=account_id,
            entity_name=result.get("name", before_account.get("name", "Unknown")),
            description=f"Updated M3U account '{result.get('name', before_account.get('name'))}'",
            before_value={"name": before_account.get("name")},
            after_value={"name": data.get("name")},
        )
        journaled_rows = [journaled]
        if hash_key_change is not None:
            journaled_rows.append(_journal_hash_key_change(
                account_id, result.get("name", before_account.get("name")), hash_key_change,
            ))

        elapsed_ms = (time.time() - start) * 1000
        logger.info("[M3U] Updated M3U account id=%s name='%s' in %.1fms", account_id, result.get("name"), elapsed_ms)
        return journal_residue.respond(
            m3u_account_read_shape(result, sees_locators=sees_locators), journaled_rows,
            context=f"update m3u account {account_id}", log_tag="M3U",
        )
    except HTTPException:
        raise
    except Exception as e:
        # A missing account id (or bad field) surfaces as an upstream 4xx — map
        # it to a clean 4xx instead of an opaque 500 (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Update M3U account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to update M3U account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/accounts/{account_id}")
async def patch_m3u_account(
    account_id: int,
    body: M3UAccountBody,
    _admin=RequireAdminIfEnabled,
    sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Partially update an M3U account (e.g., toggle is_active)."""
    logger.debug("[M3U] PATCH /api/m3u/accounts/%s", account_id)
    client = get_client()
    try:
        start = time.time()
        before_account = await client.get_m3u_account(account_id)
        data = _keep_shown_server_url(_account_write_data(body), before_account)
        if data.get("server_url"):
            validate_url_scheme(data["server_url"], "server URL")
        _require_password_for_new_xc_destination(data, before_account)
        data, hash_key_change = await _prepare_hash_key(client, data, before_account)
        result = await _write_account(client.patch_m3u_account, account_id, data, hash_key_change)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Patched M3U account %s in %.1fms", account_id, elapsed_ms)

        # Log to journal
        changes = []
        if "is_active" in data:
            changes.append(f"{'enabled' if data['is_active'] else 'disabled'}")
        if "name" in data:
            changes.append(f"renamed to '{data['name']}'")

        journaled: list = []
        if changes:
            journaled.append(journal.log_entry(
                category="m3u",
                action_type="update",
                entity_id=account_id,
                entity_name=result.get("name", before_account.get("name", "Unknown")),
                description=f"M3U account {', '.join(changes)}",
                before_value={"is_active": before_account.get("is_active")},
                # Only the fields this row describes; the body can carry the
                # password, username and a credential URL
                # (enhancedchannelmanager-f88y3.20).
                after_value=journal.allowed_fields(data, _M3U_ACCOUNT_PATCH_JOURNAL_KEYS),
            ))
        if hash_key_change is not None:
            journaled.append(_journal_hash_key_change(
                account_id, result.get("name", before_account.get("name")), hash_key_change,
            ))

        return journal_residue.respond(
            m3u_account_read_shape(result, sees_locators=sees_locators), journaled,
            context=f"patch m3u account {account_id}", log_tag="M3U",
        )
    except HTTPException:
        raise
    except Exception as e:
        # A missing account id (or bad field) surfaces as an upstream 4xx — map
        # it to a clean 4xx instead of an opaque 500 (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Patch M3U account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to patch M3U account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


def _delete_account_snapshots(account_id: int) -> None:
    """Delete every ``m3u_snapshots`` row of a deleted M3U account (qbd8j),
    its ``m3u_account_baselines`` row (eq3sx) and its ``m3u_change_logs``
    rows (s9k0z), in one transaction.

    With all three gone, an account that reused this id would be a new
    provider to the change detector, and its first listing logged as added.
    Ids are not reused in practice: Dispatcharr assigns them from a Postgres
    sequence.

    Logs and returns on failure: the caller has already deleted the account
    upstream, so the response must still report the delete.
    """
    from database import get_session
    from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot

    try:
        with get_session() as db:
            change_rows = db.query(M3UChangeLog).filter(
                M3UChangeLog.m3u_account_id == account_id,
            ).delete(synchronize_session=False)
            deleted = db.query(M3USnapshot).filter(
                M3USnapshot.m3u_account_id == account_id,
            ).delete(synchronize_session=False)
            db.query(M3UAccountBaseline).filter(
                M3UAccountBaseline.m3u_account_id == account_id,
            ).delete(synchronize_session=False)
            db.commit()
        logger.info(
            "[M3U] Deleted %s change snapshots and %s change-log rows of deleted account %s",
            deleted, change_rows, account_id,
        )
    except Exception as snapshot_err:
        logger.error(
            "[M3U] Account %s was deleted, but its change snapshots could not be removed: %s",
            account_id, redact_exception(snapshot_err),
        )


async def _auto_created_channels_preview(client, account_id: int) -> dict:
    """The auto-created channels a delete of ``account_id`` removes (h7xxj.1).

    ``count`` is an integer only when Dispatcharr counted; otherwise it is
    ``None`` with a ``reason``, never 0, so nobody reads "nothing removed" into
    a count that was never taken.
    """
    support = await dispatcharr_feature_support(client, M3U_AUTO_CREATED_CHANNELS_COUNT)
    if support.version_known and not support.supported:
        return {"status": "unsupported", "count": None, "sample_names": [], "reason": support.reason}

    def _unavailable(reason: str) -> dict:
        return {"status": "unavailable", "count": None, "sample_names": [], "reason": reason}

    try:
        payload = await client.get_m3u_auto_created_channels_count(account_id)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.warning("[M3U] Auto-created channel count for account %s failed: HTTP %s", account_id, status)
        return _unavailable(f"Dispatcharr did not return the count (HTTP {status}).")
    except Exception as e:  # noqa: BLE001 - the preview degrades to "unknown"
        logger.warning(
            "[M3U] Auto-created channel count for account %s failed: %s", account_id, redact_exception(e),
        )
        return _unavailable("Dispatcharr could not be reached for the count.")
    count = payload.get("count") if isinstance(payload, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        logger.warning("[M3U] Auto-created channel count for account %s was malformed", account_id)
        return _unavailable("Dispatcharr returned a count ECM could not read.")
    names = payload.get("sample_names")
    samples = [n for n in names if isinstance(n, str)][:5] if isinstance(names, list) else []
    return {"status": "counted", "count": count, "sample_names": samples, "reason": None}


@router.get("/accounts/{account_id}/delete-preview")
async def preview_m3u_account_delete(account_id: int):
    """What deleting an M3U account removes besides the account (bead h7xxj.1).

    Read-only. Dispatcharr deletes every channel it auto-created from the
    account; channels made by hand are kept, though they lose this account's
    streams. ECM then deletes the account's channel groups that no other M3U
    account uses. ``auto_created_channels.status`` is ``counted``,
    ``unsupported`` (Dispatcharr before 0.35) or ``unavailable`` (the count
    could not be read); only ``counted`` carries a count.
    """
    logger.debug("[M3U] GET /api/m3u/accounts/%s/delete-preview", account_id)
    client = get_client()
    try:
        account = await client.get_m3u_account(account_id)
    except Exception as e:
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Delete preview of account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to read M3U account %s for its delete preview: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    name = account.get("name") if isinstance(account, dict) else None
    return {
        "account_id": account_id,
        "account_name": name if isinstance(name, str) else None,
        "auto_created_channels": await _auto_created_channels_preview(client, account_id),
        "deletes_orphaned_groups": True,
    }


@router.get("/account-options")
async def get_m3u_account_options():
    """What this Dispatcharr supports for M3U accounts (beads p85z2, h7xxj.2).

    Read-only. ``hash_key.supported`` is false, with a ``reason``, before
    Dispatcharr 0.33 or when its version cannot be read; ``global_default`` is
    Dispatcharr's own default field list (``null`` when unreadable or unset)
    and ``effect`` says what changing an account's fields does.
    ``refresh_account_info`` says the same for the provider account info
    refresh (0.35+).
    """
    client = get_client()
    hash_support = await dispatcharr_feature_support(client, M3U_ACCOUNT_HASH_KEY)
    info_support = await dispatcharr_feature_support(client, M3U_REFRESH_ACCOUNT_INFO)
    global_default = None
    if hash_support.supported:
        try:
            global_default = global_default_from_core_settings(await client.get_core_settings())
        except Exception as e:  # noqa: BLE001 - the default shows as unknown
            logger.warning("[M3U] Could not read the global hash key: %s", type(e).__name__)
    return {
        "hash_key": {
            **hash_support.as_dict(),
            "fields": list(HASH_KEY_FIELD_ORDER),
            "global_default": global_default,
            "effect": REHASH_EFFECT,
        },
        "refresh_account_info": info_support.as_dict(),
    }


class M3UHashKeyBody(BaseModel):
    """Body of ``PUT /api/m3u/accounts/{id}/hash-key``: ``hash_key`` and nothing else.

    ``hash_key`` is required and may be null (the global default). Other keys
    are collected so the route can refuse them by name.
    """

    model_config = ConfigDict(extra="allow")

    hash_key: str | None


async def _read_account_for(client, account_id: int, purpose: str) -> dict:
    """The account, or the upstream 4xx mapped, or 500. Logs ids only."""
    try:
        return await client.get_m3u_account(account_id)
    except Exception as e:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Read of account %s for %s rejected by Dispatcharr (%s)", account_id, purpose, mapped.status_code)
            raise mapped from None
        logger.error("[M3U] Failed to read account %s for %s: %s", account_id, purpose, type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.put("/accounts/{account_id}/hash-key", dependencies=[_ADMIN_HASH_KEY])
async def set_m3u_account_hash_key(account_id: int, body: M3UHashKeyBody):
    """Change which fields identify an M3U account's streams (bead p85z2).

    Body ``{"hash_key": "name,tvg_id"}`` or ``{"hash_key": null}`` for
    Dispatcharr's global default, and no other field: every other field is
    refused by name (422) for every caller, because the whole-account update
    can move credentials. A change makes Dispatcharr rehash this account's
    streams at once (see ``effect``); the same field set is not a change and
    writes nothing. 409 on Dispatcharr before 0.33, or while the account
    refreshes. Journaled with the before and after values.
    """
    extra = sorted(body.model_extra or {})
    if extra:
        logger.warning("[M3U] Hash key change refused fields: %s", ", ".join(extra))
        raise HTTPException(
            status_code=422,
            detail=(
                f"Only hash_key can be sent here; refused: {', '.join(extra)}. "
                "Nothing was changed."
            ),
        )
    try:
        wanted = requested_hash_key(body.hash_key)
    except HashKeyError as e:
        raise HTTPException(status_code=400, detail=e.detail) from None
    client = get_client()
    account = await _read_account_for(client, account_id, "a hash key change")
    current = stored_hash_key(account)
    name = account.get("name") if isinstance(account, dict) else None
    result = {
        "account_id": account_id,
        "account_name": name if isinstance(name, str) else None,
        "previous_hash_key": current,
        "hash_key": wanted,
        "changed": False,
        "rehash_started": False,
        "effect": REHASH_EFFECT,
    }
    if same_hash_key(current, wanted):
        result["hash_key"] = current
        return result
    await _require_hash_key_support(client)
    try:
        await _write_account(client.patch_m3u_account, account_id, {"hash_key": wanted or ""}, {})
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Hash key change of account %s rejected by Dispatcharr (%s)", account_id, mapped.status_code)
            raise mapped from None
        logger.error("[M3U] Hash key change of account %s failed: %s", account_id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None
    journaled = _journal_hash_key_change(account_id, name, {"before": current, "after": wanted})
    logger.info("[M3U] Changed the hash key of account %s; Dispatcharr rehashes its streams", account_id)
    result.update(changed=True, rehash_started=True)
    return journal_residue.respond(
        result, [journaled], context=f"hash key of m3u account {account_id}", log_tag="M3U",
    )


# -------------------------------------------------------------------------
# Provider account info (expiry, connections), bead h7xxj.2
# -------------------------------------------------------------------------

_ADMIN_ACCOUNT_INFO = require_admin_for("read or refresh provider account info")

# After asking Dispatcharr to refresh, how often and how many times ECM reads
# the profile back (Dispatcharr's own store, not the provider). Measured on
# 0.35.1: the reply landed in about half a second.
ACCOUNT_INFO_POLL_INTERVAL_SECONDS = 1.0
ACCOUNT_INFO_POLL_ATTEMPTS = 8


@router.get("/provider-account-info", dependencies=[_ADMIN_ACCOUNT_INFO])
async def get_provider_account_info():
    """Expiry and connection limits of every Xtream Codes account's profiles.

    Admin-only. Read from what Dispatcharr stored the last time the provider
    was asked; this never contacts the provider. Only the allow-listed fields
    of :func:`services.m3u_account_info.profile_account_info` are returned:
    no username, password, host or provider message. ``refresh`` says whether
    this Dispatcharr can refresh the info (0.35+).
    """
    client = get_client()
    try:
        accounts = await client.get_m3u_accounts()
    except Exception as e:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Provider account info list rejected by Dispatcharr (%s)", mapped.status_code)
            raise mapped from None
        logger.error("[M3U] Failed to list accounts for provider account info: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None
    support = await dispatcharr_feature_support(client, M3U_REFRESH_ACCOUNT_INFO)
    return {
        "refresh": support.as_dict(),
        "expiry_warning_days": EXPIRY_WARNING_DAYS,
        "accounts": account_info_rows(accounts),
    }


def _account_info_refresh_failure(status: int) -> HTTPException:
    """ECM's own answer to a refused refresh; Dispatcharr's body is not relayed."""
    if status == 404:
        return HTTPException(status_code=404, detail="Dispatcharr did not find this M3U profile.")
    if status in (401, 403, 429):
        mapped = upstream_http_exception(httpx.HTTPStatusError(
            "refused", request=httpx.Request("POST", "http://dispatcharr.invalid/"),
            response=httpx.Response(status),
        ))
        if mapped is not None:
            return mapped
    if 400 <= status < 500:
        return HTTPException(
            status_code=400,
            detail=f"Dispatcharr refused to refresh this profile's account info (HTTP {status}).",
        )
    return HTTPException(
        status_code=502,
        detail=f"Dispatcharr could not refresh this profile's account info (HTTP {status}).",
    )


@router.post(
    "/accounts/{account_id}/profiles/{profile_id}/refresh-account-info",
    dependencies=[_ADMIN_ACCOUNT_INFO],
)
async def refresh_provider_account_info(account_id: int, profile_id: int):
    """Ask the provider for one profile's account info, now (bead h7xxj.2).

    Admin-only and operator-triggered: ECM never calls this on a page load or a
    timer, because it spends one of the provider's connections. Dispatcharr
    0.35+ and Xtream Codes accounts only (409 / 400 with the reason
    otherwise); 404 for a profile that is not this account's. Dispatcharr
    refreshes asynchronously, so ECM reads the profile back for a few seconds:
    ``status`` is ``updated`` when the new reply landed, else ``pending`` (the
    refresh was asked for; read the info again later). Answers only the
    allow-listed fields. Journaled without any value.
    """
    client = get_client()
    support = await dispatcharr_feature_support(client, M3U_REFRESH_ACCOUNT_INFO)
    if not support.supported:
        logger.info("[M3U] Refused an account info refresh: %s", support.reason)
        raise HTTPException(status_code=409, detail=support.reason)
    account = await _read_account_for(client, account_id, "an account info refresh")
    subject = name_phrase(account, "M3U account")
    if not is_xc_account(account):
        raise HTTPException(
            status_code=400,
            detail=f"Account info can be refreshed only for Xtream Codes accounts, and {subject} is not one.",
        )
    profiles = account.get("profiles") if isinstance(account.get("profiles"), list) else []
    profile = next((p for p in profiles if isinstance(p, dict) and p.get("id") == profile_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"{subject[0].upper()}{subject[1:]} has no profile {profile_id}.")
    info = profile_account_info(profile)
    before = info["refreshed_at"] if info else None
    requested_at = utc_now()
    try:
        await client.refresh_m3u_account_info(profile_id)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.warning("[M3U] Account info refresh of profile %s refused by Dispatcharr: HTTP %s", profile_id, status)
        raise _account_info_refresh_failure(status) from None
    except Exception as e:  # noqa: BLE001 - router boundary; the text can quote the provider
        logger.warning("[M3U] Account info refresh of profile %s failed: %s", profile_id, type(e).__name__)
        raise HTTPException(status_code=502, detail="Dispatcharr could not be reached to refresh the account info.") from None
    profile_name = profile.get("name") if isinstance(profile.get("name"), str) else f"profile {profile_id}"
    journaled = journal.log_entry(
        category="m3u",
        action_type="refresh",
        entity_id=account_id,
        entity_name=account.get("name") if isinstance(account.get("name"), str) else "Unknown",
        description=f"Asked the provider for the account info of {subject}, profile '{profile_name}'",
    )
    status = "pending"
    for _attempt in range(ACCOUNT_INFO_POLL_ATTEMPTS):
        await asyncio.sleep(ACCOUNT_INFO_POLL_INTERVAL_SECONDS)
        try:
            latest = profile_account_info(await client.get_m3u_profile(account_id, profile_id))
        except Exception as e:  # noqa: BLE001 - keep the last reading; never log the text
            logger.info("[M3U] Read-back of profile %s failed: %s", profile_id, type(e).__name__)
            continue
        if latest is not None:
            info = latest
            if latest["refreshed_at"] and latest["refreshed_at"] != before:
                status = "updated"
                break
    logger.info("[M3U] Account info refresh of profile %s: %s", profile_id, status)
    return journal_residue.respond({
        "status": status,
        "requested_at": requested_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "account_id": account_id,
        "account_name": account.get("name") if isinstance(account.get("name"), str) else None,
        "profile": info,
    }, [journaled], context=f"account info refresh of profile {profile_id}", log_tag="M3U")


@router.delete("/accounts/{account_id}")
async def delete_m3u_account(
    account_id: int, delete_groups: bool = True, _admin=RequireAdminIfEnabled,
):
    """Delete an M3U account and optionally its associated channel groups.

    Args:
        account_id: The M3U account ID to delete
        delete_groups: If True (default), also delete orphaned channel groups
                       (groups not referenced by any other M3U account)
    """
    logger.debug("[M3U] DELETE /api/m3u/accounts/%s - delete_groups=%s", account_id, delete_groups)
    client = get_client()
    try:
        # Get account info before deleting (includes channel_groups)
        start = time.time()
        account = await client.get_m3u_account(account_id)
        account_name = account.get("name", "Unknown")

        # Extract channel group IDs associated with this M3U account
        channel_group_ids = []
        shared_group_ids = set()
        if delete_groups:
            for group_setting in account.get("channel_groups", []):
                group_id = group_setting.get("channel_group")
                if group_id:
                    channel_group_ids.append(group_id)
            logger.info("[M3U] M3U account '%s' has %s associated channel groups", account_name, len(channel_group_ids))

            # Check which groups are shared with other M3U accounts
            if channel_group_ids:
                all_accounts = await client.get_m3u_accounts()
                group_id_set = set(channel_group_ids)
                for other_account in all_accounts:
                    if other_account.get("id") == account_id:
                        continue
                    for gs in other_account.get("channel_groups", []):
                        gid = gs.get("channel_group")
                        if gid in group_id_set:
                            shared_group_ids.add(gid)
                if shared_group_ids:
                    logger.info("[M3U] %s groups shared with other accounts, will not delete: %s",
                                len(shared_group_ids), sorted(shared_group_ids))

        # Delete the M3U account first
        await client.delete_m3u_account(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Deleted M3U account %s in %.1fms", account_id, elapsed_ms)

        # Invalidate caches - streams from this M3U are now gone
        cache = get_cache()
        streams_cleared = cache.invalidate_prefix("streams:")
        groups_cleared = cache.invalidate("channel_groups")
        logger.info("[M3U] Invalidated cache after M3U deletion: %s stream entries, channel_groups=%s", streams_cleared, groups_cleared)

        # Bead qbd8j: Database Cleanup always keeps an account's newest change
        # snapshot (its change-detection baseline), so a deleted account's
        # snapshots would never age out. Remove them all here, after the
        # upstream delete succeeded. Best-effort: the account is already gone,
        # so a failure is logged rather than failing the response.
        _delete_account_snapshots(account_id)

        # Only delete orphaned groups (not referenced by any other account)
        deleted_groups = []
        failed_groups = []
        skipped_groups = []
        if delete_groups and channel_group_ids:
            for group_id in channel_group_ids:
                if group_id in shared_group_ids:
                    skipped_groups.append(group_id)
                    logger.info("[M3U] Skipped deletion of shared channel group %s", group_id)
                    continue
                try:
                    await client.delete_channel_group(group_id)
                    deleted_groups.append(group_id)
                    logger.info("[M3U] Deleted orphaned channel group %s (was associated with M3U '%s')", group_id, account_name)
                except Exception as group_err:
                    # Group might have channels or other issues - log but don't fail
                    failed_groups.append({
                        "id": group_id,
                        "error": group_delete_failure_detail(
                            group_err, group_id,
                            group_name=await read_group_name(client, group_id),
                        ),
                    })
                    logger.warning(
                        "[M3U] Failed to delete channel group %s: %s",
                        group_id, redact_log_diagnostic(str(group_err)),
                    )

        # Clean up linked_m3u_accounts in settings
        linked_settings_cleanup_failed = False
        try:
            settings = get_settings()
            if settings.linked_m3u_accounts:
                cleaned = []
                for link_group in settings.linked_m3u_accounts:
                    filtered = [aid for aid in link_group if aid != account_id]
                    # Only keep groups with 2+ accounts
                    if len(filtered) >= 2:
                        cleaned.append(filtered)
                if cleaned != settings.linked_m3u_accounts:
                    updated_settings = settings.model_copy(
                        update={"linked_m3u_accounts": cleaned}, deep=True
                    )
                    save_settings(updated_settings)
                    logger.info("[M3U] Cleaned up linked_m3u_accounts after deleting account %s", account_id)
        except MCPApiKeyStorageError as settings_err:
            linked_settings_cleanup_failed = True
            logger.error(
                "[M3U] Account %s was deleted, but linked-settings cleanup was "
                "refused (%s); the DELETE must not be retried",
                account_id,
                type(settings_err).__name__,
            )
        except Exception as settings_err:
            linked_settings_cleanup_failed = True
            logger.error(
                "[M3U] Account %s was deleted, but linked-settings cleanup "
                "failed (%s); the DELETE must not be retried",
                account_id,
                type(settings_err).__name__,
            )

        # Log to journal
        journaled = journal.log_entry(
            category="m3u",
            action_type="delete",
            entity_id=account_id,
            entity_name=account_name,
            description=f"Deleted M3U account '{account_name}'" +
                       (f" and {len(deleted_groups)} orphaned channel groups" if deleted_groups else "") +
                       (f" (kept {len(skipped_groups)} shared groups)" if skipped_groups else "") +
                       ("; linked-settings cleanup failed and the DELETE must not be retried" if linked_settings_cleanup_failed else ""),
            before_value={
                "name": account_name,
                "channel_groups": channel_group_ids,
            },
            after_value={
                "deleted_groups": deleted_groups,
                "skipped_groups": skipped_groups,
                "failed_groups": failed_groups,
                "account_deleted": True,
                "linked_settings_cleanup": (
                    "failed" if linked_settings_cleanup_failed else "completed"
                ),
            } if channel_group_ids or linked_settings_cleanup_failed else None,
        )

        result = {
            "status": (
                "deleted_with_cleanup_warning"
                if linked_settings_cleanup_failed
                else "deleted"
            ),
            "deleted_groups": deleted_groups,
            "skipped_groups": skipped_groups,
            "failed_groups": failed_groups,
        }
        if linked_settings_cleanup_failed:
            result.update(
                {
                    "account_deleted": True,
                    "linked_settings_cleanup": "failed",
                    "message": (
                        "The M3U account was deleted, but linked-settings cleanup "
                        "failed. This DELETE must not be retried. Repair settings "
                        "storage, then update linked accounts separately."
                    ),
                }
            )
        return journal_residue.respond(
            result, [journaled], context=f"delete m3u account {account_id}", log_tag="M3U",
        )
    except (HTTPException, MCPApiKeyStorageError):
        raise
    except Exception as e:
        # A missing account id surfaces as an upstream 404 — return 404, not 500
        # (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Delete M3U account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to delete M3U account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# M3U Refresh
# -------------------------------------------------------------------------

@router.post("/refresh")
async def refresh_all_m3u_accounts(_admin=RequireAdminIfEnabled):
    """Trigger refresh for all active M3U accounts.

    Admin-gated with the other M3U writes (bead enhancedchannelmanager-f88y3.10,
    a trade-off): a refresh writes nothing in ECM's tables, but it
    makes Dispatcharr re-fetch every provider playlist against the providers'
    connection limits. The MCP principal passes the gate; the 04c0u.4 matrix
    admits it here for the ``refresh_all_m3u`` tool.
    """
    logger.debug("[M3U-REFRESH] POST /api/m3u/refresh")
    client = get_client()
    start = time.time()
    try:
        result = await client.refresh_all_m3u_accounts()
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[M3U-REFRESH] Triggered refresh for all M3U accounts in %.1fms", elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U-REFRESH] Refresh all M3U accounts rejected by Dispatcharr: %s", redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U-REFRESH] Failed to refresh all M3U accounts: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


def _refresh_trigger_failed_message(account_name: str | None) -> str:
    """The alert text for a refresh that could not be triggered.

    Operator-facing text names the account, never its ID number
    (enhancedchannelmanager-r8noe). When the account's name could not be read
    (the lookup is what failed, or Dispatcharr returned no name) it says so in
    words instead of falling back to the ID.
    """
    if account_name:
        return f"Failed to trigger M3U refresh for '{account_name}'; check server logs for details."
    return (
        "Failed to trigger an M3U refresh; ECM could not read the account's name "
        "from Dispatcharr. Check server logs for details."
    )


@router.post("/refresh/{account_id}")
async def refresh_m3u_account(account_id: int, _admin=RequireAdminIfEnabled):
    """Trigger refresh for a single M3U account.

    Triggers the refresh and spawns a background task to poll for completion.
    Success notification is sent only when refresh actually completes.
    """
    logger.debug("[M3U-REFRESH] POST /api/m3u/refresh/%s", account_id)
    client = get_client()
    # The name the failure alert uses; stays None if the lookup itself fails.
    known_name = None
    try:
        # Get account info and capture initial state for polling
        start = time.time()
        account = await client.get_m3u_account(account_id)
        raw_name = account.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            known_name = raw_name.strip()
        account_name = account.get("name", "Unknown")
        initial_updated = account.get("updated_at") or account.get("last_refresh")

        # Trigger the refresh (returns immediately, refresh happens in background)
        result = await client.refresh_m3u_account(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U-REFRESH] Triggered refresh for account %s in %.1fms", account_id, elapsed_ms)

        # Spawn background task to poll for completion and send notification
        asyncio.create_task(
            _poll_m3u_refresh_completion(
                account_id, account_name, initial_updated,
                initial_status=account.get("status"),
                initial_last_message=account.get("last_message"),
            )
        )

        logger.info("[M3U-REFRESH] Triggered refresh for '%s', polling for completion in background", account_name)
        return result
    except Exception as e:
        # Send error notification for trigger failure
        try:
            await send_alert(
                title="M3U Refresh Failed",
                message=_refresh_trigger_failed_message(known_name),
                notification_type="error",
                source="M3U Refresh",
                metadata={"account_id": account_id, "error": "refresh trigger failed"},
                alert_category="m3u_refresh",
                entity_id=account_id,
            )
        except Exception:
            pass  # Don't fail the request if notification fails
        # A missing account id surfaces as an upstream 404 — return 404, not 500
        # (bd-lq38l.4).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U-REFRESH] Refresh M3U account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U-REFRESH] Failed to refresh M3U account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/accounts/{account_id}/refresh-vod")
async def refresh_m3u_vod(account_id: int, _admin=RequireAdminIfEnabled):
    """Refresh VOD content for an XtreamCodes account."""
    logger.debug("[M3U-REFRESH] POST /api/m3u/accounts/%s/refresh-vod", account_id)
    client = get_client()
    start = time.time()
    try:
        result = await client.refresh_m3u_vod(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.info("[M3U-REFRESH] Triggered VOD refresh for account %s in %.1fms", account_id, elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U-REFRESH] VOD refresh for account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U-REFRESH] Failed to refresh VOD for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# M3U Filters
# -------------------------------------------------------------------------

@router.get("/accounts/{account_id}/filters")
async def get_m3u_filters(account_id: int):
    """Get all filters for an M3U account."""
    logger.debug("[M3U] GET /api/m3u/accounts/%s/filters", account_id)
    client = get_client()
    try:
        start = time.time()
        result = await client.get_m3u_filters(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched filters for account %s in %.1fms", account_id, elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Fetch filters for account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to fetch filters for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/accounts/{account_id}/filters")
async def create_m3u_filter(account_id: int, body: M3UFilterBody, _admin=RequireAdminIfEnabled):
    """Create a new filter for an M3U account."""
    logger.debug("[M3U] POST /api/m3u/accounts/%s/filters", account_id)
    client = get_client()
    try:
        data = body.forwarded()
        start = time.time()
        result = await client.create_m3u_filter(account_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Created filter for account %s in %.1fms", account_id, elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        # An invalid pattern or field is an upstream 400 the operator must see.
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Create filter for account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to create filter for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.put("/accounts/{account_id}/filters/{filter_id}")
async def update_m3u_filter(
    account_id: int, filter_id: int, body: M3UFilterBody, _admin=RequireAdminIfEnabled,
):
    """Update a filter for an M3U account."""
    logger.debug("[M3U] PUT /api/m3u/accounts/%s/filters/%s", account_id, filter_id)
    client = get_client()
    try:
        data = body.forwarded()
        start = time.time()
        result = await client.update_m3u_filter(account_id, filter_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Updated filter %s for account %s in %.1fms", filter_id, account_id, elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Update filter %s for account %s rejected by Dispatcharr: %s",
                filter_id, account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.error("[M3U] Failed to update filter %s for account %s: %s", filter_id, account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/accounts/{account_id}/filters/{filter_id}")
async def delete_m3u_filter(account_id: int, filter_id: int, _admin=RequireAdminIfEnabled):
    """Delete a filter from an M3U account."""
    logger.debug("[M3U] DELETE /api/m3u/accounts/%s/filters/%s", account_id, filter_id)
    client = get_client()
    try:
        start = time.time()
        await client.delete_m3u_filter(account_id, filter_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Deleted filter %s for account %s in %.1fms", filter_id, account_id, elapsed_ms)
        return {"status": "deleted"}
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Delete filter %s for account %s rejected by Dispatcharr: %s",
                filter_id, account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.error("[M3U] Failed to delete filter %s for account %s: %s", filter_id, account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# M3U Profiles
# -------------------------------------------------------------------------

@router.get("/accounts/{account_id}/profiles/")
async def get_m3u_profiles(account_id: int, sees_locators: bool = ResolveIsHumanAdminIfEnabled):
    """Get all profiles for an M3U account, without cached credentials (bead nqob0)."""
    logger.debug("[M3U] GET /api/m3u/accounts/%s/profiles", account_id)
    client = get_client()
    try:
        start = time.time()
        result = await client.get_m3u_profiles(account_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched profiles for account %s in %.1fms", account_id, elapsed_ms)
        return m3u_profiles_read_shape(result, sees_locators=sees_locators)
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Fetch profiles for account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to fetch profiles for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/accounts/{account_id}/profiles/")
async def create_m3u_profile(
    account_id: int,
    body: M3UProfileBody,
    _admin=RequireAdminIfEnabled,
    sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Create a new profile for an M3U account."""
    logger.debug("[M3U] POST /api/m3u/accounts/%s/profiles", account_id)
    client = get_client()
    try:
        data = body.forwarded()
        start = time.time()
        result = await client.create_m3u_profile(account_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Created profile for account %s in %.1fms", account_id, elapsed_ms)
        return m3u_profile_read_shape(result, sees_locators=sees_locators)
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        # A rejected field (search/replace pattern, max_streams) is an upstream
        # 400 the operator must see, not an opaque 500 (ooli5).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Create profile for account %s rejected by Dispatcharr: %s", account_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to create profile for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/accounts/{account_id}/profiles/{profile_id}/")
async def get_m3u_profile(
    account_id: int, profile_id: int, sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Get a specific profile for an M3U account, without cached credentials (bead nqob0)."""
    logger.debug("[M3U] GET /api/m3u/accounts/%s/profiles/%s", account_id, profile_id)
    client = get_client()
    try:
        start = time.time()
        result = await client.get_m3u_profile(account_id, profile_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched profile %s for account %s in %.1fms", profile_id, account_id, elapsed_ms)
        return m3u_profile_read_shape(result, sees_locators=sees_locators)
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Fetch profile %s for account %s rejected by Dispatcharr: %s",
                profile_id, account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.warning(
            "[M3U] Failed to fetch profile %s for account %s: %s",
            profile_id, account_id, redact_log_diagnostic(str(e)),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/accounts/{account_id}/profiles/{profile_id}/")
async def update_m3u_profile(
    account_id: int, profile_id: int, body: M3UProfileBody, _admin=RequireAdminIfEnabled,
    sees_locators: bool = ResolveIsHumanAdminIfEnabled,
):
    """Update a profile for an M3U account."""
    logger.debug("[M3U] PATCH /api/m3u/accounts/%s/profiles/%s", account_id, profile_id)
    client = get_client()
    try:
        data = body.forwarded()
        start = time.time()
        result = await client.update_m3u_profile(account_id, profile_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Updated profile %s for account %s in %.1fms", profile_id, account_id, elapsed_ms)
        return m3u_profile_read_shape(result, sees_locators=sees_locators)
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Update profile %s for account %s rejected by Dispatcharr: %s",
                profile_id, account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.warning(
            "[M3U] Failed to update profile %s for account %s: %s",
            profile_id, account_id, redact_log_diagnostic(str(e)),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/accounts/{account_id}/profiles/{profile_id}/")
async def delete_m3u_profile(account_id: int, profile_id: int, _admin=RequireAdminIfEnabled):
    """Delete a profile from an M3U account."""
    logger.debug("[M3U] DELETE /api/m3u/accounts/%s/profiles/%s", account_id, profile_id)
    client = get_client()
    try:
        start = time.time()
        await client.delete_m3u_profile(account_id, profile_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Deleted profile %s for account %s in %.1fms", profile_id, account_id, elapsed_ms)
        return {"status": "deleted"}
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Delete profile %s for account %s rejected by Dispatcharr: %s",
                profile_id, account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.warning(
            "[M3U] Failed to delete profile %s for account %s: %s",
            profile_id, account_id, redact_log_diagnostic(str(e)),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# M3U Group Settings
# -------------------------------------------------------------------------

def _row_selection_set(cp) -> frozenset:
    """The channel_profile_ids in a custom_properties dict as an int SET (order-
    insensitive; non-ints dropped). Empty set = no/empty selection."""
    if isinstance(cp, dict):
        sel = cp.get("channel_profile_ids")
        if isinstance(sel, list):
            return frozenset(x for x in sel if isinstance(x, int) and not isinstance(x, bool))
    return frozenset()


def _compute_changed_selections(edited_rows, before_groups):
    """gid -> desired selection SET for groups whose selection GENUINELY changed
    this save (present->different, present->absent, or absent->present).

    Blocker B1 (data loss): ``edited_rows`` are POST-MERGE rows whose
    ``custom_properties`` are ALWAYS a dict, so we diff the NEW vs PRIOR
    (``before_groups``) selection as SETS — a field-only edit (unchanged, incl.
    absent->absent) is NOT included, so it can never clear a sibling's untouched
    selection. Empty set value == propagate a CLEAR."""
    desired: dict[int, frozenset] = {}
    for gs in edited_rows:
        if not isinstance(gs, dict):
            continue
        gid = gs.get("channel_group")
        if gid is None:
            continue
        new_set = _row_selection_set(gs.get("custom_properties"))
        old_set = _row_selection_set((before_groups.get(gid) or {}).get("custom_properties"))
        if new_set == old_set:
            continue
        desired[gid] = new_set
    return desired


def _refuse_locked_account_group_write(account) -> None:
    """Refuse a group-settings write aimed at Dispatcharr's locked 'custom' account.

    Dispatcharr accepts a group-settings PATCH on it (200), but its rows only
    mark groups as user-owned; settings written there do nothing a provider
    acts on (bead enhancedchannelmanager-dfg1k).
    """
    if is_locked_m3u_account(account):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{name_phrase(account, 'M3U account')} is Dispatcharr's locked "
                "account for custom streams and groups. It serves no provider "
                "groups, so ECM does not change its group settings."
            ),
        )


async def _cascade_to_siblings(client, primary_account_id, desired, all_accounts):
    """Write the changed selection into every SIBLING account row (the primary
    account is written separately, under the SAME lock, by the caller). NO lock
    here — the caller holds the effective-group locks. Best-effort per sibling.

    Returns ``(error_str_or_None, changed_ids, failed_ids)`` — ``changed_ids``
    are the sibling accounts whose row WAS mutated (finding 4: the caller must
    report/journal these truthfully, never claim 'no write' when a sibling
    actually changed); ``failed_ids`` are the accounts whose PATCH raised."""
    changed = []
    failures = []
    for acct in all_accounts:
        aid = acct.get("id")
        if aid is None or aid == primary_account_id:
            continue  # primary written by the caller under the same lock
        if is_locked_m3u_account(acct):
            continue  # Dispatcharr's locked 'custom' account is not a provider (dfg1k)
        sibling_rows = []
        for row in acct.get("channel_groups", []):
            gid = row.get("channel_group")
            if gid not in desired:
                continue
            new_cp = dict(row.get("custom_properties") or {})
            sel = desired[gid]
            if sel:
                if _row_selection_set(new_cp) == sel:
                    continue  # already in sync (set-compare) — skip no-op
                new_cp["channel_profile_ids"] = sorted(sel)
            else:
                if "channel_profile_ids" not in new_cp:
                    continue  # already absent — nothing to clear
                new_cp.pop("channel_profile_ids", None)
            new_cp.pop("_ecm_channel_profile_conflict", None)  # ECM-synthetic
            sibling_rows.append(
                merge_group_settings_row(row, {"channel_group": gid, "custom_properties": new_cp})
            )
        if not sibling_rows:
            continue
        try:
            await client.update_m3u_group_settings(aid, {"group_settings": sibling_rows})
            changed.append(aid)
            logger.info(
                "[M3U] enforced-global: propagated selection to account %s (%d group row(s))",
                aid, len(sibling_rows),
            )
        except Exception as e:  # noqa: BLE001 - best-effort per sibling
            logger.warning("[M3U] enforced-global propagation to account %s failed: %s", aid, redact_log_diagnostic(str(e)))
            failures.append(aid)
    # Operator-facing: names, not ID numbers (enhancedchannelmanager-78qyx).
    err = (
        f"{len(failures)} sibling account(s) not updated: "
        f"{', '.join(_account_names_for(all_accounts, failures))}"
    ) if failures else None
    return err, changed, failures


class _PrimaryClearRejected(Exception):
    """The primary's CLEAR write failed after sibling accounts were cleared.

    Raised by :func:`_apply_enforced_global_save` so the route can report and
    journal the siblings that already changed (enhancedchannelmanager-tkx0i)
    instead of letting the primary's error escape as if nothing had happened.
    The original error is ``__cause__``.
    """

    def __init__(self, cleared_ids: list, cleared_names: list[str]):
        super().__init__("primary group-settings clear rejected after sibling clears")
        self.cleared_ids = cleared_ids
        self.cleared_names = cleared_names


def _account_names_for(accounts, account_ids) -> list[str]:
    """Quoted names for ``account_ids`` from an account list, in that order.

    Operator-facing text names accounts, never ID numbers: an account with no
    usable name is counted in words instead.
    """
    by_id = {a.get("id"): a for a in accounts if isinstance(a, dict)}
    names = []
    unnamed = 0
    for aid in account_ids:
        name = (by_id.get(aid) or {}).get("name")
        if isinstance(name, str) and name.strip():
            names.append(f"'{name.strip()}'")
        else:
            unnamed += 1
    if unnamed:
        names.append(
            "1 account whose name could not be read" if unnamed == 1
            else f"{unnamed} accounts whose names could not be read"
        )
    return names


async def _apply_enforced_global_save(
    client, primary_account_id, data, edited_rows, before_groups, all_settings,
):
    """Enforced-global save (GH #720 Part B / policy decision). Finding 3: the
    PRIMARY account PATCH and the sibling cascade are performed while holding the
    changed groups' per-effective-group locks (shared with reconcile + normalize,
    acquired in sorted order), so two concurrent SAME-PROCESS opposing saves
    serialize to last-writer-wins.

    HONEST GUARANTEE: the sibling cascade is a SEQUENCE of independent remote
    PATCHes, NOT a single atomic transaction. Serialization is IN-PROCESS only;
    cross-process concurrent saves are out of scope (bead nq3ed).

    CLEAR ORDERING (Round-9, DBA proposal — closes the resurrect WITHOUT
    tombstones): when a genuine CLEAR is present (a group whose selection went
    present -> empty), the AUTHORITATIVE PRIMARY is cleared LAST — siblings are
    cleared FIRST (from a fresh-under-lock account read that must be non-empty and
    contain the primary, else fail closed), and if ANY sibling clear fails we
    ABORT BEFORE clearing the primary. So the PRIMARY is NEVER cleared on a
    failure — no primary-cleared + stale-sibling state the collapse winner could
    re-elect and RESURRECT. NOTE the abort is NOT all-or-nothing: an earlier
    sibling may already have been cleared before a later one failed. That partial
    mutation is reported truthfully (503 naming cleared + failed accounts) and the
    cleared siblings are JOURNALED; the primary still carries the selection, so
    the next normalize sweep re-fills those cleared siblings from it, self-healing
    back to the prior selection until the operator re-saves.

    Returns ``(primary_result, propagation_error, applied, changed_siblings,
    changed_sibling_names)``. ``applied`` is False when a clear was ABORTED
    before the primary write (the primary keeps its selection).
    ``changed_siblings`` are the sibling accounts whose row WAS mutated before
    the abort — the caller journals them and reports the truthful partial
    (finding 4), never "no write" when a sibling changed.
    ``changed_sibling_names`` are the same accounts as quoted names for the
    operator-facing text (enhancedchannelmanager-78qyx)."""
    from services.profile_reconcile import resolve_effective_master_group_id

    desired = _compute_changed_selections(edited_rows, before_groups)
    eff_gids = {resolve_effective_master_group_id(all_settings, gid) for gid in desired}
    has_clear = any(len(sel) == 0 for sel in desired.values())

    # Read the account list BEFORE the lock (writes happen under it).
    all_accounts = []
    account_err = None
    if desired:
        try:
            all_accounts = await client.get_m3u_accounts()
        except Exception as e:  # noqa: BLE001
            logger.warning("[M3U] enforced-global: could not list accounts: %s", redact_log_diagnostic(str(e)))
            account_err = "account list unavailable"
        if not isinstance(all_accounts, list):
            all_accounts = []

    async with acquire_effective_group_locks(eff_gids):
        if has_clear:
            # Finding 5: a CLEAR requires a VALID fresh account list read UNDER
            # the lock. A malformed (None/non-list) or raised result -> FAIL
            # CLOSED (no primary clear, no writes, no journal) — never clear the
            # authoritative primary without having verified/updated the siblings.
            try:
                fresh = await client.get_m3u_accounts()
            except Exception as e:  # noqa: BLE001 - fail closed
                logger.warning("[M3U] enforced-global clear: fresh account read FAILED: %s", redact_log_diagnostic(str(e)))
                return None, "account list unavailable; clear NOT applied", False, [], []
            if not isinstance(fresh, list):
                logger.warning("[M3U] enforced-global clear: fresh account read malformed (%r)", type(fresh))
                return None, "account list unavailable (malformed); clear NOT applied", False, [], []
            # An EMPTY list — or any list that OMITS the account being edited — is a
            # detectably-INVALID enumeration (degraded/truncated upstream), NOT a
            # plausible-but-stale one: iterating it would clear the authoritative
            # primary while real, unenumerated siblings still hold the selection and
            # RESURRECT it on the next collapse/sweep. Require the primary to be
            # present (a non-empty list that contains it) or FAIL CLOSED.
            fresh_ids = {a.get("id") for a in fresh if isinstance(a, dict)}
            if primary_account_id not in fresh_ids:
                logger.warning(
                    "[M3U] enforced-global clear: fresh account list omits primary %s "
                    "(size=%d) — failing closed", primary_account_id, len(fresh),
                )
                return None, ("account list incomplete (primary account absent); "
                              "clear NOT applied"), False, [], []
            all_accounts = fresh

            # Siblings FIRST; abort BEFORE the primary if ANY sibling clear fails.
            sibling_err, changed, failed = await _cascade_to_siblings(
                client, primary_account_id, desired, all_accounts
            )
            if sibling_err:
                # Finding 4 (honesty): the `changed` siblings WERE mutated — do
                # NOT claim "no write / preserved". Report the TRUTHFUL partial;
                # the primary is NOT cleared (no resurrection), and the caller
                # journals the siblings that actually changed. State is safe: the
                # next normalize sweep re-fills the cleared siblings from the
                # still-selected primary, converging back to the old selection.
                # Operator-facing: names, not ID numbers (78qyx); the log
                # line keeps the IDs.
                changed_names = _account_names_for(all_accounts, changed)
                failed_names = ", ".join(_account_names_for(all_accounts, failed))
                primary_name = ", ".join(_account_names_for(all_accounts, [primary_account_id]))
                if changed:
                    detail = (f"partially applied: cleared on {', '.join(changed_names)}, "
                              f"failed on {failed_names} — {primary_name} NOT cleared; "
                              f"re-save to complete")
                else:
                    detail = (f"NOT saved: failed to clear on {failed_names} — "
                              f"{primary_name} NOT cleared; retry")
                logger.warning(
                    "[M3U] enforced-global clear ABORTED before primary write "
                    "(cleared %s, failed %s): %s", changed, failed, detail,
                )
                return None, detail, False, changed, changed_names
            # All siblings cleared — now clear the AUTHORITATIVE primary LAST.
            # Clearing it first would reopen the resurrection hole above, and
            # Dispatcharr has no dry run to validate against, so a rejection
            # here is reported with the siblings it leaves cleared (tkx0i).
            # The primary keeps its selection, so the next normalize sweep
            # re-fills them unless the operator re-saves.
            try:
                result = await client.update_m3u_group_settings(primary_account_id, data)
            except Exception as e:
                if not changed:
                    raise
                raise _PrimaryClearRejected(
                    changed, _account_names_for(all_accounts, changed),
                ) from e
            return result, None, True, changed, []

        # SET (or non-clear) change: primary FIRST under the lock, then cascade.
        result = await client.update_m3u_group_settings(primary_account_id, data)
        propagation_error = account_err
        if desired and all_accounts:
            sibling_err, _changed, _failed = await _cascade_to_siblings(
                client, primary_account_id, desired, all_accounts
            )
            propagation_error = propagation_error or sibling_err
        return result, propagation_error, True, [], []


def _primary_clear_rejected_response(
    account_id: int, account_name: str, rejected: _PrimaryClearRejected,
) -> HTTPException:
    """Journal the siblings a failed CLEAR left cleared and build the error (tkx0i).

    The status and reason are the primary's own error through the shared
    upstream policy; any other fault (Dispatcharr 5xx, network, ECM-internal)
    answers 503 with fixed text, as the sibling-failure partial clear does. The
    detail then names, by name, the accounts already cleared. The Journal row
    has the shape the sibling-failure partial clear already writes.
    """
    error = rejected.__cause__ or rejected
    mapped = upstream_http_exception(error)
    if mapped is not None:
        logger.warning(
            "[M3U] Group settings for account %s rejected by Dispatcharr after clearing "
            "sibling account(s) %s: %s",
            account_id, rejected.cleared_ids, redact_log_diagnostic(str(error)),
        )
        status_code, reason, headers = mapped.status_code, mapped.detail, mapped.headers
    else:
        logger.error(
            "[M3U] Failed to clear group settings for account %s after clearing sibling "
            "account(s) %s: %s",
            account_id, rejected.cleared_ids, redact_exception(error),
        )
        # Not 500: the global handler blanks every 500 detail, which would hide
        # the cleared accounts. 503 matches the sibling-failure partial clear.
        status_code, headers = 503, None
        reason = "Saving this account's group settings failed; see the ECM log for details."
    cleared = ", ".join(rejected.cleared_names)
    if not str(reason).rstrip().endswith((".", "!", "?")):
        reason = f"{reason}."
    journaled = journal_residue.note(
        journal.log_entry(
            category="m3u",
            action_type="update",
            entity_id=account_id,
            entity_name=account_name,
            description=(
                f"Partial channel-profile CLEAR — cleared on {cleared} before the save "
                f"of '{account_name}' failed; '{account_name}' NOT cleared (re-save to complete)"
            ),
            before_value={"aborted": True},
            after_value={"cleared_siblings": rejected.cleared_ids},
        ),
        kind=journal_residue.MUTATION,
        context=f"partial profile clear account {account_id}",
        log_tag="M3U",
    )
    detail = (
        f"{reason} Before this failed, the channel-profile selection had already been "
        f"cleared on {cleared}. This account keeps its selection; fix the problem and "
        f"re-save to complete the change."
    )
    if not journaled:
        detail += (" The Journal row naming the accounts already cleared could not be "
                   "written; see the ECM log.")
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


@router.patch(
    "/accounts/{account_id}/group-settings", response_model=M3UGroupSettingsSaveResponse,
)
async def update_m3u_group_settings(
    account_id: int, body: M3UGroupSettingsBody, _admin=RequireAdminIfEnabled,
):
    """Update group settings for an M3U account."""
    logger.debug("[M3U] PATCH /api/m3u/accounts/%s/group-settings", account_id)
    client = get_client()
    # Journal results for the 200 body's journalRowsUnwritten (bead ftidn).
    settings_journaled: list = []
    try:
        # Get account info and current group settings before update
        start = time.time()
        account = await client.get_m3u_account(account_id)
        _refuse_locked_account_group_write(account)
        account_name = account.get("name", "Unknown")
        # Store full settings for each group (all auto-sync related fields)
        before_groups = {}
        current_rows = {}
        for g in account.get("channel_groups", []):
            current_rows[g.get("channel_group")] = g
            before_groups[g.get("channel_group")] = {
                "enabled": g.get("enabled"),
                "auto_channel_sync": g.get("auto_channel_sync"),
                "auto_sync_channel_start": g.get("auto_sync_channel_start"),
                "auto_sync_channel_end": g.get("auto_sync_channel_end"),
                "custom_properties": g.get("custom_properties"),
            }

        # Get channel groups for name lookup
        channel_groups = await client.get_channel_groups()
        group_name_map = {g["id"]: g["name"] for g in channel_groups}

        data = body.forwarded()
        # Dispatcharr's group-settings upsert is full-row: complete every
        # (possibly partial) incoming row from the group's current stored
        # state before forwarding, so omitted fields are never reset
        # (bead enhancedchannelmanager-igqcy).
        incoming_settings = data.get("group_settings")
        # Blocker 1: channel_profile_ids is canonically a list of INTEGERS.
        # Coerce numeric strings (legacy modal builds) to int and REJECT any
        # non-integer with 422 — never silently drop (a dropped id reads as a
        # clear). Normalizes the payload in place so Dispatcharr + the cascade
        # store ints.
        if isinstance(incoming_settings, list):
            for gs in incoming_settings:
                if not isinstance(gs, dict):
                    continue
                cp = gs.get("custom_properties")
                if not isinstance(cp, dict) or cp.get("channel_profile_ids") is None:
                    continue
                raw_ids = cp.get("channel_profile_ids")
                if not isinstance(raw_ids, list):
                    raise HTTPException(
                        status_code=422,
                        detail="channel_profile_ids must be a list of integers",
                    )
                coerced_ids = []
                for pid in raw_ids:
                    c = coerce_profile_id(pid)
                    if c is None:
                        raise HTTPException(
                            status_code=422,
                            detail=f"channel_profile_ids must be integers; got {pid!r}",
                        )
                    coerced_ids.append(c)
                cp["channel_profile_ids"] = coerced_ids
        if isinstance(incoming_settings, list):
            data = {
                **data,
                "group_settings": [
                    merge_group_settings_row(
                        current_rows.get(gs.get("channel_group")), gs
                    )
                    if isinstance(gs, dict) else gs
                    for gs in incoming_settings
                ],
            }
        # GH #720 Part B (bead y3m6o, decision 3a): instant apply on save.
        # Best-effort — a reconcile failure must not fail the save — but the
        # per-group OUTCOME is returned in the response so the modal can warn on
        # an incomplete apply (#9).
        profile_apply_summary: list[dict] = []
        # Whether we ACTUALLY wrote group settings to Dispatcharr. The journal
        # (the operator's recovery breadcrumb — snapshot restore does NOT revert
        # group settings) must only record changes that were applied, so the
        # fail-closed no-write path below must NOT emit a phantom entry.
        save_applied = False
        edited_gids = [
            gs.get("channel_group")
            for gs in (data.get("group_settings") or [])
            if isinstance(gs, dict) and gs.get("channel_group") is not None
        ]
        # Group settings for the enforced-global lock keys (override resolution
        # does not depend on the profile selection, so a pre-save fetch is fine).
        # Finding D: which groups' SELECTION genuinely changes this save (only
        # those need the shared lock; a field-only edit does not).
        changed_selections = (
            _compute_changed_selections(data.get("group_settings") or [], before_groups)
            if edited_gids else {}
        )
        settings_for_apply = None
        if edited_gids:
            try:
                settings_for_apply = await client.get_all_m3u_group_settings()
            except Exception as e:
                # Blocker 3b: a SETUP failure must NOT leave the summary empty
                # (an empty summary reads as a clean no-op) — emit an error entry.
                logger.warning("[M3U] group-settings fetch for apply failed: %s", redact_log_diagnostic(str(e)))
                profile_apply_summary.append({
                    "status": "error", "group_id": None,
                    "error": "the channel-profile apply could not read group settings; retry the save.",
                })

        if settings_for_apply is not None:
            # Finding 3: the PRIMARY account PATCH and the enforced-global sibling
            # cascade run while holding the changed groups' per-effective-group
            # locks, so two concurrent SAME-PROCESS opposing saves serialize to
            # last-writer-wins. (The cascade is sequential remote PATCHes, not a
            # single atomic transaction; an incomplete propagation is surfaced
            # below. Cross-process saves are not serialized — bead nq3ed.)
            result, propagation_error, applied, clear_changed_siblings, cleared_names = (
                await _apply_enforced_global_save(
                    client, account_id, data, data.get("group_settings") or [],
                    before_groups, settings_for_apply,
                )
            )
            save_applied = applied
            if not applied:
                # DATA-INTEGRITY: a CLEAR was aborted BEFORE the primary write
                # (a sibling clear failed, OR the fresh account list was
                # unavailable/malformed — finding 5 fail-closed). The primary was
                # NOT cleared (prior selection preserved, no resurrection).
                #
                # Finding 4 (TRUTHFUL partial): some siblings MAY already have
                # been cleared before the abort. Do NOT claim "nothing changed" —
                # journal the siblings that ACTUALLY changed (the operator's
                # recovery breadcrumb) and return a 503 whose detail names the
                # partial outcome + the re-save recovery action. When zero
                # siblings changed (fail-closed before any write, finding 5),
                # there is nothing to journal.
                partial_clear_journaled = True
                if clear_changed_siblings:
                    partial_clear_journaled = journal_residue.note(journal.log_entry(
                        category="m3u",
                        action_type="update",
                        entity_id=account_id,
                        entity_name=account_name,
                        # Names, not ID numbers (78qyx); after_value keeps the IDs.
                        description=(
                            "Partial channel-profile CLEAR — cleared on "
                            f"{', '.join(cleared_names)} before aborting; "
                            f"'{account_name}' NOT cleared (re-save to complete)"
                        ),
                        before_value={"aborted": True},
                        after_value={"cleared_siblings": clear_changed_siblings},
                    ),
                        kind=journal_residue.MUTATION,
                        context=f"partial profile clear account {account_id}",
                        log_tag="M3U",
                    )
                # The detail is a string, so the lost breadcrumb is said in
                # words rather than as a field (bead ftidn).
                raise HTTPException(
                    status_code=503,
                    detail=(f"The channel-profile selection was NOT fully cleared "
                            f"({propagation_error}). The authoritative account keeps its "
                            f"selection; please re-save to complete the change."
                            + ("" if partial_clear_journaled else
                               " The Journal row naming the accounts already cleared "
                               "could not be written; see the ECM log.")),
                )
            if propagation_error:
                # Finding 3 (A) + B4: an INCOMPLETE propagation — including an
                # incomplete CLEAR — must be surfaced honestly and name the
                # affected account(s) + the recovery action, NOT a silent
                # success. (A stale sibling that a clear failed to reach can be
                # re-elected by the collapse winner and RESURRECT the old
                # selection on a later sweep — the durable auto-heal for that is
                # deferred to bead nq3ed; here we make the incomplete apply
                # visible so the operator can retry.)
                profile_apply_summary.append({
                    "status": "error", "group_id": None,
                    "error": (
                        f"the profile selection was saved on this account but could NOT be "
                        f"propagated to all M3U accounts ({propagation_error}). Re-save "
                        f"from the listed account(s) to complete the change."
                    ),
                })

            # Reconcile channel membership. Re-fetch POST-save so a just-ADDED
            # selection (absent->present) is a reconcile target; the reconcile
            # itself also revalidates under its lock (Should-Fix 2).
            try:
                from services.profile_reconcile import (
                    reconcile_group_profiles,
                    resolve_save_reconcile_targets,
                    _resolve_live_rule_ids,
                )
                try:
                    fresh_settings = await client.get_all_m3u_group_settings()
                except Exception:  # noqa: BLE001 - fall back to the pre-save view
                    fresh_settings = settings_for_apply
                live_rule_ids = await _resolve_live_rule_ids()
                for gid in resolve_save_reconcile_targets(fresh_settings, edited_gids):
                    # Per-group isolation (Should-Fix 7).
                    try:
                        outcome = await reconcile_group_profiles(
                            client, fresh_settings, gid, live_rule_ids=live_rule_ids,
                            settings_provider=client.get_all_m3u_group_settings,
                        )
                        profile_apply_summary.append(outcome)
                    except Exception as e:  # noqa: BLE001 - isolate per group
                        logger.warning(
                            "[M3U] Profile reconcile for group %s failed: %s", gid, redact_log_diagnostic(str(e))
                        )
                        profile_apply_summary.append({
                            "status": "error", "group_id": gid,
                            "error": "the channel-profile reconcile for this group failed; retry the save.",
                        })
            except Exception as e:
                logger.warning("[M3U] Profile reconcile after group-settings save failed: %s", redact_log_diagnostic(str(e)))
                profile_apply_summary.append({
                    "status": "error", "group_id": None,
                    "error": "the channel-profile apply failed; retry the save.",
                })
        elif changed_selections:
            # Finding D + Round-9 B1 (FAIL CLOSED): a selection CHANGE but the
            # lock keys are unresolvable (group-settings fetch failed) — do NOT
            # perform the unlocked primary write (could clobber a concurrent
            # mutation), and do NOT return 200 (nothing was saved, so it must not
            # read as success in the UI). Return a RETRYABLE 503 carrying the
            # recovery hint; the operator retries. No write, no journal entry.
            logger.warning(
                "[M3U] account %s: lock keys unresolvable — failing closed on the "
                "selection change (no write, HTTP 503)", account_id,
            )
            raise HTTPException(
                status_code=503,
                detail=("The channel-profile selection was NOT saved — Dispatcharr "
                        "group settings were unavailable, so the change could not be "
                        "applied safely. Please retry the save."),
            )
        else:
            # No selection change (field-only edit, or no edited groups) — safe to
            # save the group settings without the enforced-global lock.
            result = await client.update_m3u_group_settings(account_id, data)
            save_applied = True

        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Updated group settings for account %s in %.1fms", account_id, elapsed_ms)

        # Log to journal - compare before/after states for all settings. Gated on
        # save_applied so the fail-closed NO-WRITE path never emits a phantom
        # "Updated group settings" entry (the journal is the operator's recovery
        # breadcrumb and must record only changes actually applied to Dispatcharr).
        group_settings = data.get("group_settings", []) if save_applied else []
        if group_settings:
            enabled_names = []
            disabled_names = []
            auto_sync_enabled_names = []
            auto_sync_disabled_names = []
            start_channel_changed = []
            end_channel_changed = []
            settings_changed_names = []
            changed_groups = []

            for gs in group_settings:
                channel_group_id = gs.get("channel_group")
                before = before_groups.get(channel_group_id, {})
                group_name = group_name_map.get(channel_group_id, f"Group {channel_group_id}")

                changes_for_group = {}

                # Check enabled change
                new_enabled = gs.get("enabled")
                old_enabled = before.get("enabled")
                if old_enabled is not None and new_enabled != old_enabled:
                    if new_enabled:
                        enabled_names.append(group_name)
                    else:
                        disabled_names.append(group_name)
                    changes_for_group["enabled"] = {"was": old_enabled, "now": new_enabled}

                # Check auto_channel_sync change
                new_auto_sync = gs.get("auto_channel_sync")
                old_auto_sync = before.get("auto_channel_sync")
                if old_auto_sync is not None and new_auto_sync != old_auto_sync:
                    if new_auto_sync:
                        auto_sync_enabled_names.append(group_name)
                    else:
                        auto_sync_disabled_names.append(group_name)
                    changes_for_group["auto_channel_sync"] = {"was": old_auto_sync, "now": new_auto_sync}

                # Check auto_sync_channel_start change
                new_start = gs.get("auto_sync_channel_start")
                old_start = before.get("auto_sync_channel_start")
                if old_start != new_start:
                    start_channel_changed.append(f"{group_name} ({old_start} → {new_start})")
                    changes_for_group["auto_sync_channel_start"] = {"was": old_start, "now": new_start}

                # Check auto_sync_channel_end change (Dispatcharr v0.25.0+)
                new_end = gs.get("auto_sync_channel_end")
                old_end = before.get("auto_sync_channel_end")
                if old_end != new_end:
                    end_channel_changed.append(f"{group_name} ({old_end} → {new_end})")
                    changes_for_group["auto_sync_channel_end"] = {"was": old_end, "now": new_end}

                # Check custom_properties change
                # Normalize empty dict and None to be equivalent
                new_custom = gs.get("custom_properties")
                old_custom = before.get("custom_properties")
                # Treat empty dict {} as equivalent to None
                new_custom_normalized = new_custom if new_custom else None
                old_custom_normalized = old_custom if old_custom else None
                if old_custom_normalized != new_custom_normalized:
                    settings_changed_names.append(group_name)
                    changes_for_group["custom_properties"] = {"was": old_custom, "now": new_custom}

                if changes_for_group:
                    changed_groups.append({
                        "channel_group": channel_group_id,
                        "name": group_name,
                        "changes": changes_for_group,
                    })

            if changed_groups:
                changes = []
                if enabled_names:
                    changes.append(f"Enabled: {', '.join(enabled_names)}")
                if disabled_names:
                    changes.append(f"Disabled: {', '.join(disabled_names)}")
                if auto_sync_enabled_names:
                    changes.append(f"Auto-sync on: {', '.join(auto_sync_enabled_names)}")
                if auto_sync_disabled_names:
                    changes.append(f"Auto-sync off: {', '.join(auto_sync_disabled_names)}")
                if start_channel_changed:
                    changes.append(f"Start channel: {', '.join(start_channel_changed)}")
                if end_channel_changed:
                    changes.append(f"End channel: {', '.join(end_channel_changed)}")
                if settings_changed_names:
                    changes.append(f"Settings: {', '.join(settings_changed_names)}")

                # Only include before state for groups that actually changed
                changed_group_ids = {g["channel_group"] for g in changed_groups}
                before_changed_only = {
                    gid: {**before_groups[gid], "name": group_name_map.get(gid, f"Group {gid}")}
                    for gid in changed_group_ids
                    if gid in before_groups
                }

                settings_journaled.append(journal.log_entry(
                    category="m3u",
                    action_type="update",
                    entity_id=account_id,
                    entity_name=account_name,
                    description=f"Updated group settings - {'; '.join(changes)}",
                    before_value=before_changed_only,
                    after_value=changed_groups,
                ))

        # #9: surface the per-group profile-apply outcome in the 200 body so the
        # modal can warn on an incomplete apply (partial_failure/degraded or a
        # cross-account conflict) instead of a plain success. Additive — never
        # fails the PATCH; empty when no group carried a selection.
        return journal_residue.respond(
            _group_settings_save_response(result, profile_apply_summary), settings_journaled,
            context=f"update group settings account {account_id}", log_tag="M3U",
        )
    except HTTPException:
        # Deliberate validation rejections (e.g. 422 non-integer
        # channel_profile_ids) must reach the client, not be masked as 500.
        raise
    except _PrimaryClearRejected as rejected:
        raise _primary_clear_rejected_response(account_id, account_name, rejected) from rejected
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        # Dispatcharr's group-settings field errors (the bead's original case)
        # reach the caller as a 400 with the safe detail (ooli5).
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning(
                "[M3U] Group settings for account %s rejected by Dispatcharr: %s",
                account_id, redact_log_diagnostic(str(e)),
            )
            raise mapped
        logger.error("[M3U] Failed to update group settings for account %s: %s", account_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


class GroupAutoSyncToggleRequest(BaseModel):
    """Body for the guided-setup auto_channel_sync toggle (ti939.3.4)."""
    channel_group_id: int
    auto_channel_sync: bool
    # The API-level confirm gate: the UI may only send confirm=true from its
    # confirmation dialog. Defaults to False so the toggle can NEVER happen
    # as a side effect of some other flow forgetting the field.
    confirm: bool = False


@router.post("/accounts/{account_id}/group-auto-sync-toggle")
async def toggle_group_auto_sync(
    account_id: int,
    request: GroupAutoSyncToggleRequest,
    _admin=RequireAdminIfEnabled,
):
    """Guided setup: toggle ONE group's ``auto_channel_sync`` (bead ti939.3.4).

    The Event Sync rule editor's pre-flight surfaces a misconfigured group —
    master with auto-sync OFF, or a secondary with it ON — and offers a
    one-click fix that lands here. Hard constraints (security, locked at
    planning):

    * **Explicit, separately confirmed operator action.** ``confirm: true``
      is required — the UI sends it only from its own confirmation dialog
      stating exactly what will change and why. This endpoint is NEVER
      called as a side effect of saving a rule or running the pipeline; it
      is deliberately OUTSIDE the event_sync feature modules, whose AST
      no-group-writes gate (tests/unit/test_event_sync_rollback_roundtrip
      .py) keeps proving the attach/preview path never writes group
      settings.
    * **Admin-gated** (``RequireAdminIfEnabled``) — same tier as the other
      duplicate-channel-risk toggles.
    * **Journaled per toggle** (the allow_multi_provider_auto_sync
      guard-change journaling in routers/settings.py is the precedent):
      snapshot restore does NOT revert Dispatcharr group settings, so the
      journal entry is the operator's recovery breadcrumb.

    Both directions are supported: enable (master group) and disable
    (secondary group). A no-op request (already at the requested value)
    returns ``changed: false`` and writes nothing — not even a journal
    entry.
    """
    # CodeQL py/partial-ssrf taint-cut: re-assert integer types at the call
    # boundary so the values reaching the Dispatcharr client URLs are
    # provably ints — belt on top of FastAPI/Pydantic, which already coerce
    # the path param and body field to int.
    account_id = int(account_id)
    channel_group_id = int(request.channel_group_id)
    logger.debug(
        "[M3U] POST /api/m3u/accounts/%s/group-auto-sync-toggle "
        "(channel_group_id=%s, auto_channel_sync=%s, confirm=%s)",
        account_id, channel_group_id, request.auto_channel_sync,
        request.confirm,
    )
    if not request.confirm:
        raise HTTPException(
            status_code=400,
            detail=(
                "confirm: got false/absent, expected true — toggling "
                "auto_channel_sync is an explicit operator action that "
                "requires its own confirmation (see docs/event_sync.md). "
                "It is never performed as a side effect."
            ),
        )

    client = get_client()
    try:
        account = await client.get_m3u_account(account_id)
        _refuse_locked_account_group_write(account)
        account_name = account.get("name", "Unknown")
        current = next(
            (g for g in account.get("channel_groups", [])
             if g.get("channel_group") == channel_group_id),
            None,
        )
        if current is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"channel_group_id {channel_group_id} has no "
                    f"group settings on M3U account '{account_name}'"
                ),
            )

        # Group name for the journal/response (best effort).
        try:
            channel_groups = await client.get_channel_groups()
            group_name = next(
                (g["name"] for g in channel_groups
                 if g["id"] == channel_group_id),
                f"Group {channel_group_id}",
            )
        except Exception:
            group_name = f"Group {channel_group_id}"

        was = bool(current.get("auto_channel_sync"))
        if was == request.auto_channel_sync:
            return {
                "changed": False,
                "channel_group_id": channel_group_id,
                "group_name": group_name,
                "account_id": account_id,
                "account_name": account_name,
                "auto_channel_sync": was,
            }

        # Exactly ONE group's record, all other fields preserved verbatim —
        # merged over the current stored row so Dispatcharr's full-row
        # upsert never resets omitted fields (incl. auto_sync_channel_end,
        # bead enhancedchannelmanager-igqcy).
        group_settings = merge_group_settings_row(current, {
            "channel_group": channel_group_id,
            "auto_channel_sync": request.auto_channel_sync,
        })
        await client.update_m3u_group_settings(
            account_id, {"group_settings": [group_settings]}
        )

        direction = "ON" if request.auto_channel_sync else "OFF"
        logger.info(
            "[M3U] Guided setup: auto_channel_sync %s -> %s for group "
            "'%s' (id=%s) on account '%s' (id=%s)",
            was, request.auto_channel_sync, group_name,
            channel_group_id, account_name, account_id,
        )
        journaled = journal.log_entry(
            category="m3u",
            action_type="update",
            entity_id=account_id,
            entity_name=account_name,
            description=(
                f"Guided setup (Event Sync): turned auto_channel_sync "
                f"{direction} for group '{group_name}' on account "
                f"'{account_name}'. Snapshot restore does NOT revert "
                f"Dispatcharr group settings — this journal entry is the "
                f"recovery breadcrumb."
            ),
            before_value={
                "channel_group": channel_group_id,
                "name": group_name,
                "auto_channel_sync": was,
            },
            after_value={
                "channel_group": channel_group_id,
                "name": group_name,
                "auto_channel_sync": request.auto_channel_sync,
            },
        )

        # This row is the documented recovery breadcrumb, so its loss is said.
        return journal_residue.respond({
            "changed": True,
            "channel_group_id": channel_group_id,
            "group_name": group_name,
            "account_id": account_id,
            "account_name": account_name,
            "auto_channel_sync": request.auto_channel_sync,
            "was": was,
        }, [journaled], context=f"auto_channel_sync toggle group {channel_group_id}", log_tag="M3U")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - router boundary
        mapped = upstream_http_exception(e) if isinstance(e, httpx.HTTPStatusError) else None
        if mapped is not None:
            raise mapped
        logger.warning(
            "[M3U] Guided auto-sync toggle failed for account %s group %s: %s",
            account_id, channel_group_id, redact_log_diagnostic(str(e)),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# Server Groups
# -------------------------------------------------------------------------

@router.get("/server-groups")
async def get_server_groups():
    """Get all server groups."""
    logger.debug("[M3U] GET /api/m3u/server-groups")
    client = get_client()
    try:
        start = time.time()
        result = await client.get_server_groups()
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Fetched server groups in %.1fms", elapsed_ms)
        return result
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Fetch server groups rejected by Dispatcharr: %s", redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to fetch server groups: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/server-groups")
async def create_server_group(body: ServerGroupBody, _admin=RequireAdminIfEnabled):
    """Create a new server group."""
    logger.debug("[M3U] POST /api/m3u/server-groups")
    client = get_client()
    try:
        data = body.forwarded()
        start = time.time()
        result = await client.create_server_group(data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Created server group in %.1fms", elapsed_ms)

        # Log to journal
        group_name = data.get("name") or "Unknown"
        account_ids = data.get("account_ids") or []
        journaled = journal.log_entry(
            category="m3u",
            action_type="create",
            entity_id=result.get("id"),
            entity_name=group_name,
            description=f"Created server group '{group_name}' linking {len(account_ids)} M3U account(s)",
            after_value={"name": group_name, "account_ids": account_ids},
        )

        return journal_residue.respond(
            result, [journaled], context=f"create server group {result.get('id')}", log_tag="M3U",
        )
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Create server group rejected by Dispatcharr: %s", redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to create server group: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/server-groups/{group_id}")
async def update_server_group(group_id: int, body: ServerGroupBody, _admin=RequireAdminIfEnabled):
    """Update a server group."""
    logger.debug("[M3U] PATCH /api/m3u/server-groups/%s", group_id)
    client = get_client()
    try:
        # Get current group info
        start = time.time()
        groups = await client.get_server_groups()
        before_group = next((g for g in groups if g.get("id") == group_id), {})
        before_name = before_group.get("name", "Unknown")

        data = body.forwarded()
        result = await client.update_server_group(group_id, data)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Updated server group %s in %.1fms", group_id, elapsed_ms)

        # Log to journal
        new_name = data.get("name") or before_name
        account_ids = data.get("account_ids") or []

        changes = []
        if "name" in data and data["name"] != before_name:
            changes.append(f"renamed to '{new_name}'")
        if "account_ids" in data:
            changes.append(f"updated to {len(account_ids)} M3U account(s)")

        journaled: list = []
        if changes:
            journaled.append(journal.log_entry(
                category="m3u",
                action_type="update",
                entity_id=group_id,
                entity_name=new_name,
                description=f"Updated server group: {', '.join(changes)}",
                before_value={"name": before_name, "account_ids": before_group.get("account_ids", [])},
                after_value=journal.allowed_fields(data, _SERVER_GROUP_JOURNAL_KEYS),
            ))

        return journal_residue.respond(
            result, journaled, context=f"update server group {group_id}", log_tag="M3U",
        )
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Update server group %s rejected by Dispatcharr: %s", group_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to update server group %s: %s", group_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/server-groups/{group_id}")
async def delete_server_group(group_id: int, _admin=RequireAdminIfEnabled):
    """Delete a server group."""
    logger.debug("[M3U] DELETE /api/m3u/server-groups/%s", group_id)
    client = get_client()
    try:
        # Get group info before deleting
        start = time.time()
        groups = await client.get_server_groups()
        group = next((g for g in groups if g.get("id") == group_id), {})
        group_name = group.get("name", "Unknown")

        await client.delete_server_group(group_id)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[M3U] Deleted server group %s in %.1fms", group_id, elapsed_ms)

        # Log to journal
        journaled = journal.log_entry(
            category="m3u",
            action_type="delete",
            entity_id=group_id,
            entity_name=group_name,
            description=f"Deleted server group '{group_name}'",
            before_value={"name": group_name, "account_ids": group.get("account_ids", [])},
        )

        return journal_residue.respond(
            {"status": "deleted"}, [journaled], context=f"delete server group {group_id}", log_tag="M3U",
        )
    except Exception as e:  # noqa: BLE001 - router boundary; log the scrubbed chain
        mapped = upstream_http_exception(e)
        if mapped is not None:
            logger.warning("[M3U] Delete server group %s rejected by Dispatcharr: %s", group_id, redact_log_diagnostic(str(e)))
            raise mapped
        logger.error("[M3U] Failed to delete server group %s: %s", group_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
