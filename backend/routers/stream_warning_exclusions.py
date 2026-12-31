"""Channel groups left out of the "channels without streams" warning (bead r8wd3).

``GET`` returns the list reconciled against Dispatcharr's groups (see
``stream_warning_exclusions``), so a caller only ever sees ids that still name
the group that was excluded. ``PUT`` replaces or edits it. Both are on the MCP
allow-list: the ``get_stream_warning_exclusions`` and
``update_stream_warning_exclusions`` tools read and edit the whole list, and no
field of it is refused to the MCP key.

Mounted on its own router, before nothing in particular: the paths are static
and the channel-groups router has no ``GET`` or ``PUT`` on ``/{group_id}``.
"""
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

import journal
import journal_residue
import stream_warning_exclusions as exclusions
from auth.dependencies import require_admin_for
from dispatcharr_client import get_client
from log_utils import redact_exception

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channel-groups", tags=["Channel Groups"])

ADMIN_ACTION = "change which channel groups the channels-without-streams warning skips"
_ADMIN_WRITE = require_admin_for(ADMIN_ACTION)

_GroupId = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
_UNREADABLE = (
    "Could not read the channel groups from Dispatcharr, so the excluded groups could not "
    "be checked. Nothing was changed."
)


class StreamWarningExclusionsUpdate(BaseModel):
    """Replace the list (``group_ids``), edit it (``add``/``remove``), and/or
    dismiss the notices about dropped entries."""

    model_config = ConfigDict(extra="forbid")
    group_ids: Optional[list[_GroupId]] = Field(default=None, max_length=exclusions.MAX_EXCLUDED_GROUPS)
    add: list[_GroupId] = Field(default_factory=list, max_length=exclusions.MAX_EXCLUDED_GROUPS)
    remove: list[_GroupId] = Field(default_factory=list, max_length=exclusions.MAX_EXCLUDED_GROUPS)
    dismiss_dropped: StrictBool = False

    @model_validator(mode="after")
    def _one_kind_of_edit(self):
        if self.group_ids is not None and (self.add or self.remove):
            raise ValueError("send group_ids or add/remove, not both")
        if set(self.add) & set(self.remove):
            raise ValueError("a group cannot be both added and removed")
        if self.group_ids is None and not (self.add or self.remove or self.dismiss_dropped):
            raise ValueError("nothing to change: send group_ids, add, remove or dismiss_dropped")
        return self


@router.get("/stream-warning-exclusions")
async def get_stream_warning_exclusions():
    """The excluded groups, reconciled against Dispatcharr, plus drop notices."""
    try:
        return await exclusions.read_reconciled(get_client())
    except Exception as e:  # noqa: BLE001 - an unverified list is never returned
        logger.error("[STREAM-WARNING] Could not reconcile exclusions: %s", redact_exception(e))
        raise HTTPException(status_code=503, detail=_UNREADABLE)


@router.put("/stream-warning-exclusions", dependencies=[_ADMIN_WRITE])
async def update_stream_warning_exclusions(request: StreamWarningExclusionsUpdate):
    """Change the excluded groups; ids must be live Dispatcharr groups."""
    try:
        result, before, after = await exclusions.update(
            get_client(),
            group_ids=request.group_ids,
            add=request.add,
            remove=request.remove,
            dismiss_dropped=request.dismiss_dropped,
        )
    except exclusions.ExclusionUpdateError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.error("[STREAM-WARNING] Could not update exclusions: %s", redact_exception(e))
        raise HTTPException(status_code=503, detail=_UNREADABLE)

    if before == after:
        return result
    journaled = journal.log_entry(
        category="channel",
        action_type="update",
        entity_name="Channels without streams warning",
        description=(
            f"Groups the channels-without-streams warning skips: {len(after)} "
            f"({', '.join(entry['name'] for entry in after[:20]) or 'none'})"
        ),
        before_value={"groups": before},
        after_value={"groups": after},
    )
    logger.info("[STREAM-WARNING] Excluded groups updated: %d group(s)", len(after))
    return journal_residue.respond(
        result, [journaled], context="update stream warning exclusions", log_tag="STREAM-WARNING",
    )
