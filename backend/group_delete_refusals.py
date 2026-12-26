"""Dispatcharr's channel-group delete refusals, recognised without app imports.

A leaf module (httpx only) so the Channel Pipeline executor can ask about a
refusal without importing ``channel_group_delete``'s database layer.
"""

import httpx

# The 4xx body fields a refusal's message can arrive in.
VALIDATION_FIELDS = ("error", "detail", "non_field_errors", "channel_group_id")
CHANNELS_CAUSE = "Cannot delete group with associated channels"
# Dispatcharr 0.33+ enforces this; on 0.28 the check never fired (bead iu79c).
M3U_ASSOCIATION_CAUSE = "Cannot delete group with M3U account associations"
GROUP_VALIDATION_CAUSES = (CHANNELS_CAUSE, M3U_ASSOCIATION_CAUSE)


def validation_messages(body) -> list[str]:
    """The string messages in a Dispatcharr 4xx body's known fields."""
    messages: list[str] = []
    if isinstance(body, dict):
        for field in VALIDATION_FIELDS:
            value = body.get(field)
            values = value if isinstance(value, list) else [value]
            messages.extend(v for v in values if isinstance(v, str))
    return messages


def is_m3u_association_refusal(error: BaseException) -> bool:
    """True when Dispatcharr refused a group delete because an M3U account
    links the group (a 400 since 0.33)."""
    if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code != 400:
        return False
    try:
        body = error.response.json()
    except ValueError:
        return False
    return any(
        message.startswith(M3U_ASSOCIATION_CAUSE) for message in validation_messages(body)
    )
