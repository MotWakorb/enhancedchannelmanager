"""The radio flag on channels and streams (bead enhancedchannelmanager-svpj0).

Dispatcharr 0.32.0 added ``is_radio`` to streams and channels, a nullable
``override.is_radio`` on the per-channel override row, and a read-only
``effective_is_radio`` on channel reads (the override when set, otherwise the
channel's own value). Its M3U output writes ``radio="true"`` for a channel
whose effective value is true.

Two Dispatcharr behaviours decide where ECM writes the flag (read in the
0.35.1 source, ``apps/m3u/tasks.py``):

* An M3U refresh copies the provider's radio attribute onto every PROVIDER
  stream whenever any compared field differs, so a flag written on a provider
  stream lasts only until the next refresh. Streams have no override. ECM
  therefore changes the flag only on custom streams and refuses the rest with
  :data:`PROVIDER_STREAM_RADIO_REASON`.
* Auto-sync copies the stream's ``is_radio`` onto every channel Dispatcharr
  auto-created from it, on every refresh. The override wins over that copy.
  ECM therefore writes the flag of an auto-created channel to
  ``override.is_radio`` and the flag of any other channel to ``is_radio``.

``effective_is_radio`` is derived. ECM never sends it back.
"""

from __future__ import annotations

from typing import Any, Optional

# Channel fields a caller may never send: Dispatcharr derives them.
READ_ONLY_RADIO_FIELDS: tuple[str, ...] = ("effective_is_radio",)

PROVIDER_STREAM_RADIO_REASON = (
    "This stream comes from an M3U provider. Dispatcharr sets its radio flag "
    "from the provider on every M3U refresh, so a change here would not last. "
    "Mark the channel as radio instead, or use a custom stream."
)


class RadioFlagError(ValueError):
    """A radio write ECM refuses. ``status_code`` is the HTTP status to answer."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        # ECM-authored text, safe to show and to log (no upstream detail).
        self.message = message
        self.status_code = status_code


def refused_read_only_radio_fields(data: Any) -> list[str]:
    """The read-only radio fields present in a channel payload, sorted."""
    if not isinstance(data, dict):
        return []
    refused = {field for field in READ_ONLY_RADIO_FIELDS if field in data}
    override = data.get("override")
    if isinstance(override, dict):
        refused.update(f"override.{field}" for field in READ_ONLY_RADIO_FIELDS if field in override)
    return sorted(refused)


def read_only_radio_refusal_detail(refused: list[str]) -> str:
    named = ", ".join(refused)
    return (
        f"{named} cannot be written: Dispatcharr derives it from is_radio and "
        "the channel override. Send is_radio instead. Nothing was changed."
    )


def payload_sets_radio(data: Any) -> bool:
    """True when a channel payload writes the radio flag (directly or via the override)."""
    if not isinstance(data, dict):
        return False
    if "is_radio" in data:
        return True
    override = data.get("override")
    return isinstance(override, dict) and "is_radio" in override


def channel_is_radio(channel: Any) -> bool:
    """The channel's effective radio flag as Dispatcharr resolves it."""
    if not isinstance(channel, dict):
        return False
    if "effective_is_radio" in channel and channel["effective_is_radio"] is not None:
        return bool(channel["effective_is_radio"])
    override = channel.get("override")
    if isinstance(override, dict) and override.get("is_radio") is not None:
        return bool(override["is_radio"])
    return bool(channel.get("is_radio"))


def channel_supports_radio(channel: Any) -> bool:
    """True when a Dispatcharr channel read carries the radio fields (0.32+)."""
    return isinstance(channel, dict) and ("is_radio" in channel or "effective_is_radio" in channel)


def radio_write_payload(channel: Optional[dict], data: dict) -> dict:
    """Rewrite a channel payload's ``is_radio`` to where Dispatcharr keeps it.

    ``channel`` is the channel as last read (``{}`` or None when unknown, as
    for a channel created earlier in the same batch, which is manual). For a
    channel Dispatcharr auto-created, ``is_radio`` moves into
    ``override.is_radio`` (null clears the override, so the channel follows its
    stream again). For any other channel it stays ``is_radio`` and must be a
    boolean. Every other key is passed through untouched. Raises
    :class:`RadioFlagError` for a value or combination Dispatcharr would
    misread.
    """
    if "is_radio" not in data:
        return data
    value = data["is_radio"]
    auto_created = bool((channel or {}).get("auto_created"))
    if value is not None and not isinstance(value, bool):
        raise RadioFlagError("is_radio must be true or false.")
    if not auto_created:
        if value is None:
            raise RadioFlagError(
                "is_radio must be true or false. Only a channel Dispatcharr "
                "auto-created can follow its stream (null)."
            )
        return data
    override = data.get("override")
    if override is None and "override" in data:
        raise RadioFlagError(
            "is_radio cannot be set in the same request that deletes the channel override."
        )
    override = dict(override or {})
    if "is_radio" in override and override["is_radio"] != value:
        raise RadioFlagError("is_radio and override.is_radio disagree; send one of them.")
    override["is_radio"] = value
    out = {key: val for key, val in data.items() if key != "is_radio"}
    out["override"] = override
    return out


def stream_radio_refusal(stream: Any) -> Optional[str]:
    """Why ECM will not change this stream's radio flag, or None when it may."""
    if not isinstance(stream, dict):
        return "ECM could not read this stream."
    # Dispatcharr marks every stream it did not import from an M3U as custom
    # (a pre_save signal sets is_custom when no account is given).
    if stream.get("is_custom") is True:
        return None
    return PROVIDER_STREAM_RADIO_REASON
