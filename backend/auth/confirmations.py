"""Server-enforced typed confirmations for the highest-impact operations.

bead enhancedchannelmanager-04c0u.12.1. The Settings
UI asks the operator to type a phrase before it disables authentication or
revokes the MCP API key. Until this module existed those phrases were UI-only:
the API accepted both calls from any admin caller without one. The routes that
perform these two operations now call :func:`require_typed_confirmation`, so
a script, a stale tab or a replayed request has to carry the same explicit
confirmation a human types.

The contract is deliberately narrow and exact:

* the request body carries ``confirm``, a string;
* it must equal the phrase byte for byte, the same comparison the UI's
  ``TypeToConfirmDialog`` makes (no trimming, no case folding);
* anything else is a 400 with ``code: confirmation_required`` and nothing is
  changed.

Policy: only these two operations are gated. Other typed confirmations in
the UI (including MCP key rotation) stay UI-only.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

DISABLE_AUTH_CONFIRMATION = "DISABLE AUTHENTICATION"
REVOKE_MCP_KEY_CONFIRMATION = "REVOKE MCP KEY"

CONFIRMATION_REQUIRED_CODE = "confirmation_required"


def require_typed_confirmation(
    supplied: Optional[str],
    expected: str,
    action: str,
) -> None:
    """Refuse the request unless ``supplied`` is exactly ``expected``.

    ``action`` is a short operator-facing description ("disable
    authentication"). The supplied value is never logged or echoed: a caller
    that pastes something sensitive into the wrong field must not find it in
    the log.
    """
    if supplied == expected:
        return
    logger.warning(
        "[AUTH] Refused to %s: typed confirmation %s",
        action,
        "missing" if supplied is None else "did not match",
    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "code": CONFIRMATION_REQUIRED_CODE,
            "message": (
                f'Confirmation required to {action}. Send "confirm": '
                f'"{expected}" in the request body, exactly as written.'
            ),
            "required_confirmation": expected,
        },
    )
