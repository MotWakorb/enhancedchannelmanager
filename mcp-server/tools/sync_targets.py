"""Sync-target CRUD tools (enhancedchannelmanager-jcj0f).

Wraps backend/routers/sync_targets.py — cross-instance live-sync
destinations (a SyncTarget is a remote Dispatcharr/ECM instance this
instance can push config to, epic i39wu). Mirrors the cloud-target CRUD
posture: credentials are Fernet-encrypted at rest and every response masks
them (last-4 chars only) — these tools never decrypt or otherwise echo a
full credential value. There is no sync-target connection-test endpoint on
the backend (unlike cloud-targets) — a live sync run is the only way to
validate reachability; the sync execution engine's SSRF gate runs at that
point (see routers/sync_targets.py module docstring).

THE WRITES ARE REFUSED TO THE MCP KEY (bead so7fl). ``POST``, ``PUT`` and
``DELETE /api/sync-targets[/{id}]`` are on the backend's
``MCP_REFUSED_TOOL_ROUTES``: writing a sync target names a remote host, stores
the credentials this instance signs in to it with and decides where every
later sync sends this instance's provider credentials, so it is a human
admin's decision. ``create_sync_target``, ``update_sync_target`` and
``delete_sync_target`` therefore always get 403. They exist to say so in
words, naming the target, saying nothing was changed and pointing to
Settings > Backup & Restore > Cross-Instance Sync. ``list_sync_targets``
works, and its reads mask every credential.
"""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client
from log_redaction import redact_url_credentials
from tools._journal_residue import unwritten_note
from tools._mcp_refusal import is_mcp_refusal

logger = logging.getLogger(__name__)

#: Where an admin manages sync targets.
_HUMAN_PATH = "Settings > Backup & Restore > Cross-Instance Sync"


async def _target_label(client, target_id: int) -> str:
    """``sync target '<name>'``, or the ID when the name cannot be read."""
    try:
        target = await client.call_endpoint(
            ENDPOINTS["sync_get_target"], path_args={"target_id": target_id}
        )
    except Exception:  # noqa: BLE001 - the name is display only
        target = None
    name = target.get("name") if isinstance(target, dict) else None
    if isinstance(name, str) and name:
        return f"sync target '{name}'"
    return f"sync target {target_id}"


def _refusal_text(action: str, label: str, how: str) -> str:
    return (
        f"ECM refused to {action} {label}: the MCP key cannot {action} sync targets, "
        "because a sync target decides where this instance's provider credentials are "
        f"sent. Nothing was changed. An ECM admin can {how} in {_HUMAN_PATH}."
    )


def _shown_base_url(value) -> str:
    """A target's ``base_url`` as these tools print it (bead g1aw4).

    Userinfo (``user:pass@``) becomes ``***REDACTED***``; the scheme, host,
    port and path stay. The backend read shape redacts it already; this holds
    even for a response that does not.
    """
    if not isinstance(value, str):
        return "?"
    return redact_url_credentials(value)


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_sync_targets() -> str:
        """List all configured sync targets (cross-instance live-sync destinations).

        A target marked "moved: waiting for an admin to confirm Apply" points at
        a new address, and ECM sends it nothing, provider credentials included,
        until an ECM admin runs a preview and confirms Apply in Settings >
        Backup & Restore > Cross-Instance Sync (bead lpx5d).
        """
        try:
            client = get_ecm_client()
            targets = await client.call_endpoint(ENDPOINTS["sync_list_targets"])

            if not targets:
                return "No sync targets configured."

            lines = [f"Sync Targets ({len(targets)}):"]
            for t in targets:
                name = t.get("name", "?")
                tid = t.get("id", "?")
                enabled = "enabled" if t.get("enabled") else "disabled"
                url = _shown_base_url(t.get("base_url"))
                outcome = t.get("last_outcome")
                outcome_str = f", last_outcome={outcome}" if outcome else ""
                pending = (
                    ", moved: waiting for an admin to confirm Apply"
                    if t.get("destination_unconfirmed") else ""
                )
                lines.append(f"  {name} (id={tid}) — {enabled}, {url}{outcome_str}{pending}")
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_sync_targets failed: %s", e)
            return f"Error listing sync targets: {e}"

    @mcp.tool()
    async def create_sync_target(
        name: str,
        base_url: str,
        credentials: dict | None = None,
        enabled: bool = True,
        insecure: bool = False,
        fuzzy_stream_matching: bool = False,
        sync_logos: bool = False,
    ) -> str:
        """Create a sync target. REFUSED FOR THE MCP KEY.

        ECM refuses ``POST /api/sync-targets`` to the MCP service key with
        HTTP 403 (bead so7fl): a sync target decides where this instance's
        provider credentials are sent, so adding one is a human admin's
        decision. Calling this tool returns that refusal in words, naming the
        target, and nothing is changed. HUMAN PATH: an ECM admin adds the
        target in Settings > Backup & Restore > Cross-Instance Sync. The
        arguments follow the backend's body, so a key that is ever allowed
        sends a well-formed request; credentials are never echoed back.

        Args:
            name: Target name (must be unique).
            base_url: The remote instance's base URL (http/https only;
                config-time format check only — see backend module
                docstring for why DNS isn't resolved here). ECM refuses a
                new base URL that contains a query (?), a fragment (#), a
                backslash (\\) or a user name or password (user:pass@).
            credentials: Auth credentials for the remote instance.
            enabled: Whether this target is available for sync runs.
            insecure: Skip TLS certificate verification (not recommended).
            fuzzy_stream_matching: Use fuzzy matching when reconciling
                streams against the remote instance.
            sync_logos: Opt this target into the logo replication slice
                (default off — logos then stream to the remote one missed
                file at a time; the sync path never bulk-deletes the
                remote's logos).
        """
        try:
            client = get_ecm_client()
            body: dict = {
                "name": name,
                "base_url": base_url,
                "enabled": enabled,
                "insecure": insecure,
                "fuzzy_stream_matching": fuzzy_stream_matching,
                "sync_logos": sync_logos,
            }
            if credentials is not None:
                body["credentials"] = credentials

            result = await client.call_endpoint(ENDPOINTS["sync_create_target"], body=body)
            tid = result.get("id", "?") if isinstance(result, dict) else "?"
            rname = result.get("name", name) if isinstance(result, dict) else name
            return f"Sync target created: '{rname}' (id={tid})"
        except Exception as e:
            if is_mcp_refusal(e):
                logger.info("[MCP] create_sync_target refused to the MCP key (403)")
                return _refusal_text("add", f"sync target '{name}'", "add it")
            logger.error("[MCP] create_sync_target failed: %s", e)
            return f"Error creating sync target: {e}"

    @mcp.tool()
    async def update_sync_target(
        target_id: int,
        name: str | None = None,
        base_url: str | None = None,
        credentials: dict | None = None,
        enabled: bool | None = None,
        insecure: bool | None = None,
        fuzzy_stream_matching: bool | None = None,
        sync_logos: bool | None = None,
        schedules_direct_password: str | None = None,
    ) -> str:
        """Update a sync target. REFUSED FOR THE MCP KEY.

        ECM refuses ``PUT /api/sync-targets/{id}`` to the MCP service key with
        HTTP 403 (bead so7fl): changing a sync target can repoint where this
        instance's provider credentials are sent, so it is a human admin's
        decision. Calling this tool returns that refusal in words, naming the
        target, and nothing is changed. HUMAN PATH: an ECM admin uses the
        target's Edit button in Settings > Backup & Restore > Cross-Instance
        Sync. The arguments follow the backend's body: only provided fields
        change.

        Moving the target (bead ev1y8): a new base_url needs, in the same
        call, ``credentials`` when the target stores any, and
        ``schedules_direct_password`` when it stores a Schedules Direct
        password, so stored secrets are never sent to a new address.

        Args: same semantics as create_sync_target; omit any field you
            don't want to change.
            schedules_direct_password: write-only. A value replaces the stored
                Schedules Direct password, an empty string removes it, and
                omitting it keeps it. Never echoed back.
        """
        client = get_ecm_client()
        try:
            payload = {}
            if name is not None:
                payload["name"] = name
            if base_url is not None:
                payload["base_url"] = base_url
            if credentials is not None:
                payload["credentials"] = credentials
            if enabled is not None:
                payload["enabled"] = enabled
            if insecure is not None:
                payload["insecure"] = insecure
            if fuzzy_stream_matching is not None:
                payload["fuzzy_stream_matching"] = fuzzy_stream_matching
            if sync_logos is not None:
                payload["sync_logos"] = sync_logos
            if schedules_direct_password is not None:
                payload["schedules_direct_password"] = schedules_direct_password

            if not payload:
                return "No changes specified."

            result = await client.call_endpoint(
                ENDPOINTS["sync_update_target"], path_args={"target_id": target_id}, body=payload,
            )
            rname = result.get("name", "?") if isinstance(result, dict) else "?"
            return f"Sync target {target_id} updated: name='{rname}'."
        except Exception as e:
            if is_mcp_refusal(e):
                logger.info("[MCP] update_sync_target refused to the MCP key (403)")
                label = await _target_label(client, target_id)
                return _refusal_text("change", label, "change it with the target's Edit button")
            logger.error("[MCP] update_sync_target failed: %s", e)
            return f"Error updating sync target {target_id}: {e}"

    @mcp.tool()
    async def delete_sync_target(target_id: int, confirm: bool = False) -> str:
        """Delete a sync target. NOT USABLE OVER MCP.

        ECM refuses ``DELETE /api/sync-targets/{id}`` to the MCP service key
        with HTTP 403 (bead so7fl): deleting a target also removes its
        scheduled sync, which is a human admin's decision. With
        ``confirm=True`` this tool says so, names the target, and confirms
        nothing was changed. HUMAN PATH: an ECM admin deletes the target in
        Settings > Backup & Restore > Cross-Instance Sync.

        CONFIRM GATING (bd-onazy convention): the first call (confirm=False,
        the default) fetches the target and returns a preview naming it,
        deleting NOTHING. ``confirm=True`` sends the delete, which ECM refuses
        as described above.

        Args:
            target_id: The sync target ID to delete.
            confirm: Set True on the second call to perform the deletion.
        """
        client = get_ecm_client()
        try:
            if not confirm:
                target = await client.call_endpoint(
                    ENDPOINTS["sync_get_target"], path_args={"target_id": target_id}
                )
                name = target.get("name", "?") if isinstance(target, dict) else "?"
                url = _shown_base_url(target.get("base_url")) if isinstance(target, dict) else "?"
                return (
                    f"Sync target '{name}' ({url}) would be deleted with confirm=True, "
                    "but ECM refuses this delete to the MCP key, so nothing would change. "
                    f"An ECM admin can delete it in {_HUMAN_PATH}."
                )
            # Bead hjtln.7: 200 with journalRowsUnwritten (was a 204).
            result = await client.call_endpoint(
                ENDPOINTS["sync_delete_target"], path_args={"target_id": target_id}
            )
            return f"Sync target {target_id} deleted." + unwritten_note(result)
        except Exception as e:
            if confirm and is_mcp_refusal(e):
                logger.info("[MCP] delete_sync_target refused to the MCP key (403)")
                label = await _target_label(client, target_id)
                return _refusal_text("delete", label, "delete it")
            logger.error("[MCP] delete_sync_target failed: %s", e)
            return f"Error deleting sync target {target_id}: {e}"
