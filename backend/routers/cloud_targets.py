"""
Cloud storage target router — CRUD and connection-test endpoints for the
cloud storage targets that DBAS backup uploads to.

These endpoints back the cloud-destination management UI (Settings → Backup)
and the ``list_cloud_targets`` MCP tool. They were historically served by the
(removed) Export tab's router under ``/api/export``; with the Export tab gone
(beads vrrxv / 1w428) the surface was relocated here under ``/api/cloud-targets``
to match the documented backup API contract (``docs/api.md`` → Cloud
destination endpoints). DBAS backup (``tasks/dbas_backup.py``) consumes the
``CloudStorageTarget`` rows these endpoints manage.
"""
import logging
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from auth import RequireAdminIfEnabled, RequireHumanAdminForOutboundTest
from cloud_storage import SUPPORTED_PROVIDERS, get_adapter
from cloud_storage.crypto import encrypt_credentials, decrypt_credentials
from cloud_storage.gdrive_ids import FOLDER_ID_REFUSED, FolderIdError, validate_folder_id
from cloud_storage.onedrive_adapter import (
    _onedrive_segments,
    _validate_drive_id,
    _validate_tenant_id,
)
from cloud_storage.remote_path import RemotePathError, validate_upload_path
from database import get_session
from export_models import CloudStorageTarget
import journal
import journal_residue
from credential_echo import UNREADABLE_CREDENTIALS_ERROR, refuse_credential_echo
from credential_sentinel import collect_credential_values
from log_utils import exception_type_text, redact_exception, redact_exception_text
from obfuscate import redact_text_url_credentials, scrub_credential_values

logger = logging.getLogger(__name__)


def _credential_strings(value, out: set) -> set:
    """Every string leaf of a credentials value (nested dicts and lists too)."""
    if isinstance(value, str):
        out.add(value)
    elif isinstance(value, dict):
        for item in value.values():
            _credential_strings(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _credential_strings(item, out)
    return out


# Cloud adapter credential keys that ``credential_sentinel``'s canonical lists
# do not name (they cover ``password``, ``client_secret``, ``access_token``
# and ``username``, but not S3's or Dropbox's key names, the Google service
# account blob or the OneDrive tenant and client ids). Without them the client
# message would return an S3 secret key (review S21-3). Read from
# ``cloud_storage/*_adapter.py``.
_CLOUD_SECRET_KEYS = frozenset({
    "access_key_id",       # s3
    "secret_access_key",   # s3
    "service_account_json",  # gdrive
    "app_key",             # dropbox
    "app_secret",          # dropbox
    "client_id",           # onedrive
    "tenant_id",           # onedrive (S15-5 names tenant ids)
})


def _client_secret_values(creds) -> frozenset:
    """The values swept from a message returned to the client.

    ``credential_sentinel.collect_credential_values`` (secret and identity
    keys) plus :data:`_CLOUD_SECRET_KEYS`. Region, bucket, endpoint, WebDAV
    base URL and folder id are not secret and stay readable (review S21-3).
    """
    secrets, identities = collect_credential_values(creds)
    extra: set = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and key.lower() in _CLOUD_SECRET_KEYS and isinstance(value, str):
                    extra.add(value)
                walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(creds)
    return frozenset(secrets | identities | extra)


def _redact_request_credentials(text: str, creds, *, client: bool = False) -> str:
    """Remove the request's own credential values from ``text``.

    A connection test's credentials are never registered as sensitive values
    (the inline test's are not even saved), so the shared log scrub cannot
    know them, and an SDK error can quote a tenant id, key id or token
    fragment (enhancedchannelmanager-f88y3.21, review item S15-5). The values
    are replaced in the spellings ``obfuscate.scrub_credential_values`` knows
    (raw, percent-, JSON- and CSV-escaped).

    For the log (the default) every string value is swept. For a message
    returned to the client (``client=True``) only the secret and identity
    values of :func:`_client_secret_values` are, so the operator still reads
    the region, bucket and endpoint (review S21-3). Fails closed.

    Known limits (review S21-4/S21-5); none of these is caught here:

    * a case variant of a value (the match is exact);
    * a value the SDK re-encodes in a spelling not listed above, such as
      base64 (an HTTP Basic header);
    * a single field inside a JSON-string blob (``service_account_json``):
      the whole blob is swept, but an error quoting only its ``private_key``
      or ``client_email`` is not;
    * a value under four characters, which is left so that it does not
      rewrite unrelated text;
    * the sweep is a substring replace, so a value that is part of a longer
      word (a username ``admin`` in ``administrator``) masks that part of the
      word. Cosmetic only: nothing is revealed.
    """
    try:
        values = _client_secret_values(creds) if client else frozenset(
            _credential_strings(creds, set())
        )
        return scrub_credential_values(text, secrets=values)
    except Exception:  # noqa: BLE001 - a scrub failure must not leak the text
        return "***REDACTED***"


def _test_result_body(result, creds) -> dict:
    """The response for an adapter's ``ConnectionTestResult``.

    A failure message is adapter text built from the SDK error, so the
    request's secret and identity values are swept from it. A success message is
    ECM's own (``Connected to bucket '<name>'``) and is returned as is, so a
    bucket or folder name that is also a credential value still reads back.
    """
    message = result.message
    if not result.success:
        message = _redact_request_credentials(message, creds, client=True)
        # The client sweep keeps ``endpoint_url`` readable, but botocore quotes
        # it whole, user-info included. Strip URL credentials and keep the
        # host (review S21-6). Fails closed.
        try:
            message = redact_text_url_credentials(message)
        except Exception:  # noqa: BLE001 - a scrub failure must not leak the text
            message = "***REDACTED***"
    return {
        "success": result.success,
        "message": message,
        "provider_info": result.provider_info,
    }

router = APIRouter(prefix="/api/cloud-targets", tags=["Backup"])


# ---------------------------------------------------------------------------
# Cloud Storage Target Pydantic models
# ---------------------------------------------------------------------------


def _validate_onedrive_credentials(provider_type: Optional[str], creds: Optional[dict]) -> Optional[dict]:
    """If provider_type is onedrive, validate tenant_id/drive_id shape.

    Rejects SSRF-prone identifiers at the API boundary. See CodeQL alerts
    1361 and 1362 and bead enhancedchannelmanager-zbt74.
    """
    if provider_type != "onedrive" or not creds:
        return creds
    tenant_id = creds.get("tenant_id")
    if tenant_id is not None:
        try:
            _validate_tenant_id(tenant_id)
        except ValueError as exc:
            raise ValueError(f"credentials.tenant_id: {exc}") from exc
    drive_id = creds.get("drive_id")
    # A blank Drive ID is left to the required-key check, which names it
    # (bead hqn9c); only a value is shape-checked.
    if drive_id is not None and not (isinstance(drive_id, str) and not drive_id.strip()):
        try:
            _validate_drive_id(drive_id)
        except ValueError as exc:
            raise ValueError(f"credentials.drive_id: {exc}") from exc
    for key in ("folder_path", "upload_folder_path"):
        if creds.get(key):
            try:
                _onedrive_segments(creds[key])
            except RemotePathError as exc:
                raise ValueError(f"credentials.{key}: {exc}") from exc
    return creds


def _check_upload_path(value: Optional[str]) -> Optional[str]:
    """Normalise an Upload Path, refusing one that leaves the target's root.

    ``/x//y/`` is stored as ``x/y``, the same form the backup task uploads to
    (bead v3h1u).
    """
    if value is None:
        return None
    try:
        return validate_upload_path(value)
    except RemotePathError as exc:
        raise ValueError(f"upload_path: {exc}") from exc


def _reject_reserved_credential_keys(creds: Optional[dict]) -> Optional[dict]:
    """Refuse a credentials dict that smuggles the RESERVED ``insecure`` key.

    PR #743 review item 2 (0i2vt.8): TLS policy is derived ONLY from the
    top-level ``insecure`` flag (persisted on ``CloudStorageTarget.insecure``,
    audited on every skip). Before this guard, an arbitrary
    ``credentials.insecure`` key silently disabled verification on the
    saved/inline test paths while scheduled uploads overrode it from the
    column — a split-brain where a test could succeed against an endpoint the
    real upload would refuse (or vice versa). Reject-loudly at the API
    boundary; the saved-test path additionally strips the key from LEGACY
    stored rows before overriding from the column.
    """
    if creds and "insecure" in creds:
        raise ValueError(
            "credentials.insecure is reserved — use the top-level 'insecure' "
            "flag to control TLS verification"
        )
    return creds


def _validate_gdrive_credentials(provider_type: Optional[str], creds: Optional[dict]) -> Optional[dict]:
    """If provider_type is gdrive, refuse a Folder ID that is not a Drive ID (bead 9buo8).

    The text names the Folder ID and never quotes it. A blank or missing one
    is left to :func:`_require_complete_credentials`.
    """
    if provider_type != "gdrive" or not creds:
        return creds
    folder_id = creds.get("folder_id")
    if folder_id is None or (isinstance(folder_id, str) and folder_id.strip() == ""):
        return creds
    try:
        validate_folder_id(folder_id)
    except FolderIdError:
        raise ValueError(f"credentials.folder_id: {FOLDER_ID_REFUSED}") from None
    return creds


def _validate_dropbox_credentials(provider_type: Optional[str], creds: Optional[dict]) -> Optional[dict]:
    """If provider_type is dropbox, refuse a refresh token without the app key.

    The token endpoint needs the app key as ``client_id``, so such a set could
    never authenticate (bead nponj). The message names keys only.
    """
    if provider_type != "dropbox" or not creds:
        return creds
    if _present(creds.get("refresh_token")) and not _present(creds.get("app_key")):
        raise ValueError("credentials.app_key: a Dropbox refresh_token needs the app_key")
    return creds


def _validate_request_credentials(provider_type: Optional[str], creds: Optional[dict]) -> Optional[dict]:
    """Shared credential validation for every cloud-target request model."""
    _reject_reserved_credential_keys(creds)
    _validate_gdrive_credentials(provider_type, creds)
    _validate_dropbox_credentials(provider_type, creds)
    return _validate_onedrive_credentials(provider_type, creds)


class CloudTargetCreateRequest(BaseModel):
    name: str
    provider_type: Literal["s3", "gdrive", "webdav", "onedrive", "dropbox"]
    credentials: dict
    upload_path: str = "/"
    enabled: bool = True
    # Top-level TLS-verification skip (persists to CloudStorageTarget.insecure).
    # The ONLY way to weaken TLS — credentials.insecure is rejected above.
    insecure: bool = False

    @field_validator("credentials")
    @classmethod
    def _check_credentials(cls, v, info):
        return _validate_request_credentials(info.data.get("provider_type"), v)

    @field_validator("upload_path")
    @classmethod
    def _check_upload_path(cls, v):
        return _check_upload_path(v)


class CloudTargetUpdateRequest(BaseModel):
    name: Optional[str] = None
    provider_type: Optional[Literal["s3", "gdrive", "webdav", "onedrive", "dropbox"]] = None
    credentials: Optional[dict] = None
    upload_path: Optional[str] = None
    enabled: Optional[bool] = None
    insecure: Optional[bool] = None

    @field_validator("credentials")
    @classmethod
    def _check_credentials(cls, v, info):
        return _validate_request_credentials(info.data.get("provider_type"), v)

    @field_validator("upload_path")
    @classmethod
    def _check_upload_path(cls, v):
        return _check_upload_path(v)


class CloudTargetTestRequest(BaseModel):
    provider_type: Literal["s3", "gdrive", "webdav", "onedrive", "dropbox"]
    credentials: dict
    # Inline-test TLS opt-out — same semantics as the saved target's column so
    # a pre-save test exercises the same policy the scheduled upload will use.
    insecure: bool = False

    @field_validator("credentials")
    @classmethod
    def _check_credentials(cls, v, info):
        return _validate_request_credentials(info.data.get("provider_type"), v)


# The keys each adapter cannot work without, read from its constructor in
# ``cloud_storage/*_adapter.py`` (a missing one is a ``KeyError`` there, or a
# ``ValueError`` for WebDAV). Everything else a provider takes is optional.
# WebDAV also accepts the legacy ``url`` spelling of ``base_url``.
_REQUIRED_CREDENTIAL_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "s3": (("bucket_name",), ("access_key_id",), ("secret_access_key",)),
    "gdrive": (("service_account_json",), ("folder_id",)),
    "webdav": (("base_url", "url"),),
    # drive_id: app-only sign-in has no default drive (bead hqn9c).
    "onedrive": (("client_id",), ("client_secret",), ("tenant_id",), ("drive_id",)),
    # A refresh token (with the app key, checked by
    # ``_validate_dropbox_credentials``) or a legacy access token (bead nponj).
    "dropbox": (("refresh_token", "access_token"),),
}

# The form's label for a required key whose name alone would not tell the
# operator which box to fill. A refusal names the key as "<label> (<key>)".
_REQUIRED_KEY_LABELS = {"drive_id": "Drive ID"}


def _present(value) -> bool:
    if isinstance(value, str):
        return value.strip() != ""
    return value is not None


def _missing_required_credentials(provider_type: str, creds: dict) -> list[str]:
    """The required credential keys ``creds`` lacks for ``provider_type``.

    A key holding a blank string counts as missing. Returns key NAMES only,
    so the result is safe to put in a response or a log line.
    """
    missing = []
    for alternatives in _REQUIRED_CREDENTIAL_KEYS.get(provider_type, ()):
        if not any(_present(creds.get(key)) for key in alternatives):
            missing.append(alternatives[0])
    return missing


def _require_complete_credentials(provider_type: str, creds: dict) -> None:
    """Refuse (422) a credential set that lacks a required key (bead …-ybr3u).

    The write REPLACES the stored set, never merges into it, so a partial
    dict would be stored as the whole set and every later upload would fail.
    All-or-nothing: omit ``credentials`` to keep the stored set, or send a
    complete one. Optional keys may be left out, which is how a caller clears
    them on purpose (anonymous WebDAV, the default S3 region).
    """
    missing = _missing_required_credentials(provider_type, creds)
    if missing:
        named = [
            "%s (%s)" % (_REQUIRED_KEY_LABELS[key], key) if key in _REQUIRED_KEY_LABELS else key
            for key in missing
        ]
        raise HTTPException(
            status_code=422,
            detail=(
                "Incomplete credentials for provider '%s': missing %s. "
                "Credentials replace the whole stored set, so send every "
                "required key, or omit credentials to keep the stored set."
                % (provider_type, ", ".join(named))
            ),
        )


def _refuse_credential_echo(creds) -> None:
    """400 when ``credentials`` echoes a read instead of a secret (bead 2vnvb).

    A read returns :func:`_mask_credentials` values, or the unreadable shape
    when the ciphertext cannot be decrypted. Sent back on create or update,
    the masks would pass the completeness check and replace the real secret.
    The check is the one sync targets use (:mod:`credential_echo`).
    """
    refuse_credential_echo(creds, log_tag="CLOUD-TARGETS", subject="Cloud target")


def _mask_credentials(creds: dict) -> dict:
    """Mask sensitive credential values, showing only last 4 chars."""
    masked = {}
    for key, value in creds.items():
        if isinstance(value, str) and len(value) > 8:
            masked[key] = "***" + value[-4:]
        elif isinstance(value, str):
            masked[key] = "***"
        elif isinstance(value, dict):
            masked[key] = _mask_credentials(value)
        else:
            masked[key] = value
    return masked


# ---------------------------------------------------------------------------
# Cloud Storage Target CRUD
# ---------------------------------------------------------------------------

@router.get("")
async def list_cloud_targets(_admin=RequireAdminIfEnabled):
    """List all cloud storage targets with masked credentials. Admin only.

    bead 9kwzp.10 item 4: this router carried no dependency on ANY of its four
    CRUD routes, so any authenticated non-admin reached every one of them. All
    four now require admin. All four also stay on the PLAIN admin tier, which
    admits the MCP service principal; see :func:`create_cloud_target` for why
    the writes landed there. End to end, the sidecar allow-list in front of
    this gate refuses the three writes to the MCP key
    (``auth.mcp_capabilities.MCP_REFUSED_TOOL_ROUTES``, bead 04c0u.4), and the
    MCP write tools explain that refusal (bead vphun). This read stays allowed.

    For this read specifically, admitting the principal is cheap: every
    credential in the response is masked to its last four characters by
    :func:`_mask_credentials`, so no stored secret is recoverable through it.
    """
    db = get_session()
    try:
        targets = db.query(CloudStorageTarget).order_by(CloudStorageTarget.name).all()
        result = []
        for t in targets:
            data = t.to_dict(mask_credentials=True)
            # Decrypt and re-mask to show last 4 chars
            try:
                decrypted = decrypt_credentials(t.credentials)
                data["credentials"] = _mask_credentials(decrypted)
            except Exception:
                data["credentials"] = {"error": UNREADABLE_CREDENTIALS_ERROR}
            result.append(data)
        return result
    finally:
        db.close()


@router.post("", status_code=201)
async def create_cloud_target(
    req: CloudTargetCreateRequest,
    _admin=RequireAdminIfEnabled,
):
    """Create a new cloud storage target with encrypted credentials. Admin only.

    bead 9kwzp.10 item 4. The defect this fixes is the missing admin tier: the
    route wrote Fernet-encrypted credentials for any authenticated non-admin,
    while bead 9kwzp.6 had already put both ``/test`` verbs behind the
    human-admin gate — so a caller could create a credential-bearing target and
    not be allowed to test it. Admin is now required, here and on
    :func:`update_cloud_target` and :func:`delete_cloud_target`.

    The MCP service principal stays ADMITTED on all three at this gate, by
    product decision. Bead jcj0f shipped ``create_cloud_target`` /
    ``update_cloud_target`` / ``delete_cloud_target`` as MCP tools
    deliberately. Bead 04c0u.4 later put the three writes on
    ``auth.mcp_capabilities.MCP_REFUSED_TOOL_ROUTES``, so the sidecar refuses
    them to the MCP key before this gate is reached, and the three tools now
    explain that refusal and point to the UI (bead vphun).

    What it would have bought, recorded so the trade is visible rather than
    implied: a write names the host ``tasks/dbas_backup.py`` PUTs the
    operator's archive to, supplies the credentials it authenticates with, and
    sets ``insecure``, which turns off TLS verification for that upload, so an
    update can repoint a flow the operator already configured. Encryption at
    rest and the last-4 masking bound DISCLOSURE of a stored credential and say
    nothing about redirection. What remains in force is that the caller must be
    an admin: the plain gate closes the non-admin half completely, and the
    outbound-policy write (``PATCH /api/settings/security``) and both ``/test``
    verbs still refuse this principal.
    """
    # Before the completeness check: an echoed read (masked values, the
    # placeholder, the unreadable shape) gets the 400 that says so (bead 2vnvb).
    _refuse_credential_echo(req.credentials)
    _require_complete_credentials(req.provider_type, req.credentials)
    db = get_session()
    try:
        existing = db.query(CloudStorageTarget).filter(CloudStorageTarget.name == req.name).first()
        if existing:
            raise HTTPException(status_code=409, detail=f"Target with name '{req.name}' already exists")

        encrypted = encrypt_credentials(req.credentials)
        target = CloudStorageTarget(
            name=req.name,
            provider_type=req.provider_type,
            credentials=encrypted,
            upload_path=req.upload_path,
            enabled=req.enabled,
            insecure=req.insecure,
        )
        db.add(target)
        db.commit()
        db.refresh(target)

        journaled = journal.log_entry(
            category="backup",
            action_type="create",
            entity_name=target.name,
            description=f"Created cloud target '{target.name}' ({target.provider_type})",
            entity_id=target.id,
        )

        data = target.to_dict(mask_credentials=True)
        data["credentials"] = _mask_credentials(req.credentials)
        logger.info("[CLOUD-TARGETS] Created cloud target id=%s name=%s provider=%s", target.id, target.name, target.provider_type)
        return journal_residue.respond(
            data, [journaled], context=f"create cloud target {target.id}", log_tag="CLOUD-TARGETS",
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.warning("[CLOUD-TARGETS] Failed to create cloud target: %s", redact_exception(e))
        # Fixed text: the exception can quote a credential (f88y3.21).
        raise HTTPException(
            status_code=500,
            detail="Failed to create cloud target: %s" % exception_type_text(e),
        )
    finally:
        db.close()


@router.patch("/{target_id}")
async def update_cloud_target(
    target_id: int,
    req: CloudTargetUpdateRequest,
    _admin=RequireAdminIfEnabled,
):
    """Update a cloud storage target. Admin only.

    bead 9kwzp.10 item 4, and the sharpest member of the group: this is the
    route that can repoint a destination the operator ALREADY configured and
    that the backup task ALREADY uploads to. Credentials are re-encrypted if
    provided. See :func:`create_cloud_target` for the full verdict, including
    why the MCP service principal is admitted anyway.
    """
    db = get_session()
    try:
        target = db.query(CloudStorageTarget).filter(CloudStorageTarget.id == target_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="Cloud target not found")

        # All-or-nothing (bead …-ybr3u): a credential write must be a complete
        # set for the provider the target will have after this request, and a
        # provider change must bring its own set rather than keep the old
        # provider's keys under the new type.
        effective_provider = req.provider_type or target.provider_type
        if req.credentials is not None:
            _refuse_credential_echo(req.credentials)
            _require_complete_credentials(effective_provider, req.credentials)
            # The request model checks only a provider_type sent in the body;
            # a credentials-only update has the stored one, so every
            # provider's checks run again here against it (beads 9buo8,
            # 4upwh). Each message names the key and never quotes the value.
            try:
                _validate_request_credentials(effective_provider, req.credentials)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        elif effective_provider != target.provider_type:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Changing the provider requires a complete credential set "
                    "for '%s'; the stored credentials belong to '%s'."
                    % (effective_provider, target.provider_type)
                ),
            )

        if req.name is not None and req.name != target.name:
            existing = db.query(CloudStorageTarget).filter(
                CloudStorageTarget.name == req.name, CloudStorageTarget.id != target_id
            ).first()
            if existing:
                raise HTTPException(status_code=409, detail=f"Target with name '{req.name}' already exists")
            target.name = req.name

        if req.provider_type is not None:
            target.provider_type = req.provider_type
        if req.upload_path is not None:
            target.upload_path = req.upload_path
        if req.enabled is not None:
            target.enabled = req.enabled
        if req.insecure is not None:
            target.insecure = req.insecure
        if req.credentials is not None:
            target.credentials = encrypt_credentials(req.credentials)

        db.commit()
        db.refresh(target)

        journaled = journal.log_entry(
            category="backup",
            action_type="update",
            entity_name=target.name,
            description=f"Updated cloud target '{target.name}'",
            entity_id=target.id,
        )

        data = target.to_dict(mask_credentials=True)
        try:
            decrypted = decrypt_credentials(target.credentials)
            data["credentials"] = _mask_credentials(decrypted)
        except Exception as decrypt_err:
            # Decryption can fail if FERNET_KEY rotated since the row was written;
            # fall back to the masked-credentials placeholder from to_dict() so
            # the API still returns the rest of the target metadata.
            logger.warning(
                "[CLOUD-TARGETS] Could not decrypt credentials for target %s for masked echo: %s",
                target_id,
                redact_exception_text(decrypt_err),
            )
        logger.info("[CLOUD-TARGETS] Updated cloud target id=%s", target_id)
        return journal_residue.respond(
            data, [journaled], context=f"update cloud target {target_id}", log_tag="CLOUD-TARGETS",
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.warning(
            "[CLOUD-TARGETS] Failed to update cloud target %s: %s",
            target_id, redact_exception(e),
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to update cloud target: %s" % exception_type_text(e),
        )
    finally:
        db.close()


@router.delete("/{target_id}")
async def delete_cloud_target(
    target_id: int,
    _admin=RequireAdminIfEnabled,
):
    """Delete a cloud storage target. Admin only.

    bead 9kwzp.10 item 4. Same gate as its create/update siblings: removing the
    destination the backup task uploads to silently ends off-box retention of
    the operator's archives, which is the availability half of the same
    control. See :func:`create_cloud_target`.

    Answers ``200`` with ``{"journalRowsUnwritten": n}`` (bead hjtln.7, PO
    decision 2026-11-29; it was a body-free ``204``). ``n`` is ``0`` normally
    and ``1`` when the Journal row could not be written, which is also logged
    at ERROR by identifier.
    """
    db = get_session()
    try:
        target = db.query(CloudStorageTarget).filter(CloudStorageTarget.id == target_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="Cloud target not found")

        name = target.name
        db.delete(target)
        db.commit()

        journaled = journal.log_entry(
            category="backup",
            action_type="delete",
            entity_name=name,
            description=f"Deleted cloud target '{name}'",
            entity_id=target_id,
        )
        logger.info("[CLOUD-TARGETS] Deleted cloud target id=%s name=%s", target_id, name)
        # Bead hjtln.7: the lost-row count rides on the 200 (ftidn contract);
        # respond() also logs a lost row at ERROR by identifier.
        return journal_residue.respond(
            {}, [journaled],
            context=f"delete cloud target {target_id}",
            log_tag="CLOUD-TARGETS",
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.warning(
            "[CLOUD-TARGETS] Failed to delete cloud target %s: %s",
            target_id, redact_exception(e),
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to delete cloud target: %s" % exception_type_text(e),
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Cloud Storage Test Connection
# ---------------------------------------------------------------------------


def _audit_insecure_test(
    target_id: Optional[int], target_name: str, provider_type: str
) -> None:
    """Audit row for a connection test that SKIPS TLS verification.

    Mirrors ``tasks.dbas_backup.DbasBackupTask._audit_insecure`` (the upload
    path's row) so the insecure-TLS audit fires on test paths the same as on
    uploads — PR #743 review item 2, requirement (d). Best-effort, never fails
    the test call.
    """
    try:
        # ECM's own connection behaviour on a test call, not a mutation (bead
        # ftidn): logged by identifier when lost; the test response is not
        # widened for it.
        journal_residue.note(
            journal.log_entry(
                category="backup_outbound",
                action_type="cloud_test_insecure_tls",
                entity_name=target_name,
                entity_id=target_id,
                description=(
                    "TLS verification SKIPPED (insecure=true) for %s target "
                    "'%s' (id=%s) on a cloud-target connection test" % (
                        provider_type, target_name, target_id,
                    )
                ),
                user_initiated=True,
            ),
            kind=journal_residue.LIFECYCLE,
            context=f"cloud_test_insecure_tls target {target_id}",
            log_tag="CLOUD-TARGETS",
        )
    except Exception as e:  # pragma: no cover — journal best-effort
        logger.warning(
            "[CLOUD-TARGETS] Failed to journal insecure-test audit: %s", redact_exception_text(e)
        )


def _adapter_credentials(creds: dict, insecure: bool) -> dict:
    """Derive the adapter's credential dict with ONE TLS policy source.

    Strips any (legacy) ``insecure`` key riding inside the stored credentials
    and injects the authoritative top-level flag — the SAME override the
    scheduled upload path applies (``tasks/dbas_backup.py``), so test behavior
    always equals upload behavior (PR #743 item 2, requirement (c)).
    """
    out = dict(creds)
    out.pop("insecure", None)
    out["insecure"] = bool(insecure)
    return out


def _deferred_provider_result(provider_type: str) -> Optional[dict]:
    """Fail-closed test result for a DEFERRED (un-hardened) provider, else None.

    A provider outside ``cloud_storage.SUPPORTED_PROVIDERS`` is deferred: its
    adapter is not yet routed through the SSRF chokepoint. No provider is
    deferred today. The config-UI "Test Connection" surface must not exercise a deferred adapter's
    raw outbound call, so this returns a non-silent "not supported" result for
    such a provider and ``None`` for a supported one (test proceeds normally).
    SEC-4, bead enhancedchannelmanager-uomwu.
    """
    if provider_type in SUPPORTED_PROVIDERS:
        return None
    return {
        "success": False,
        "message": (
            f"Provider '{provider_type}' is not supported in this release "
            "(deferred to a v0.18.x follow-up)."
        ),
    }


@router.post("/{target_id}/test")
async def test_cloud_target(
    target_id: int,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connection to a saved cloud storage target.

    bead 9kwzp.6: admin-gated, and the static MCP service principal is
    refused. This endpoint carried NO route dependency. It decrypts the
    target's STORED credentials and authenticates against the provider with
    them, then reports the verdict back — the same class as
    ``/api/settings/test-smtp`` that bead i4qrp closed. For a WebDAV target
    the stored ``base_url`` is operator-named, so the probe is also an
    outbound reach the gate has to decide the principal for.

    ``RequireAdminIfEnabled`` would NOT do here: the MCP principal carries
    ``is_admin=True``, so the plain admin gate would leave it reachable.
    """
    db = get_session()
    try:
        target = db.query(CloudStorageTarget).filter(CloudStorageTarget.id == target_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="Cloud target not found")
        provider_type = target.provider_type
        target_name = target.name
        insecure = bool(target.insecure)
        creds = decrypt_credentials(target.credentials)
    finally:
        db.close()

    deferred = _deferred_provider_result(provider_type)
    if deferred is not None:
        logger.info("[CLOUD-TARGETS] Test refused for deferred provider '%s'", provider_type)
        return deferred

    # ONE TLS policy source: the target's insecure column — never a key inside
    # the stored credentials (parity with the scheduled upload path). Audit the
    # skip BEFORE the request, same as uploads do.
    creds = _adapter_credentials(creds, insecure)
    if insecure:
        _audit_insecure_test(target_id, target_name, provider_type)

    try:
        adapter = get_adapter(provider_type, creds)
        result = await adapter.test_connection()
        return _test_result_body(result, creds)
    except FolderIdError:
        # A Google Drive target saved before the Folder ID check (bead 9buo8):
        # fixed text naming the field, never the value.
        logger.warning("[CLOUD-TARGETS] Cloud target %s has an invalid Google Drive Folder ID", target_id)
        return {"success": False, "message": FOLDER_ID_REFUSED}
    except ImportError as e:
        # CodeQL py/stack-trace-exposure (#1350): the missing-module name
        # alone (e.g. "msal", "boto3") is operational hint, not a stack trace.
        # Sanitize via ImportError.name so the only field returned is the
        # adapter dep name; do not echo the full str(e) which can include
        # interpreter paths on some platforms.
        logger.error(
            "[CLOUD-TARGETS] Cloud target test missing dependency: %s",
            _redact_request_credentials(redact_exception(e), creds),
        )
        missing = getattr(e, "name", None) or "unknown"
        return {
            "success": False,
            "message": f"Missing dependency: {missing}",
        }
    except Exception as e:
        # CodeQL py/stack-trace-exposure (#1351): log the full exception
        # (scrubbed, f88y3.15) for operator diagnosis; return generic message
        # + class to client. Cloud adapter errors can include URLs, tenant
        # IDs, or token fragments; the request's own values are swept too
        # (f88y3.21).
        logger.error(
            "[CLOUD-TARGETS] Cloud target test failed: %s",
            _redact_request_credentials(redact_exception(e), creds),
        )
        return {
            "success": False,
            "message": f"Connection test failed ({type(e).__name__})",
        }


@router.post("/test")
async def test_cloud_target_inline(
    req: CloudTargetTestRequest,
    _admin=RequireHumanAdminForOutboundTest,
):
    """Test connection with inline credentials (before saving).

    bead 9kwzp.6: admin-gated, and the static MCP service principal is
    refused. This endpoint carried NO route dependency and is the most
    caller-controlled sink of the set: the caller names the provider, the
    credentials AND (for WebDAV) the ``base_url``, and reads back whether the
    reach succeeded. That is an in-band probe with attacker-chosen
    credentials, the exact primitive bead i4qrp denied the MCP principal on
    ``/api/settings/test``.
    """
    if req.provider_type == "onedrive":
        # A OneDrive set without a Drive ID can only fail, so its test is
        # refused like its save (bead hqn9c).
        _require_complete_credentials(req.provider_type, req.credentials)
    deferred = _deferred_provider_result(req.provider_type)
    if deferred is not None:
        logger.info("[CLOUD-TARGETS] Inline test refused for deferred provider '%s'", req.provider_type)
        return deferred

    # Same single-source TLS policy as the saved-test/upload paths: the request
    # model rejected credentials.insecure; the top-level flag drives the adapter
    # and the audit row fires on a skip, exactly as uploads audit.
    creds = _adapter_credentials(req.credentials, req.insecure)
    if req.insecure:
        _audit_insecure_test(None, "(inline test)", req.provider_type)

    try:
        adapter = get_adapter(req.provider_type, creds)
        result = await adapter.test_connection()
        return _test_result_body(result, creds)
    except ImportError as e:
        # CodeQL py/stack-trace-exposure (#1352): see test_cloud_target above.
        logger.error(
            "[CLOUD-TARGETS] Inline cloud target test missing dependency: %s",
            _redact_request_credentials(redact_exception(e), creds),
        )
        missing = getattr(e, "name", None) or "unknown"
        return {
            "success": False,
            "message": f"Missing dependency: {missing}",
        }
    except Exception as e:
        # CodeQL py/stack-trace-exposure (#1353): see test_cloud_target above.
        logger.error(
            "[CLOUD-TARGETS] Inline cloud target test failed: %s",
            _redact_request_credentials(redact_exception(e), creds),
        )
        return {
            "success": False,
            "message": f"Connection test failed ({type(e).__name__})",
        }
