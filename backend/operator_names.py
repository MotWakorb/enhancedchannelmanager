"""Names for operator-facing text.

Operator-facing text (notifications, digests, task results, Journal rows and
errors the UI shows) names things; it never shows their ID numbers. IDs stay in
log lines and machine fields (enhancedchannelmanager-78qyx,
enhancedchannelmanager-ly1ns).

Dispatcharr can return an entity with a missing, null or blank name. The text
then describes it in words, with no number: each caller passes the phrase for
its noun, such as ``"an EPG source with no name"``.
"""
from collections.abc import Mapping
from typing import Any

#: An M3U account Dispatcharr returns with no usable name.
UNNAMED_M3U_ACCOUNT = "an M3U account with no name"
UNREAD_M3U_ACCOUNT = "an M3U account whose name ECM could not read"
#: An M3U account Dispatcharr no longer has, whose name ECM never recorded.
REMOVED_M3U_ACCOUNT = "an account removed in Dispatcharr"
#: Channels and streams with no usable name, and streams ECM has no record of.
UNNAMED_CHANNEL = "a channel with no name"
UNNAMED_STREAM = "a stream with no name"
UNREAD_STREAM = "a stream whose name ECM could not read"
#: An EPG source Dispatcharr returns with no usable name.
UNNAMED_EPG_SOURCE = "an EPG source with no name"
#: A channel group Dispatcharr returns with no usable name, and one ECM could
#: not look up at all.
UNNAMED_GROUP = "a group with no name"
UNREAD_GROUP = "a group whose name ECM could not read"
#: The same pair for a channel profile.
UNNAMED_CHANNEL_PROFILE = "a channel profile with no name"
UNREAD_CHANNEL_PROFILE = "a channel profile whose name ECM could not read"


def usable_name(value: Any) -> str | None:
    """``value`` when it is a non-blank string, else ``None``."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def display_name(entity: Any, unnamed: str) -> str:
    """The entity's ``name`` for operator-facing text, or ``unnamed``.

    ``entity`` is a Dispatcharr object as a dict; ``None`` (the lookup found
    nothing) and anything without a usable ``name`` give ``unnamed``.
    """
    name = entity.get("name") if isinstance(entity, Mapping) else None
    return usable_name(name) or unnamed


def name_phrase(entity: Any, noun: str) -> str:
    """``noun`` and the entity's quoted name, for a sentence an operator reads.

    ``channel 'ESPN'``; with no usable name, ``channel with no name``; and when
    the lookup found nothing (``entity`` is ``None``), ``channel whose name ECM
    could not read``. Never the entity's ID number.
    """
    if entity is None:
        return f"{noun} whose name ECM could not read"
    name = usable_name(entity.get("name")) if isinstance(entity, Mapping) else None
    if name is None:
        return f"{noun} with no name"
    return f"{noun} '{name}'"
