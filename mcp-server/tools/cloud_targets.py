"""Cloud-target tools.

The Export tab's playlist-profile / generate / publish tools were removed with
the tab (beads vrrxv / 1w428). ``list_cloud_targets`` remains because cloud
storage targets are still load-bearing for DBAS backup uploads. The backing
endpoint was relocated from ``/api/export/cloud-targets`` to the dedicated
``/api/cloud-targets`` router with the Export tab's removal.

enhancedchannelmanager-jcj0f added create/update/delete/test — the surface was
list-only before. Credentials are Fernet-encrypted at rest on the backend and
every response masks them (last-4 chars only, see
``routers/cloud_targets.py::_mask_credentials``); these tools never decrypt or
otherwise echo a full credential value — they only ever forward what the
caller supplies (to the encrypted-write endpoints) and surface whatever the
backend's already-masked response contains.

enhancedchannelmanager-9kwzp.10 item 4 closed a real gap on this router:
all four CRUD endpoints carried NO route dependency at all, so any
authenticated non-admin could create, change or delete a cloud target.
They are now admin-gated (``RequireAdminIfEnabled``), a tier that on its own
admits the static MCP service principal.

THE WRITES ARE REFUSED TO THE MCP KEY (beads 04c0u.4, vphun). ``POST``,
``PATCH`` and ``DELETE /api/cloud-targets[/{id}]`` are on the backend's
``MCP_REFUSED_TOOL_ROUTES``, the sidecar allow-list in front of that gate:
writing a cloud target names the host ``tasks/dbas_backup.py`` PUTs the
operator's archive to, supplies the credentials it authenticates with, and
carries the ``insecure`` flag that turns off TLS verification for that
upload, so it is a human admin's decision. ``create_cloud_target``,
``update_cloud_target`` and ``delete_cloud_target`` therefore always get 403.
They exist to say so in words, naming the target, saying nothing was changed
and pointing to Settings > Backup & Restore > Cloud Storage Targets.
``list_cloud_targets`` works, and its reads mask every credential.

enhancedchannelmanager-9kwzp.6 had already moved BOTH connection-test endpoints
(``POST /api/cloud-targets/{target_id}/test`` and
``POST /api/cloud-targets/test``) behind ``RequireHumanAdminForOutboundTest``,
which refuses the static MCP service principal. Bead
enhancedchannelmanager-2u4e0 additionally makes that gate enforce while
authentication is disabled, on any instance that holds an operator identity.
``test_cloud_target`` therefore cannot succeed over MCP on any install that has
ever created a user; its
docstring records the refusal and the human path.
"""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client
from tools._journal_residue import unwritten_note
from tools._mcp_refusal import is_mcp_refusal

logger = logging.getLogger(__name__)

#: Where an admin manages cloud storage targets.
_HUMAN_PATH = "Settings > Backup & Restore > Cloud Storage Targets"


async def _target_label(client, target_id: int) -> str:
    """``cloud target '<name>'``, or the ID when the name cannot be read.

    There is no single-target read contract here, so the name comes from the
    masked list read.
    """
    try:
        targets = await client.call_endpoint(ENDPOINTS["cloud_list_targets"])
    except Exception:  # noqa: BLE001 - the name is display only
        targets = None
    match = next(
        (t for t in (targets or []) if isinstance(t, dict) and t.get("id") == target_id),
        None,
    )
    name = match.get("name") if match else None
    if isinstance(name, str) and name:
        return f"cloud target '{name}'"
    return f"cloud target {target_id}"


def _refusal_text(action: str, label: str, how: str) -> str:
    return (
        f"ECM refused to {action} {label}: the MCP key cannot {action} cloud storage "
        "targets, because a cloud target decides where this instance's backups and "
        f"the credentials for them are sent. Nothing was changed. An ECM admin can "
        f"{how} in {_HUMAN_PATH}."
    )


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_cloud_targets() -> str:
        """List configured cloud storage targets (DBAS backup upload destinations)."""
        try:
            client = get_ecm_client()
            targets = await client.call_endpoint(ENDPOINTS["cloud_list_targets"])

            if not targets:
                return "No cloud targets configured."

            lines = [f"Found {len(targets)} cloud targets:"]
            for t in targets:
                name = t.get("name", "Unknown")
                tid = t.get("id", "?")
                ttype = t.get("type", t.get("provider", "unknown"))
                lines.append(f"  {name} (id={tid}) — {ttype}")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_cloud_targets failed: %s", e)
            return f"Error listing cloud targets: {e}"

    @mcp.tool()
    async def create_cloud_target(
        name: str,
        provider_type: str,
        credentials: dict,
        upload_path: str = "/",
        enabled: bool = True,
    ) -> str:
        """Create a cloud storage target. REFUSED FOR THE MCP KEY.

        ECM refuses ``POST /api/cloud-targets`` to the MCP service key with
        HTTP 403 (beads 04c0u.4, vphun): a cloud target decides where this
        instance's DBAS backups and the credentials for that upload are sent,
        so adding one is a human admin's decision. Calling this tool returns
        that refusal in words, naming the target, and nothing is changed.
        HUMAN PATH: an ECM admin adds the target in Settings > Backup &
        Restore > Cloud Storage Targets. The arguments follow the backend's
        body, so a key that is ever allowed sends a well-formed request;
        credentials are never echoed back.

        Args:
            name: Target name (must be unique).
            provider_type: One of "s3", "gdrive", "webdav", "dropbox".
                ("onedrive" is accepted by the API but DEFERRED this release —
                its test/upload paths refuse with "not supported".)
            credentials: Provider-specific credential dict (e.g. access_key/
                secret_key for s3; base_url/username/password for webdav;
                refresh_token/app_key and optional app_secret for dropbox).
            upload_path: Path/prefix within the target to upload backups to.
            enabled: Whether this target is available for use.
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["cloud_create_target"],
                body={
                    "name": name,
                    "provider_type": provider_type,
                    "credentials": credentials,
                    "upload_path": upload_path,
                    "enabled": enabled,
                },
            )
            tid = result.get("id", "?") if isinstance(result, dict) else "?"
            rname = result.get("name", name) if isinstance(result, dict) else name
            return f"Cloud target created: '{rname}' (id={tid}, provider={provider_type})"
        except Exception as e:
            if is_mcp_refusal(e):
                logger.info("[MCP] create_cloud_target refused to the MCP key (403)")
                return _refusal_text("add", f"cloud target '{name}'", "add it")
            logger.error("[MCP] create_cloud_target failed: %s", e)
            return f"Error creating cloud target: {e}"

    @mcp.tool()
    async def update_cloud_target(
        target_id: int,
        name: str | None = None,
        provider_type: str | None = None,
        credentials: dict | None = None,
        upload_path: str | None = None,
        enabled: bool | None = None,
    ) -> str:
        """Update a cloud storage target. REFUSED FOR THE MCP KEY.

        ECM refuses ``PATCH /api/cloud-targets/{id}`` to the MCP service key
        with HTTP 403 (beads 04c0u.4, vphun): changing a cloud target can
        repoint where this instance's backups are uploaded, so it is a human
        admin's decision. Calling this tool returns that refusal in words,
        naming the target, and nothing is changed. HUMAN PATH: an ECM admin
        edits the target in Settings > Backup & Restore > Cloud Storage
        Targets. The arguments follow the backend's body: only provided
        fields change.

        Credentials, if provided, are re-encrypted wholesale (the new dict
        REPLACES the stored one; it is not merged field-by-field).
        The new dict must hold every key the provider requires, and a
        provider_type change must come with credentials for the new provider;
        otherwise the update is refused (422) and nothing changes. Send the
        real values: the masked values a read returns ("***" and up to 4
        characters), the {"error": "Could not decrypt"} a read returns for
        credentials ECM cannot decrypt, and the "***REDACTED***" placeholder
        are refused (400).

        Args:
            target_id: The cloud target ID to update.
            name: New name.
            provider_type: New provider type — "s3", "gdrive", "webdav" or
                "dropbox" ("onedrive" is deferred this release).
            credentials: New credential dict (replaces the stored one).
            upload_path: New upload path/prefix.
            enabled: Whether this target is available for use.
        """
        client = get_ecm_client()
        try:
            payload = {}
            if name is not None:
                payload["name"] = name
            if provider_type is not None:
                payload["provider_type"] = provider_type
            if credentials is not None:
                payload["credentials"] = credentials
            if upload_path is not None:
                payload["upload_path"] = upload_path
            if enabled is not None:
                payload["enabled"] = enabled

            if not payload:
                return "No changes specified."

            result = await client.call_endpoint(
                ENDPOINTS["cloud_update_target"], path_args={"target_id": target_id}, body=payload,
            )
            rname = result.get("name", "?") if isinstance(result, dict) else "?"
            return f"Cloud target {target_id} updated: name='{rname}'."
        except Exception as e:
            if is_mcp_refusal(e):
                logger.info("[MCP] update_cloud_target refused to the MCP key (403)")
                label = await _target_label(client, target_id)
                return _refusal_text("change", label, "edit it")
            logger.error("[MCP] update_cloud_target failed: %s", e)
            return f"Error updating cloud target {target_id}: {e}"

    @mcp.tool()
    async def delete_cloud_target(target_id: int, confirm: bool = False) -> str:
        """Delete a cloud storage target. NOT USABLE OVER MCP.

        ECM refuses ``DELETE /api/cloud-targets/{id}`` to the MCP service key
        with HTTP 403 (beads 04c0u.4, vphun): a target in use for DBAS backup
        uploads makes those backups fail once it is gone, which is a human
        admin's decision. With ``confirm=True`` this tool says so, names the
        target, and confirms nothing was changed. HUMAN PATH: an ECM admin
        deletes the target in Settings > Backup & Restore > Cloud Storage
        Targets.

        CONFIRM GATING (bd-onazy convention): the first call (confirm=False,
        the default) looks up the target and returns a preview naming it,
        deleting NOTHING. ``confirm=True`` sends the delete, which ECM refuses
        as described above.

        Args:
            target_id: The cloud target ID to delete.
            confirm: Set True on the second call to perform the deletion.
        """
        client = get_ecm_client()
        try:
            if not confirm:
                targets = await client.call_endpoint(ENDPOINTS["cloud_list_targets"])
                match = next((t for t in (targets or []) if t.get("id") == target_id), None)
                if not match:
                    return f"Cloud target {target_id} not found."
                name = match.get("name", "?")
                provider = match.get("provider_type", match.get("type", "?"))
                return (
                    f"Cloud target '{name}' ({provider}) would be deleted with confirm=True, "
                    "but ECM refuses this delete to the MCP key, so nothing would change. "
                    f"An ECM admin can delete it in {_HUMAN_PATH}."
                )
            # Bead hjtln.7: 200 with journalRowsUnwritten (was a 204).
            result = await client.call_endpoint(
                ENDPOINTS["cloud_delete_target"], path_args={"target_id": target_id}
            )
            return f"Cloud target {target_id} deleted." + unwritten_note(result)
        except Exception as e:
            if confirm and is_mcp_refusal(e):
                logger.info("[MCP] delete_cloud_target refused to the MCP key (403)")
                label = await _target_label(client, target_id)
                return _refusal_text("delete", label, "delete it")
            logger.error("[MCP] delete_cloud_target failed: %s", e)
            return f"Error deleting cloud target {target_id}: {e}"

    @mcp.tool()
    async def test_cloud_target(
        target_id: int | None = None,
        provider_type: str | None = None,
        credentials: dict | None = None,
    ) -> str:
        """Test connectivity to a cloud storage target. NOT USABLE OVER MCP.

        REFUSED FOR THE MCP CREDENTIAL whenever ECM authentication is enabled
        (bead enhancedchannelmanager-9kwzp.6), and since bead
        enhancedchannelmanager-2u4e0 also whenever authentication is DISABLED on
        an instance that already holds an operator identity. Both backing endpoints,
        ``POST /api/cloud-targets/{target_id}/test`` and
        ``POST /api/cloud-targets/test``, carry
        ``RequireHumanAdminForOutboundTest``, which rejects the static MCP
        service principal with HTTP 403 and the body "The MCP service
        principal cannot run connection tests." Calling this tool returns that
        403 as an error string. It is the designed outcome, not a
        misconfiguration and not a permission an operator can grant to the MCP
        key: a connection test sends credentials to a host the caller can name
        and reports the upstream verdict back. In the saved-target mode those
        credentials are the target's own stored ones, decrypted by the backend,
        which the caller never had to know. That is an outbound probe reserved
        for a human operator identity.

        HUMAN PATH: an ECM admin runs it from the UI, Settings tab, Cloud
        Storage Targets card, via the "Test Connection" button on the target
        (or the test control inside the target editor for an unsaved
        credential set). There is no MCP equivalent, and no argument to this
        tool changes the outcome.

        The one case where this tool still works is an install with
        authentication turned off, because the gate no-ops when
        ``require_auth`` is false or setup is incomplete. Do not rely on that.

        Two modes, both refused as described above:
          - Saved target: pass target_id to test an already-configured
            target (the backend uses its stored, decrypted credentials).
          - Inline: pass provider_type + credentials to test BEFORE saving.

        Args:
            target_id: ID of a saved cloud target to test.
            provider_type: Provider type for an inline test (required if
                target_id is omitted) — "s3", "gdrive", "webdav" or "dropbox"
                ("onedrive" tests refuse as deferred this release).
            credentials: Credential dict for an inline test (required if
                target_id is omitted).
        """
        try:
            client = get_ecm_client()
            if target_id is not None:
                result = await client.call_endpoint(
                    ENDPOINTS["cloud_test_target"], path_args={"target_id": target_id}
                )
            else:
                if not provider_type or credentials is None:
                    return (
                        "Provide either target_id, or both provider_type and "
                        "credentials for an inline test."
                    )
                result = await client.call_endpoint(
                    ENDPOINTS["cloud_test_target_inline"],
                    body={"provider_type": provider_type, "credentials": credentials},
                )

            success = result.get("success") if isinstance(result, dict) else False
            message = result.get("message", "") if isinstance(result, dict) else ""
            status = "SUCCESS" if success else "FAILED"
            return f"Connection test {status}: {message}"
        except Exception as e:
            logger.error("[MCP] test_cloud_target failed: %s", e)
            return f"Error testing cloud target: {e}"
