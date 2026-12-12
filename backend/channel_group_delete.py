"""Association-based hide policy shared by immediate and Edit Mode deletes."""

import logging
import re
from dataclasses import dataclass

import httpx
from sqlalchemy.exc import IntegrityError

from channel_group_reparent import (
    UNGROUPED_TARGET_GROUP_NAME,
    UngroupedTargetUnavailable,
)
from database import get_session
from log_utils import get_registered_sensitive_value_forms, redact_exception_text
from operator_names import (
    UNNAMED_GROUP, UNNAMED_M3U_ACCOUNT, UNREAD_GROUP, display_name, name_phrase,
)
from models import HiddenChannelGroup
from tls.redaction import redact_secret_values

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
_VALIDATION_FIELDS = ("error", "detail", "non_field_errors", "channel_group_id")
_GROUP_VALIDATION_CAUSES = (
    "Cannot delete group with associated channels",
    "Cannot delete group with M3U account associations",
)


@dataclass(frozen=True)
class HiddenGroupResult:
    """The persisted hide outcome; repeated hides create no extra journal row.

    Also carries the association that triggered the hide, so callers can name
    it. The protection fires on ANY association, whatever its sync flag, and
    a reason that says "sync settings" for a non-sync association sends the
    operator looking for settings that do not exist (bead 3ot61).
    """

    name: str
    created: bool
    m3u_account_id: int | None = None
    m3u_account_name: str = ""
    auto_channel_sync: bool = False

    @property
    def reason(self) -> str:
        """Operator-facing sentence naming the association that blocks deletion."""
        # Operator-facing: the account's name, never its ID (ly1ns).
        account = (
            f"M3U account '{self.m3u_account_name}'"
            if self.m3u_account_name
            else UNNAMED_M3U_ACCOUNT
            if self.m3u_account_id is not None
            else "an M3U account"
        )
        if self.auto_channel_sync:
            account += " (auto-sync on)"
        return (
            f"Group hidden, not deleted: it is associated with {account}. "
            "Dispatcharr does not delete a group that an M3U account is "
            "associated with. It can be deleted once no M3U account is "
            "associated with it."
        )


def _association_fields(setting: dict) -> dict:
    """The identifying fields of one ``get_all_m3u_group_settings`` row."""
    account_id = setting.get("m3u_account_id")
    return {
        "m3u_account_id": account_id if isinstance(account_id, int) else None,
        "m3u_account_name": str(setting.get("m3u_account_name") or ""),
        "auto_channel_sync": bool(setting.get("auto_channel_sync")),
    }


@dataclass(frozen=True)
class GroupAssociation:
    """An M3U account association that makes ECM hide a group, not delete it."""

    name: str
    m3u_account_id: int | None = None
    m3u_account_name: str = ""
    auto_channel_sync: bool = False

    @property
    def account_label(self) -> str:
        """The account as an operator recognises it."""
        if self.m3u_account_name:
            return f"M3U account '{self.m3u_account_name}'"
        if self.m3u_account_id is not None:
            # Operator-facing: no ID number (ly1ns).
            return UNNAMED_M3U_ACCOUNT
        return "an M3U account"


async def find_group_association(client, group_id: int) -> GroupAssociation | None:
    """Read-only half of :func:`hide_associated_group`: the association, if any.

    The one place that decides whether a group delete would only hide the
    group. ``hide_associated_group`` acts on it, and the bulk commit asks it
    before deleting channels staged on the strength of a group delete (bead
    ``enhancedchannelmanager-hjtln.14``), so the two cannot disagree.

    Raises:
        Exception: The association could not be read. Callers must treat that
            as "cannot establish the group will be deleted", never as "no
            association".
    """
    settings = await client.get_all_m3u_group_settings()
    if group_id not in settings:
        return None
    setting = settings[group_id]
    association = _association_fields(setting if isinstance(setting, dict) else {})
    groups = await client.get_channel_groups()
    # Operator-facing: no ID number (ly1ns).
    group = next((g for g in groups if g.get("id") == group_id), None)
    name = display_name(group, UNNAMED_GROUP if group is not None else UNREAD_GROUP)
    return GroupAssociation(name=name, **association)


async def hide_associated_group(client, group_id: int) -> HiddenGroupResult | None:
    """Hide an M3U-associated group before any upstream mutation.

    Args:
        client: Dispatcharr client used to resolve current associations and name.
        group_id: Dispatcharr channel group ID.

    Returns:
        The hidden group name and whether a row was inserted, or None when no
        association exists. Sync/enabled flags do not change this policy.

    Raises:
        Exception: An upstream read or database write failed. Callers must not
            proceed with deletion when protection could not be established.
    """
    found = await find_group_association(client, group_id)
    if found is None:
        return None
    name = found.name
    association = {
        "m3u_account_id": found.m3u_account_id,
        "m3u_account_name": found.m3u_account_name,
        "auto_channel_sync": found.auto_channel_sync,
    }
    with get_session() as db:
        existing = db.query(HiddenChannelGroup).filter_by(group_id=group_id).first()
        if existing is not None:
            return HiddenGroupResult(name=existing.group_name, created=False, **association)
        db.add(HiddenChannelGroup(group_id=group_id, group_name=name))
        try:
            db.commit()
        except IntegrityError:
            # Another request/process can insert after our read. Recover only
            # when the requested hidden state actually exists after rollback.
            db.rollback()
            existing = db.query(HiddenChannelGroup).filter_by(group_id=group_id).first()
            if existing is None:
                raise
            return HiddenGroupResult(name=existing.group_name, created=False, **association)
    return HiddenGroupResult(name=name, created=True, **association)


async def read_group_name(client, group_id: int) -> str | None:
    """The group's name from Dispatcharr for operator text, or ``None``.

    Best effort: a failed read, a missing group or a blank name all give
    ``None``, and the caller's text says the name could not be read
    (enhancedchannelmanager-ly1ns).
    """
    try:
        groups = await client.get_channel_groups()
    except Exception as e:  # noqa: BLE001 - a name lookup never fails the caller
        logger.warning(
            "[GROUP-DELETE] Could not read the name of group %s: %s",
            group_id, redact_exception_text(e),
        )
        return None
    for group in groups if isinstance(groups, list) else []:
        if isinstance(group, dict) and group.get("id") == group_id:
            return display_name(group, "") or None
    return None


def _redact_detail(text: str) -> str:
    # Discard entire URLs, including unknown credential-bearing path/query forms.
    # Identity/pattern redaction is the existing TLS/persistent-log policy.
    text = redact_secret_values(text, get_registered_sensitive_value_forms())
    return " ".join(_URL_RE.sub("[URL omitted]", text).split())[:500]


def group_delete_failure_detail(
    error: Exception, group_id: int, channels_moved: int = 0,
    group_name: str | None = None,
) -> str:
    """Build bounded, scrubbed group guidance without exposing raw exceptions.

    Args:
        error: Failure from the protection, reparent or delete step.
        group_id: Group identity; the caller's structured field carries it.
        group_name: The group's name for the detail's prefix. Operator text
            never shows the ID number (ly1ns); without a usable name the
            prefix says ECM could not read it.
        channels_moved: Writes already confirmed by the reparent callback.

    Returns:
        Operator-safe validation context and any landed-move advisory. Unknown
        body shapes/server faults use fixed guidance instead of raw bodies.
    """
    detail = "Could not complete group deletion. Check Dispatcharr and the group associations."
    if isinstance(error, UngroupedTargetUnavailable):
        detail = _redact_detail(str(error))
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        detail = f"Dispatcharr returned HTTP {status}. Check the group's channels and M3U account associations."
        if 400 <= status < 500:
            try:
                body = error.response.json()
            except ValueError:
                body = None
            # Never forward arbitrary metadata, nested objects, HTML, or the
            # exception string (HTTPX includes the request URL there).
            messages = []
            if isinstance(body, dict):
                for field in _VALIDATION_FIELDS:
                    value = body.get(field)
                    values = value if isinstance(value, list) else [value]
                    messages.extend(v for v in values if isinstance(v, str))
            # Normalize known producer reasons to fixed prose, rather than
            # trusting a validation message not to contain unregistered secrets.
            causes = [
                cause
                for cause in _GROUP_VALIDATION_CAUSES
                if any(message.startswith(cause) for message in messages)
            ]
            if causes:
                detail = f"Dispatcharr returned HTTP {status}: {'; '.join(causes)}."
                detail += " Refresh the group and check its channels and M3U account associations before making further changes."
    detail = f"{name_phrase({'name': group_name} if group_name is not None else None, 'Group')}: {detail}"
    if channels_moved:
        detail += (
            f" The group still exists; {channels_moved} channel(s) already moved to "
            f"'{UNGROUPED_TARGET_GROUP_NAME}' and stay moved. Check the Journal "
            "and reconcile before retrying; this operation was not retried."
        )
    return detail
