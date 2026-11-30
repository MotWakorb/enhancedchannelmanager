"""Tell the MCP caller when a change landed but its Journal row did not.

Bead ``enhancedchannelmanager-hjtln.7``. ECM's synchronous mutations carry
``journalRowsUnwritten`` on their response (bead ftidn): ``0`` normally, and
the number of Journal rows ECM could not write otherwise. The change itself
landed, so the right advice is "do not retry", not "it failed".
"""
from __future__ import annotations

from typing import Any


def unwritten_note(result: Any) -> str:
    """A sentence to append to a tool's success line, or ``""``.

    Reads ``journalRowsUnwritten`` from an object response. Anything else
    (an older backend's empty ``204``, a non-object body) has nothing to
    report, so it adds nothing.
    """
    if not isinstance(result, dict):
        return ""
    count = result.get("journalRowsUnwritten")
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return ""
    if count == 1:
        return (
            " The Journal row recording this could not be written; "
            "the change landed, so do not retry it."
        )
    return (
        f" {count} Journal rows recording this could not be written; "
        "the change landed, so do not retry it."
    )
