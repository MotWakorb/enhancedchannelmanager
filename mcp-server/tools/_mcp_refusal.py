"""Recognise the backend's refusal of the MCP service key (beads naqpa, so7fl).

The backend answers a route on ``auth.mcp_capabilities.MCP_REFUSED_TOOL_ROUTES``
with 403 for the MCP key, in every auth posture. The tools over those routes
(the M3U account and sync-target writes) exist so an agent can explain that
refusal by name and point the operator at the UI.
"""
import httpx


def is_mcp_refusal(error: BaseException) -> bool:
    """True when ``error`` is the backend's 403 to the MCP service key.

    ``ECMClient`` raises a ``RuntimeError`` whose cause is the
    ``httpx.HTTPStatusError``; the status is read from that, not the text, so
    a reworded refusal is still explained.
    """
    cause = error.__cause__
    return (
        isinstance(cause, httpx.HTTPStatusError)
        and cause.response is not None
        and cause.response.status_code == 403
    )
