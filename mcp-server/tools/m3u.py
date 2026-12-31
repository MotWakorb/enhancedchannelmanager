"""M3U account management tools."""
import json
import logging
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client
from log_redaction import redact_url_credentials
from tools import _guardrails
from tools._mcp_refusal import is_mcp_refusal as _is_mcp_refusal

logger = logging.getLogger(__name__)

_SHOWN_URL_MAX = 60


def _shown_account_url(account: dict) -> str:
    """An account's server URL as these tools print it (bead nqob0).

    Userinfo and credential-named query values are masked before the URL is
    cut to 60 characters. The backend read gives the MCP principal only
    ``scheme://host[:port]``; this holds for a response that gives more.
    """
    raw = account.get("server_url") or account.get("url") or ""
    if not isinstance(raw, str) or not raw:
        return ""
    shown = redact_url_credentials(raw)
    return shown[:_SHOWN_URL_MAX] + ("..." if len(shown) > _SHOWN_URL_MAX else "")


async def _account_label(client, account_id: int) -> str:
    """``M3U account '<name>'``, or the ID when the name cannot be read."""
    try:
        account = await client.call_endpoint(
            ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
        )
    except Exception:  # noqa: BLE001 - the name is display only
        account = None
    name = account.get("name") if isinstance(account, dict) else None
    if isinstance(name, str) and name:
        return f"M3U account '{name}'"
    return f"M3U account {account_id}"


class M3UChangeGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    m3u_account_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    group_name: Annotated[str, Field(strict=True, min_length=1, max_length=255)]


async def _get_priorities(client) -> dict:
    """Fetch the ECM-local M3U account priority map (account_id str -> priority).

    Lives in ``settings.m3u_account_priorities`` (Smart Sort's "m3u_priority"
    criterion) — NOT a Dispatcharr account field, so it's read via
    ``/api/settings`` rather than the account endpoint. Reuses
    ``_guardrails.get_caps_settings`` (degrades to ``{}`` on failure) since this
    is a read-only display lookup, not the authoritative fetch a save needs.
    """
    settings = await _guardrails.get_caps_settings(client)
    return dict(settings.get("m3u_account_priorities", {}))


async def _delete_preview(client, account_id: int) -> dict | None:
    """ECM's delete preview for an account, or None when it could not be read."""
    try:
        preview = await client.call_endpoint(
            ENDPOINTS["m3u_delete_preview"], path_args={"account_id": account_id}
        )
    except Exception as e:
        logger.warning("[MCP] delete preview of M3U account %s failed: %s", account_id, e)
        return None
    return preview if isinstance(preview, dict) else None


def _auto_created_channels_sentence(preview: dict | None) -> str:
    """Say how many auto-created channels the delete removes (bead h7xxj.1).

    Only a count Dispatcharr actually took is stated; otherwise the number is
    "unknown", never 0. Channels made by hand are not counted because the
    delete keeps them.
    """
    info = preview.get("auto_created_channels") if isinstance(preview, dict) else None
    info = info if isinstance(info, dict) else {}
    count = info.get("count")
    if info.get("status") == "counted" and isinstance(count, int) and not isinstance(count, bool):
        if count == 0:
            removed = "Dispatcharr would delete no channels Dispatcharr auto-created from it"
        else:
            noun = "channel" if count == 1 else "channels"
            removed = f"Dispatcharr would also delete the {count} {noun} Dispatcharr auto-created from it"
            names = [n for n in info.get("sample_names") or [] if isinstance(n, str)]
            if names:
                removed += f" (for example {', '.join(names)})"
        return f"{removed}; channels made by hand are kept, though they lose this account's streams."
    reason = info.get("reason") or "ECM could not read it."
    return (
        "The number of channels Dispatcharr auto-created from it, which the delete "
        f"also removes, is unknown: {reason} Channels made by hand are kept."
    )


# Bead p85z2: the stream identity fields an account's hash key may name.
_HASH_KEY_FIELDS = ("name", "url", "tvg_id", "m3u_id", "group")


def _hash_key_request(fields, use_global_default) -> str | None:
    """The ``hash_key`` to send: CSV of ``fields``, or None for the global default.

    Exactly one of a non-empty ``fields`` list and ``use_global_default`` must
    be given. Field names are checked by the backend, which refuses unknown
    ones by name.
    """
    has_fields = bool(fields)
    if has_fields == bool(use_global_default):
        raise ValueError(
            "Give either fields (one or more of name, url, tvg_id, m3u_id, group) "
            "or use_global_default=true, not both and not neither."
        )
    if use_global_default:
        return None
    return ",".join(str(f).strip() for f in fields)


async def resolve_hash_key_preview(arguments: dict) -> dict:
    """What ``set_m3u_account_hash_key`` would change, read without writing.

    Used by the destructive-tool guard as the preview and as the drift check:
    if the account's current fields change between preview and confirmation,
    the token no longer matches. Keys avoid the words the preview masks.
    """
    client = get_ecm_client()
    account_id = arguments["account_id"]
    try:
        requested = _hash_key_request(arguments.get("fields"), arguments.get("use_global_default"))
    except ValueError as e:
        return {"account_id": account_id, "error": str(e)}
    account = await client.call_endpoint(
        ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
    )
    options = await client.call_endpoint(ENDPOINTS["m3u_account_options"])
    hash_options = options.get("hash_key", {}) if isinstance(options, dict) else {}
    current = account.get("hash_key") if isinstance(account, dict) else None
    return {
        "account_id": account_id,
        "account_name": account.get("name") if isinstance(account, dict) else None,
        "current_fields": current or "global default",
        "requested_fields": requested or "global default",
        "global_default_fields": hash_options.get("global_default") or "unknown",
        "supported": bool(hash_options.get("supported")),
        "unsupported_reason": hash_options.get("reason"),
        "effect": hash_options.get("effect"),
    }


def _profile_info_line(profile: dict, warning_days) -> str:
    """One profile's account info as a line of text: allow-listed fields only."""
    name = profile.get("profile_name") or f"profile {profile.get('profile_id')}"
    expiry = profile.get("expiry")
    days = profile.get("days_until_expiry")
    expires_at = profile.get("expires_at")
    if expiry == "unknown" or (expiry not in ("none",) and not expires_at):
        expiry_text = "expiry unknown"
    elif expiry == "none":
        expiry_text = "provider reports no expiry date"
    elif expiry == "expired":
        expiry_text = f"EXPIRED {expires_at}"
    else:
        expiry_text = f"expires {expires_at} (in {days} days)"
        if expiry == "soon":
            expiry_text = f"WARNING: {expiry_text}, within {warning_days} days"
    max_c, active_c = profile.get("max_connections"), profile.get("active_connections")
    if max_c is None and active_c is None:
        connections = "connections unknown"
    else:
        connections = (
            f"{'unknown' if active_c is None else active_c} active / "
            f"{'unknown' if max_c is None else max_c} max connections"
        )
        connections = connections.replace(" active / ", " active, ").replace(" max connections", " max")
    status = profile.get("provider_status") or "status unknown"
    trial = " (trial)" if profile.get("is_trial") else ""
    refreshed = profile.get("refreshed_at") or "never refreshed"
    if refreshed != "never refreshed":
        refreshed = f"last refreshed {refreshed}"
    return (
        f"  - {name} [profile {profile.get('profile_id')}]: {status}{trial}; "
        f"{expiry_text}; {connections}; {refreshed}"
    )


def register(mcp: FastMCP):
    @mcp.tool()
    async def get_m3u_change_exclusions() -> str:
        """Read saved Insights / M3U Changes display exclusions shared with the UI.

        Exact account/group names, not regex notification rules. History is retained.
        """
        client = get_ecm_client()
        result = await client.call_endpoint(ENDPOINTS["m3u_change_exclusions_get"])
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool()
    async def list_m3u_change_groups(
        m3u_account_id: int | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 200,
    ) -> str:
        """Discover recorded groups and saved exclusions for the Changes view.

        Returns paginated exact account/name identities. Search is literal text.
        """
        client = get_ecm_client()
        result = await client.call_endpoint(
            ENDPOINTS["m3u_change_groups"],
            query={"m3u_account_id": m3u_account_id, "search": search, "page": page, "page_size": page_size},
        )
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool()
    async def update_m3u_change_exclusions(
        add: list[M3UChangeGroup] | None = None,
        remove: list[M3UChangeGroup] | None = None,
        clear: bool = False,
    ) -> str:
        """Save shared M3U Changes view exclusions using atomic add/remove deltas.

        Each identity is {"m3u_account_id": 1, "group_name": "Sports"}.
        At most 1000 additions and 1000 removals per call. A group cannot appear
        in both lists. Use clear=true alone to restore all hidden groups.
        Affects the tab's rows/counts/summary only: no history deletion,
        provider enable/disable, or digest notification changes.
        """
        client = get_ecm_client()
        result = await client.call_endpoint(
            ENDPOINTS["m3u_change_exclusions_update"],
            body={"add": [g.model_dump() for g in add or []],
                  "remove": [g.model_dump() for g in remove or []], "clear": clear},
        )
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool()
    async def list_m3u_accounts() -> str:
        """List all configured M3U provider accounts."""
        try:
            client = get_ecm_client()
            providers = await client.call_endpoint(ENDPOINTS["m3u_list_providers"])

            if not providers:
                return "No M3U accounts configured."

            # m3u_account_priorities is an ECM-local setting (Smart Sort's
            # "m3u_priority" criterion) — one settings fetch covers every
            # account in the list, rather than N+1 lookups.
            priorities = await _get_priorities(client)

            lines = [f"Found {len(providers)} M3U accounts:"]
            for p in providers:
                name = p.get("name", "Unknown")
                pid = p.get("id", "?")
                # Dispatcharr payload uses server_url; there is no stream_count
                # in the account payload — derive it via a page_size=1 probe.
                stream_count_str = ""
                if pid != "?":
                    try:
                        sc_resp = await client.call_endpoint(
                            ENDPOINTS["streams_list"],
                            query={"m3u_account": pid, "page_size": 1, "enrich": False},
                        )
                        stream_count = sc_resp.get("count", 0) if isinstance(sc_resp, dict) else 0
                        stream_count_str = f"{stream_count} streams, "
                    except Exception:
                        pass  # Stream count is supplementary display info; degrade gracefully.
                status = p.get("status", p.get("is_active", "unknown"))
                priority = priorities.get(str(pid))
                priority_str = f", priority: {priority}" if priority is not None else ""
                lines.append(f"  {name} (id={pid}) — {stream_count_str}status: {status}{priority_str}")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_m3u_accounts failed: %s", e)
            return f"Error listing M3U accounts: {e}"

    @mcp.tool()
    async def refresh_m3u(account_id: int) -> str:
        """Refresh a specific M3U account to fetch the latest stream list.

        Args:
            account_id: The M3U account ID to refresh
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["m3u_refresh_account"], path_args={"account_id": account_id}, timeout=300.0,
            )
            msg = result.get("message", "") if isinstance(result, dict) else ""
            return f"M3U account {account_id} refresh started. {msg}"
        except Exception as e:
            logger.error("[MCP] refresh_m3u failed: %s", e)
            return f"Error refreshing M3U account {account_id}: {e}"

    @mcp.tool()
    async def refresh_all_m3u() -> str:
        """Refresh all M3U accounts to fetch the latest stream lists."""
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["m3u_refresh_all"], timeout=300.0)
            msg = result.get("message", "") if isinstance(result, dict) else ""
            return f"M3U refresh started for all accounts. {msg}"
        except Exception as e:
            logger.error("[MCP] refresh_all_m3u failed: %s", e)
            return f"Error refreshing M3U accounts: {e}"

    @mcp.tool()
    async def get_m3u_account(account_id: int) -> str:
        """Get detailed information about a specific M3U account.

        Args:
            account_id: The M3U account ID to look up
        """
        try:
            client = get_ecm_client()
            a = await client.call_endpoint(ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id})

            # Dispatcharr payload: server_url holds the URL; stream_count is
            # not present in the account object — derive via streams_list.
            url_display = _shown_account_url(a) or "N/A"
            stream_count = 0
            aid = a.get("id")
            if aid is not None:
                try:
                    sc_resp = await client.call_endpoint(
                        ENDPOINTS["streams_list"],
                        query={"m3u_account": aid, "page_size": 1, "enrich": False},
                    )
                    stream_count = sc_resp.get("count", 0) if isinstance(sc_resp, dict) else 0
                except Exception:
                    pass  # Stream count is supplementary display info; degrade gracefully.
            priority = (await _get_priorities(client)).get(str(aid)) if aid is not None else None
            lines = [
                f"M3U Account: {a.get('name', 'Unknown')}",
                f"  ID: {aid}",
                f"  Type: {a.get('account_type', a.get('server_type', 'standard'))}",
                f"  URL: {url_display}",
                f"  Status: {a.get('status', a.get('is_active', 'unknown'))}",
                f"  Streams: {stream_count}",
                f"  Priority: {priority if priority is not None else 'not set (Smart Sort default)'}",
                f"  Last refresh: {a.get('last_refresh', a.get('updated_at', 'never'))}",
            ]

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_m3u_account failed: %s", e)
            return f"Error getting M3U account {account_id}: {e}"

    @mcp.tool()
    async def create_m3u_account(
        name: str,
        url: str,
        account_type: str = "STD",
        server_type: str | None = None,
        username: str | None = None,
        password: str | None = None,
        file_path: str | None = None,
        server_group: int | None = None,
        max_streams: int | None = None,
        is_active: bool | None = None,
        refresh_interval: int | None = None,
        stale_stream_days: int | None = None,
        enable_vod: bool | None = None,
        auto_enable_new_groups_live: bool | None = None,
        auto_enable_new_groups_vod: bool | None = None,
        auto_enable_new_groups_series: bool | None = None,
    ) -> str:
        """Create a new M3U provider account. NOT USABLE OVER MCP.

        ECM refuses ``POST /api/m3u/accounts`` to the MCP key with HTTP 403
        (it is on the backend's ``MCP_REFUSED_TOOL_ROUTES``): a new account
        stores provider credentials and names an outbound address, which is a
        human admin's decision. This tool says so, names the account, and
        confirms nothing was changed. HUMAN PATH: an ECM admin adds the account
        in M3U Manager. No argument changes the outcome.

        enhancedchannelmanager-yd6qh: expanded to the full field set Dispatcharr
        accepts (previously only name/url/server_type — most of the account
        config, and Xtream credentials specifically, had no MCP path at all).
        This also FIXES a latent bug: the old ``server_type`` param sent a
        literal ``server_type`` key, which is not a real Dispatcharr field
        (the real field is ``account_type``, values "STD"/"XC") — Dispatcharr
        silently ignored it, so ``server_type`` never actually set the account
        type. ``account_type`` now sends the correct field; ``server_type`` is
        kept only as a deprecated convenience alias (see below).

        Args:
            name: Display name for the account
            url: URL of the M3U playlist (STD) or Xtream server URL (XC)
            account_type: Dispatcharr account type — "STD" (standard M3U
                URL/file, default) or "XC" (Xtream Codes; requires username
                and password). For an HD HomeRun source, use "STD" with the
                lineup URL directly in `url` (e.g. "http://<ip>/lineup.m3u").
            server_type: DEPRECATED legacy alias for account_type — only takes
                effect when account_type is left at its default. Accepts
                "standard" (-> STD), "xtream" (-> XC), "hdhr" (-> STD).
            username: XtreamCodes account username (account_type="XC")
            password: XtreamCodes account password (account_type="XC"). Never
                echoed back in this tool's result.
            file_path: Path to a previously-uploaded M3U file (see the M3U
                upload flow) — an alternative to `url` for STD accounts.
            server_group: Optional server group ID (see server group tools)
            max_streams: Max concurrent streams for this account (0 = unlimited)
            is_active: Whether the account is active (backend default True)
            refresh_interval: Auto-refresh interval in hours (backend default 24)
            stale_stream_days: Days of no activity before a stream is flagged
                stale (backend default 7)
            enable_vod: Whether to import VOD content (backend default False)
            auto_enable_new_groups_live: Auto-enable newly discovered LIVE
                groups (backend default True)
            auto_enable_new_groups_vod: Auto-enable newly discovered VOD groups
                (backend default False)
            auto_enable_new_groups_series: Auto-enable newly discovered SERIES
                groups (backend default False)
        """
        try:
            client = get_ecm_client()
            resolved_type = account_type
            if server_type is not None and account_type == "STD":
                # Legacy alias only takes effect when the caller left account_type
                # at its default — never silently overrides an explicit choice.
                legacy_map = {"standard": "STD", "xtream": "XC", "hdhr": "STD"}
                resolved_type = legacy_map.get(server_type.lower(), account_type)

            payload: dict = {"name": name, "url": url, "account_type": resolved_type}
            if file_path is not None:
                payload["file_path"] = file_path
            if server_group is not None:
                payload["server_group"] = server_group
            if max_streams is not None:
                payload["max_streams"] = max_streams
            if is_active is not None:
                payload["is_active"] = is_active
            if refresh_interval is not None:
                payload["refresh_interval"] = refresh_interval
            if stale_stream_days is not None:
                payload["stale_stream_days"] = stale_stream_days
            if enable_vod is not None:
                payload["enable_vod"] = enable_vod
            if auto_enable_new_groups_live is not None:
                payload["auto_enable_new_groups_live"] = auto_enable_new_groups_live
            if auto_enable_new_groups_vod is not None:
                payload["auto_enable_new_groups_vod"] = auto_enable_new_groups_vod
            if auto_enable_new_groups_series is not None:
                payload["auto_enable_new_groups_series"] = auto_enable_new_groups_series
            # Credential params: accepted and forwarded, never echoed back below.
            if username is not None:
                payload["username"] = username
            if password is not None:
                payload["password"] = password

            result = await client.call_endpoint(ENDPOINTS["m3u_create_account"], body=payload)
            aid = result.get("id", "?") if isinstance(result, dict) else "?"
            rname = result.get("name", name) if isinstance(result, dict) else name
            return f"M3U account created: {rname} (id={aid}, type={resolved_type})"
        except Exception as e:
            if _is_mcp_refusal(e):
                logger.info("[MCP] create_m3u_account refused to the MCP key (403)")
                return (
                    f"ECM refused to add M3U account '{name}': the MCP key cannot add "
                    "M3U accounts, because an account stores provider credentials. "
                    "Nothing was changed. An ECM admin can add it in M3U Manager."
                )
            logger.error("[MCP] create_m3u_account failed: %s", e)
            return f"Error creating M3U account: {e}"

    @mcp.tool()
    async def update_m3u_account(
        account_id: int,
        name: str | None = None,
        server_url: str | None = None,
        password: str | None = None,
        is_active: bool | None = None,
        url: str | None = None,
    ) -> str:
        """Update an existing M3U account. REFUSED FOR THE MCP KEY.

        ECM refuses ``PATCH /api/m3u/accounts/{id}`` to the MCP service key
        in every auth posture (bead lp8jp): changing an M3U account names
        where the provider credentials go, so it is a human operator's
        decision, as for the EPG sources and sync targets. Calling this tool
        returns that refusal in words, naming the account and the UI path:
        an ECM admin opens the M3U Manager tab and uses the account's Edit
        button. Nothing is changed. The arguments follow the backend's PATCH
        body, so a key that is ever allowed sends a well-formed request.

        Args:
            account_id: The M3U account ID to update
            name: New display name
            server_url: New playlist URL (standard) or server URL (Xtream
                Codes). For an Xtream Codes account with a stored password,
                ECM refuses a new server URL unless ``password`` is sent with
                it, so the stored password never goes to a new server.
            password: New Xtream Codes password. Write-only: never printed.
                Leave it out to keep the stored one.
            is_active: Enable/disable the account
            url: DEPRECATED alias for ``server_url``, used only when
                ``server_url`` is left out.
        """
        new_url = server_url if server_url is not None else url
        payload = {}
        if name is not None:
            payload["name"] = name
        if new_url is not None:
            payload["server_url"] = new_url
        if password is not None:
            payload["password"] = password
        if is_active is not None:
            payload["is_active"] = is_active
        if not payload:
            return "No changes specified."

        client = get_ecm_client()
        try:
            result = await client.call_endpoint(
                ENDPOINTS["m3u_update_account"], path_args={"account_id": account_id}, body=payload,
            )
        except Exception as e:
            logger.error("[MCP] update_m3u_account failed: %s", e)
            label = await _account_label(client, account_id)
            if _is_mcp_refusal(e):
                return (
                    f"ECM refused to change {label}: changing an M3U account is a human "
                    "operator's decision, and the MCP key is never allowed to make it. "
                    "Nothing was changed. An ECM admin can make the change in the M3U "
                    "Manager tab, with the account's Edit button."
                )
            return f"Error updating {label}: {e}"
        rname = result.get("name") if isinstance(result, dict) else None
        if isinstance(rname, str) and rname:
            return f"M3U account '{rname}' updated."
        return f"{await _account_label(client, account_id)} updated."

    @mcp.tool()
    async def set_m3u_account_priority(account_id: int, priority: int) -> str:
        """Set (or clear) an M3U account's Smart Sort priority.

        This is an ECM-local setting (stored in ``settings.m3u_account_priorities``,
        NOT a Dispatcharr account field) consumed by Smart Sort's "m3u_priority"
        criterion — higher priority wins when that criterion is enabled
        (Settings -> Stream Sort). It has no effect unless "m3u_priority" is
        enabled in the stream sort configuration.

        REFUSED TO THE MCP KEY WHENEVER ECM authentication is enabled: the
        priorities order streams for every user, every ``POST /api/settings``
        field is admin-only for writes, and the MCP key is non-admin on that
        endpoint. The tool then says so, names the account and confirms
        nothing was changed. HUMAN PATH: an ECM admin sets the priority in
        M3U Manager. With authentication disabled the write goes through.

        Args:
            account_id: The M3U account ID
            priority: Priority value, 1-100 (higher = preferred streams from this
                account sort first). 0 clears the priority for this account.
        """
        if priority < 0 or priority > 100:
            return "Priority must be between 0 and 100 (0 clears the account's priority)."
        name = str(account_id)
        try:
            client = get_ecm_client()
            # Best-effort display name only — deliberately NOT allowed to block the
            # priority write below. delete_m3u_account doesn't clean up
            # m3u_account_priorities, so a stale entry for an already-deleted
            # account (404 here) must still be clearable with priority=0.
            name = str(account_id)
            try:
                acct = await client.call_endpoint(
                    ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
                )
                if isinstance(acct, dict):
                    name = acct.get("name", name)
            except Exception:
                pass  # Account may be gone; still allow clearing a stale priority entry.

            # Read-modify-write the full settings blob, mirroring the frontend's
            # M3UManagerTab save pattern ({...settings, m3u_account_priorities}).
            # With authentication enabled ECM refuses the change to the MCP key
            # (403, handled below); every other field is echoed unchanged. This fetch
            # must raise on failure (unlike _get_priorities' advisory read) —
            # swallowing it here would POST a settings blob missing every other
            # field, resetting them to defaults.
            current = await client.call_endpoint(ENDPOINTS["settings_get"])
            priorities = dict(current.get("m3u_account_priorities", {}))
            if priority == 0:
                priorities.pop(str(account_id), None)
            else:
                priorities[str(account_id)] = priority

            payload = {**current, "m3u_account_priorities": priorities}
            await client.post("/api/settings", json_data=payload)  # contract-exempt: full settings round-trip (dynamic body mirrors M3UManagerTab save pattern)

            if priority == 0:
                return f"Priority cleared for M3U account {account_id} ('{name}')."
            return f"M3U account {account_id} ('{name}') priority set to {priority}."
        except Exception as e:
            if _is_mcp_refusal(e):
                logger.info("[MCP] set_m3u_account_priority refused to the MCP key (403)")
                return (
                    f"ECM refused to set the priority of M3U account '{name}' "
                    f"(id={account_id}): M3U account priorities apply to every user, "
                    "so only an ECM admin can change them. Nothing was changed. An "
                    "ECM admin can set it in M3U Manager."
                )
            logger.error("[MCP] set_m3u_account_priority failed: %s", e)
            return f"Error setting priority for M3U account {account_id}: {e}"

    @mcp.tool()
    async def delete_m3u_account(account_id: int, confirm: bool = False) -> str:
        """Delete an M3U provider account and all its streams. NOT USABLE OVER MCP.

        ECM refuses ``DELETE /api/m3u/accounts/{id}`` to the MCP key with HTTP
        403 (it is on the backend's ``MCP_REFUSED_TOOL_ROUTES``): removing a
        provider and every stream it supplies is a human admin's decision.
        With ``confirm=True`` this tool says so, names the account, and
        confirms nothing was changed. HUMAN PATH: an ECM admin deletes the
        account in M3U Manager.

        CONFIRM GATING (bd-onazy): this is a two-call operation and DESTRUCTIVE
        (it removes the account AND all its streams). The first call
        (``confirm=False``, the default) fetches the account and returns a
        preview naming it, deleting NOTHING. ``confirm=True`` sends the delete,
        which ECM refuses as described above.

        Args:
            account_id: The M3U account ID to delete
            confirm: Set True on the second call to perform the deletion.
        """
        try:
            client = get_ecm_client()
            if not confirm:
                preview = await _delete_preview(client, account_id)
                name = preview.get("account_name") if isinstance(preview, dict) else None
                if not name:
                    acct = await client.call_endpoint(
                        ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
                    )
                    name = acct.get("name", "?") if isinstance(acct, dict) else "?"
                return (
                    f"M3U account {account_id} '{name}' and ALL its streams would be "
                    f"deleted with confirm=True. {_auto_created_channels_sentence(preview)} "
                    "ECM would also delete this account's channel groups that no other "
                    "M3U account uses. But ECM refuses this delete to the MCP "
                    "key, so nothing would change. An ECM admin can delete it in M3U "
                    "Manager."
                )
            await client.call_endpoint(ENDPOINTS["m3u_delete_account"], path_args={"account_id": account_id})
            return f"M3U account {account_id} deleted."
        except Exception as e:
            if confirm and _is_mcp_refusal(e):
                logger.info("[MCP] delete_m3u_account refused to the MCP key (403)")
                shown = f"M3U account {account_id}"
                try:
                    acct = await client.call_endpoint(
                        ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
                    )
                    if isinstance(acct, dict) and acct.get("name"):
                        shown = f"M3U account '{acct['name']}' (id={account_id})"
                except Exception:
                    pass  # The id still names it; the refusal is the answer.
                return (
                    f"ECM refused to delete {shown}: the MCP key cannot delete M3U "
                    "accounts. Nothing was changed. An ECM admin can delete it in "
                    "M3U Manager."
                )
            logger.error("[MCP] delete_m3u_account failed: %s", e)
            return f"Error deleting M3U account {account_id}: {e}"

    # The row fields Dispatcharr's group-settings upsert overwrites. Its
    # bulk_create(update_conflicts=True) is FULL-ROW: any field omitted from
    # a row is silently reset to its default (enabled -> True,
    # auto_channel_sync -> False, start/end -> None, custom_properties -> {}),
    # so every write must carry the complete current row with only the
    # intended fields overlaid (bead enhancedchannelmanager-igqcy).
    _GROUP_ROW_FIELDS = (
        "id",
        "enabled",
        "auto_channel_sync",
        "auto_sync_channel_start",
        "auto_sync_channel_end",
        "custom_properties",
    )

    def _full_group_row(current: dict, **overrides) -> dict:
        """Build a complete group-settings row from the group's current stored
        state, overlaying only the fields the caller intends to change.
        ``custom_properties`` passes through verbatim — unknown keys survive.
        """
        row = {k: current[k] for k in _GROUP_ROW_FIELDS if k in current}
        row["channel_group"] = current.get("channel_group")
        row.update(overrides)
        return row

    async def _resolve_group_ids(client, account_id: int, group_names: list[str]) -> tuple[list[dict], list[str]]:
        """Map a list of group names to the group-settings rows expected by
        PATCH /api/m3u/accounts/{id}/group-settings.

        The M3U account response embeds ``channel_groups`` — a list of dicts
        keyed by ``channel_group`` (int id). Dispatcharr's serializer stopped
        providing a ``name`` field on those entries in v0.24.0, so names are
        resolved by joining ``channel_group`` against the global channel-group
        list (``groups_list`` endpoint). Older payloads that still embed
        ``name`` are honored without the extra fetch. Returns:

        * A list of ``{"channel_group": <id>, "name": <name>,
          "current": <full embedded row>}`` dicts for each matched group name
          (preserving the order of *group_names*). ``current`` feeds
          ``_full_group_row`` so writes never clobber unrelated fields.
        * A list of unresolved names (those not found in the account).

        Backend expects the structured body — not a flat ``{name: bool}`` dict
        (bd-1wq7z.7).
        """
        account = await client.call_endpoint(
            ENDPOINTS["m3u_get_account"], path_args={"account_id": account_id}
        )
        embedded_groups = account.get("channel_groups", []) if isinstance(account, dict) else []

        # v0.24.0+ serializer entries carry no "name" — fetch the global
        # channel-group list once and join on the integer id. Skipped when
        # every embedded entry already has a name (pre-v0.24 payloads).
        id_to_name: dict[int, str] = {}
        if any(not g.get("name") for g in embedded_groups):
            groups = await client.call_endpoint(ENDPOINTS["groups_list"])
            if isinstance(groups, list):
                id_to_name = {
                    g["id"]: g.get("name", "")
                    for g in groups
                    if isinstance(g, dict) and g.get("id") is not None
                }

        # Build case-insensitive name → embedded-row map.
        name_to_row: dict[str, dict] = {}
        for g in embedded_groups:
            gid = g.get("channel_group")
            gname = g.get("name") or id_to_name.get(gid, "")
            if gname and gid is not None:
                name_to_row[gname.casefold()] = g

        resolved: list[dict] = []
        unresolved: list[str] = []
        for name in group_names:
            row = name_to_row.get(name.casefold())
            if row is not None:
                resolved.append({
                    "channel_group": row.get("channel_group"),
                    "name": name,
                    "current": row,
                })
            else:
                unresolved.append(name)
        return resolved, unresolved

    @mcp.tool()
    async def update_m3u_group_settings(
        account_id: int,
        group_name: str,
        enabled: bool,
        trigger_refresh: bool = False,
    ) -> str:
        """Enable or disable a stream group on an M3U account.

        Settings take effect on the next M3U refresh of the account; pass
        ``trigger_refresh=True`` to start that refresh immediately after the
        save (mirrors the UI's Save & Refresh).

        Args:
            account_id: The M3U account ID
            group_name: The stream group name to toggle
            enabled: True to enable, False to disable
            trigger_refresh: Start an M3U refresh of the account after saving
                (default False — the change waits for the next refresh)
        """
        try:
            client = get_ecm_client()
            # Resolve group name → integer channel_group id. The backend
            # PATCH /api/m3u/accounts/{id}/group-settings expects:
            # {"group_settings": [{"channel_group": <int id>, "enabled": bool}]}
            # NOT a flat {name: bool} dict (bd-1wq7z.7).
            resolved, unresolved = await _resolve_group_ids(client, account_id, [group_name])
            if unresolved:
                return (
                    f"Group '{group_name}' not found on M3U account {account_id}. "
                    f"Check the group name and try again."
                )
            group_entry = resolved[0]
            # Full row: current stored state with only `enabled` overlaid —
            # Dispatcharr's upsert resets any omitted field (bead igqcy).
            body = {
                "group_settings": [
                    _full_group_row(group_entry["current"], enabled=enabled)
                ]
            }
            await client.patch(f"/api/m3u/accounts/{account_id}/group-settings", json_data=body)  # contract-exempt: dynamic-key body (group names)
            state = "enabled" if enabled else "disabled"
            result = f"Group '{group_name}' {state} on M3U account {account_id}."
            if trigger_refresh:
                await client.call_endpoint(
                    ENDPOINTS["m3u_refresh_account"], path_args={"account_id": account_id}
                )
                result += " M3U refresh started."
            else:
                result += " Takes effect on the next M3U refresh."
            return result
        except Exception as e:
            logger.error("[MCP] update_m3u_group_settings failed: %s", e)
            return f"Error updating group settings: {e}"

    @mcp.tool()
    async def set_m3u_account_hash_key(
        account_id: int,
        fields: list[str] | None = None,
        use_global_default: bool = False,
    ) -> str:
        """Change which fields identify an M3U account's streams (Dispatcharr 0.33+).

        Give fields (one or more of name, url, tvg_id, m3u_id, group), or
        use_global_default=true to return the account to Dispatcharr's global
        default. Effect, measured on Dispatcharr 0.35.1: Dispatcharr rehashes
        every stream of this account at once (this account only). Streams keep
        their IDs and channels unless two become identical under the new fields;
        Dispatcharr then merges them, deleting one and moving its channels to the
        one it keeps. Changing back later does not undo a merge: the deleted stream
        returns as a new stream, in no channel. It does not remove duplicates
        between this account and other accounts. Refused while the account
        refreshes. The first call is a preview; repeat it with the
        confirmation_token to make the change. Journaled as an MCP change.

        Args:
            account_id: The M3U account ID.
            fields: Stream identity fields to use for this account.
            use_global_default: True to use Dispatcharr's global default instead.
        """
        try:
            hash_key = _hash_key_request(fields, use_global_default)
        except ValueError as e:
            return str(e)
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["m3u_set_hash_key"],
                path_args={"account_id": account_id},
                body={"hash_key": hash_key},
            )
        except Exception as e:
            logger.error("[MCP] set_m3u_account_hash_key failed: %s", e)
            return f"Error changing the stream identity fields of M3U account {account_id}: {e}"
        if not isinstance(result, dict):
            return f"M3U account {account_id}: unexpected response."
        name = result.get("account_name") or f"M3U account {account_id}"
        now = result.get("hash_key") or "the global default"
        if not result.get("changed"):
            return f"'{name}' already uses {now} to identify its streams. Nothing was changed."
        before = result.get("previous_hash_key") or "the global default"
        return (
            f"'{name}' now identifies its streams by {now} (was {before}). "
            f"Dispatcharr started the rehash of this account's streams. {result.get('effect') or ''}"
        ).strip()

    @mcp.tool()
    async def get_provider_account_info() -> str:
        """Expiry and connection limits of every Xtream Codes M3U account's profiles.

        Reads what Dispatcharr stored the last time the provider was asked; does
        not contact the provider. Shows expiry (with a warning as it nears),
        active and max connections, the provider's status and when it was last
        refreshed. Unknown values are said as unknown, never 0.
        """
        try:
            client = get_ecm_client()
            data = await client.call_endpoint(ENDPOINTS["m3u_provider_account_info"])
        except Exception as e:
            logger.error("[MCP] get_provider_account_info failed: %s", e)
            return f"Error reading provider account info: {e}"
        if not isinstance(data, dict):
            return "Unexpected response reading provider account info."
        accounts = data.get("accounts") or []
        if not accounts:
            return "No Xtream Codes M3U accounts."
        warning_days = data.get("expiry_warning_days", 7)
        lines = []
        refresh = data.get("refresh") or {}
        if not refresh.get("supported"):
            lines.append(f"Refreshing is not available: {refresh.get('reason') or 'unsupported'}")
        for account in accounts:
            if not isinstance(account, dict):
                continue
            state = "" if account.get("is_active", True) else " (inactive)"
            lines.append(f"{account.get('account_name') or 'Unnamed'} [account {account.get('account_id')}]{state}")
            for profile in account.get("profiles") or []:
                if isinstance(profile, dict):
                    lines.append(_profile_info_line(profile, warning_days))
        return "\n".join(lines)

    @mcp.tool()
    async def refresh_provider_account_info(account_id: int, profile_id: int) -> str:
        """Ask the provider for one M3U profile's account info now (Xtream Codes, Dispatcharr 0.35+).

        This contacts the provider and spends one of its connections, so call it
        only when the operator asks for fresh numbers. Answers with the updated
        expiry and connections, or says the result was not reported yet.

        Args:
            account_id: The M3U account ID.
            profile_id: The M3U profile ID within that account.
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["m3u_refresh_account_info"],
                path_args={"account_id": account_id, "profile_id": profile_id},
                timeout=60.0,
            )
        except Exception as e:
            logger.error("[MCP] refresh_provider_account_info failed: %s", e)
            return f"Error refreshing the account info of M3U profile {profile_id}: {e}"
        if not isinstance(result, dict) or not isinstance(result.get("profile"), dict):
            return f"Account info refresh of profile {profile_id} requested; unexpected response."
        line = _profile_info_line(result["profile"], 7)
        if result.get("status") == "updated":
            return f"Account info updated for {result.get('account_name') or 'the account'}:\n{line}"
        return (
            "Account info refresh requested, but Dispatcharr has not reported the result "
            f"yet. Last known:\n{line}"
        )

    @mcp.tool()
    async def get_m3u_digest_settings() -> str:
        """Get M3U digest email/Discord/webhook notification settings.

        The digest reports M3U change-tracking events (groups/streams
        added/removed) on a schedule. Distinct from the per-account M3U
        settings above — this is one global settings row.
        """
        try:
            client = get_ecm_client()
            s = await client.call_endpoint(ENDPOINTS["m3u_digest_get_settings"])
            if not isinstance(s, dict):
                return "No M3U digest settings available."

            recipients = s.get("email_recipients") or []
            account_ids = s.get("account_ids") or []
            lines = [
                "M3U Digest Settings:",
                f"  Enabled: {s.get('enabled', False)}",
                f"  Frequency: {s.get('frequency', 'daily')}",
                f"  Email recipients: {', '.join(recipients) if recipients else 'none'}",
                f"  Send to Discord: {s.get('send_to_discord', False)}",
                f"  Send to webhooks: {s.get('send_to_webhook', False)}",
                f"  Include group changes: {s.get('include_group_changes', True)}",
                f"  Include stream changes: {s.get('include_stream_changes', True)}",
                f"  Show detailed list: {s.get('show_detailed_list', True)}",
                f"  Min changes threshold: {s.get('min_changes_threshold', 1)}",
                f"  Account filter: {', '.join(str(a) for a in account_ids) if account_ids else 'all accounts'}",
            ]
            exclude_groups = s.get("exclude_group_patterns") or []
            if exclude_groups:
                lines.append(f"  Exclude group patterns: {', '.join(exclude_groups)}")
            exclude_streams = s.get("exclude_stream_patterns") or []
            if exclude_streams:
                lines.append(f"  Exclude stream patterns: {', '.join(exclude_streams)}")
            include_groups = s.get("include_group_patterns") or []
            include_streams = s.get("include_stream_patterns") or []
            if include_groups:
                lines.append(f"  Include group patterns: {', '.join(include_groups)}")
            if include_streams:
                lines.append(f"  Include stream patterns: {', '.join(include_streams)}")
            if not include_groups and not include_streams:
                lines.append("  Include patterns: none (every group and stream is in scope)")
            last_digest = s.get("last_digest_at")
            lines.append(f"  Last digest sent: {last_digest or 'never'}")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_m3u_digest_settings failed: %s", e)
            return f"Error getting M3U digest settings: {e}"

    @mcp.tool()
    async def update_m3u_digest_settings(
        enabled: bool | None = None,
        frequency: str | None = None,
        email_recipients: list[str] | None = None,
        include_group_changes: bool | None = None,
        include_stream_changes: bool | None = None,
        show_detailed_list: bool | None = None,
        min_changes_threshold: int | None = None,
        send_to_discord: bool | None = None,
        exclude_group_patterns: list[str] | None = None,
        exclude_stream_patterns: list[str] | None = None,
        account_ids: list[int] | None = None,
        send_to_webhook: bool | None = None,
        include_group_patterns: list[str] | None = None,
        include_stream_patterns: list[str] | None = None,
    ) -> str:
        """Update what the M3U digest reports (its content settings).

        Only the fields you pass are changed — every parameter left at its
        default (None) is left untouched server-side (PATCH-like semantics
        over a PUT endpoint).

        The server refuses MCP any change to the delivery settings, which
        decide whether a digest is sent and to whom, with a 403 naming them;
        a human operator changes those in the ECM UI. Passing one with its
        current value is not a change. MCP can still change what a digest
        reports: include_group_changes, include_stream_changes,
        show_detailed_list, min_changes_threshold, the four include/exclude
        pattern lists and account_ids. A request that changes a refused
        setting is refused whole, so send content changes on their own.

        Refused for MCP: enabled, frequency, email_recipients,
        send_to_discord, send_to_webhook.

        Args:
            enabled: Turn the digest on/off (refused for MCP).
            frequency: One of "immediate", "hourly", "daily", "weekly"
                (refused for MCP).
            email_recipients: Full replacement list of recipient email
                addresses, each validated server-side (refused for MCP).
            include_group_changes: Include group add/remove events.
            include_stream_changes: Include stream add/remove events.
            show_detailed_list: Show the detailed change list vs. just
                summary counts.
            min_changes_threshold: Only send a digest if at least this many
                changes occurred (>= 1).
            send_to_discord: Also send the digest to every enabled Discord
                alert method that takes Info alerts in the M3U refreshes
                category (refused for MCP).
            exclude_group_patterns: Full replacement list of regex patterns
                for groups to exclude from the digest.
            exclude_stream_patterns: Full replacement list of regex patterns
                for streams to exclude from the digest.
            account_ids: M3U accounts (ids) to include in digest
                NOTIFICATIONS — bd-wwovg. Empty/omitted = all accounts.
                Change-log DB entries are recorded for every account
                regardless of this filter; it only scopes what's emailed/
                Discorded.
            send_to_webhook: Also send the digest to every enabled generic
                webhook alert method that takes Info alerts in the M3U
                refreshes category, as an ecm.alert.v1 document with
                category m3u_digest. Off by default (refused for MCP).
            include_group_patterns: Full replacement list of regex patterns
                (case-insensitive) that scope the digest to matching groups
                (GH #1069). Empty list = no group include scoping.
            include_stream_patterns: Full replacement list of regex patterns
                (case-insensitive) that scope the digest to matching stream
                names in streams added/removed changes. When either include
                list is non-empty, a change is reported only if its group
                matches a group include pattern (whole change kept) or some
                of its stream names match a stream include pattern (only
                those names kept). Exclude patterns then still apply, so an
                exclusion always wins.
        """
        payload: dict = {}
        if enabled is not None:
            payload["enabled"] = enabled
        if frequency is not None:
            payload["frequency"] = frequency
        if email_recipients is not None:
            payload["email_recipients"] = email_recipients
        if include_group_changes is not None:
            payload["include_group_changes"] = include_group_changes
        if include_stream_changes is not None:
            payload["include_stream_changes"] = include_stream_changes
        if show_detailed_list is not None:
            payload["show_detailed_list"] = show_detailed_list
        if min_changes_threshold is not None:
            payload["min_changes_threshold"] = min_changes_threshold
        if send_to_discord is not None:
            payload["send_to_discord"] = send_to_discord
        if send_to_webhook is not None:
            payload["send_to_webhook"] = send_to_webhook
        if exclude_group_patterns is not None:
            payload["exclude_group_patterns"] = exclude_group_patterns
        if exclude_stream_patterns is not None:
            payload["exclude_stream_patterns"] = exclude_stream_patterns
        if include_group_patterns is not None:
            payload["include_group_patterns"] = include_group_patterns
        if include_stream_patterns is not None:
            payload["include_stream_patterns"] = include_stream_patterns
        if account_ids is not None:
            payload["account_ids"] = account_ids

        if not payload:
            return "No changes specified."

        try:
            client = get_ecm_client()
            s = await client.call_endpoint(ENDPOINTS["m3u_digest_update_settings"], body=payload)
            if not isinstance(s, dict):
                return "M3U digest settings updated."
            recipients = s.get("email_recipients") or []
            account_filter = s.get("account_ids") or []
            include_groups = s.get("include_group_patterns") or []
            include_streams = s.get("include_stream_patterns") or []
            return (
                "M3U digest settings updated: "
                f"enabled={s.get('enabled', False)}, "
                f"frequency={s.get('frequency', 'daily')}, "
                f"recipients={', '.join(recipients) if recipients else 'none'}, "
                f"Discord={s.get('send_to_discord', False)}, "
                f"webhook={s.get('send_to_webhook', False)}, "
                f"account filter={', '.join(str(a) for a in account_filter) if account_filter else 'all accounts'}, "
                f"include groups={', '.join(include_groups) if include_groups else 'none'}, "
                f"include streams={', '.join(include_streams) if include_streams else 'none'}"
            )
        except Exception as e:
            logger.error("[MCP] update_m3u_digest_settings failed: %s", e)
            return f"Error updating M3U digest settings: {e}"

    @mcp.tool()
    async def bulk_update_m3u_group_settings(
        account_id: int,
        groups: dict[str, bool],
        trigger_refresh: bool = False,
    ) -> str:
        """Enable or disable multiple stream groups on an M3U account at once.

        Settings take effect on the next M3U refresh of the account; pass
        ``trigger_refresh=True`` to start that refresh immediately after the
        save (mirrors the UI's Save & Refresh).

        Args:
            account_id: The M3U account ID
            groups: Dict of group_name -> enabled. Example: {"Sports": false, "News": false, "Movies": true}
            trigger_refresh: Start an M3U refresh of the account after saving
                (default False — the changes wait for the next refresh)
        """
        try:
            client = get_ecm_client()
            # Resolve all group names → integer channel_group ids. Backend
            # expects {"group_settings": [{"channel_group": <id>, "enabled": bool}]}.
            resolved, unresolved = await _resolve_group_ids(client, account_id, list(groups.keys()))

            # Full rows: each group's current stored state with only
            # `enabled` overlaid — Dispatcharr's upsert resets any omitted
            # field (bead igqcy).
            group_settings = [
                _full_group_row(g["current"], enabled=groups[g["name"]])
                for g in resolved
            ]
            body = {"group_settings": group_settings}
            await client.patch(f"/api/m3u/accounts/{account_id}/group-settings", json_data=body)  # contract-exempt: dynamic-key body (group names)

            changes = [
                f"{'enabled' if groups[g['name']] else 'disabled'} '{g['name']}'"
                for g in resolved
            ]
            lines = [f"Updated {len(resolved)} groups on M3U account {account_id}:"]
            if changes:
                lines.append("  " + "\n  ".join(changes))
            if unresolved:
                lines.append(
                    f"  WARNING: {len(unresolved)} group(s) not found: "
                    + ", ".join(f"'{n}'" for n in unresolved)
                )
            if resolved and trigger_refresh:
                await client.call_endpoint(
                    ENDPOINTS["m3u_refresh_account"], path_args={"account_id": account_id}
                )
                lines.append("  M3U refresh started.")
            elif resolved:
                lines.append("  Takes effect on the next M3U refresh.")
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_update_m3u_group_settings failed: %s", e)
            return f"Error updating group settings: {e}"
