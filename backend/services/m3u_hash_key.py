"""An M3U account's stream identity fields (``hash_key``), bead p85z2.

Dispatcharr 0.33 added ``hash_key`` to M3U account create and update: which of
``name``, ``url``, ``tvg_id``, ``m3u_id`` and ``group`` identify a stream of that
account. ``null`` means the account uses Dispatcharr's global default (core
setting ``stream_settings.m3u_hash_key``). The value is stored in
``custom_properties.hash_key`` and read back at top level. Field order does not
matter: Dispatcharr hashes the fields sorted (``Stream.generate_hash_key``), and
an update with the same field set does not rehash (``apps/m3u/api_views.py``).

ECM's rules for a requested value (refused before Dispatcharr is called):

* ``None`` asks for the global default.
* A string is a comma-separated list. Unknown fields are refused by name, and a
  list with no field at all is refused: an empty selection is not a way to say
  "global default", ``null`` is. Spaces and repeats are removed.

The validator is the one the DBAS restore uses
(:mod:`dbas.dispatcharr_validation`), so a backup and an edit agree on what
Dispatcharr accepts.
"""
from __future__ import annotations

from typing import Any, Optional

from dbas.dispatcharr_validation import (
    M3U_HASH_KEY_FIELDS,
    m3u_hash_key_unknown_fields,
    parse_m3u_hash_key,
)

# The fields in the order the edit form shows them.
# Same set as M3U_HASH_KEY_FIELDS (pinned by tests/routers/test_p85z2_m3u_hash_key.py).
HASH_KEY_FIELD_ORDER: tuple[str, ...] = tuple(
    field for field in ("name", "url", "tvg_id", "m3u_id", "group") if field in M3U_HASH_KEY_FIELDS
)

_FIELD_LIST = ", ".join(HASH_KEY_FIELD_ORDER)

# What a change does, measured on a throwaway Dispatcharr 0.35.1 (bead p85z2;
# recorded in tests/fixtures/dispatcharr_v019_shapes_recorded.json, section
# m3u_account_hash_key_rehash_effect). Shown in the edit form's confirmation,
# the MCP tool and the API answer, so all three say the same thing.
REHASH_EFFECT = (
    "Dispatcharr recomputes the identity of every stream of this account at once "
    "(this account only). Streams keep their IDs and their channels unless two of "
    "them become identical under the new fields: Dispatcharr then merges them, "
    "deleting one and moving its channels to the one it keeps, so a channel that "
    "had both keeps one. Changing back later does not undo a merge: the deleted "
    "stream returns as a new stream on the next refresh, in no channel. It does "
    "not remove duplicates between this account and other accounts."
)


class HashKeyError(ValueError):
    """A requested hash key Dispatcharr would refuse; ``detail`` says why."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def requested_hash_key(raw: Any) -> Optional[str]:
    """The normalized hash key to send for ``raw``, or ``None`` for the default.

    Raises:
        HashKeyError: unknown fields (named) or no field at all.
    """
    if raw is None:
        return None
    unknown = m3u_hash_key_unknown_fields(raw)
    if unknown:
        raise HashKeyError(
            "hash_key has field(s) Dispatcharr does not know: "
            f"{', '.join(unknown)}. Use one or more of: {_FIELD_LIST}."
        )
    fields, _ = parse_m3u_hash_key(raw)
    if not fields:
        raise HashKeyError(
            f"hash_key must name at least one of: {_FIELD_LIST}. "
            "To use Dispatcharr's global default instead, send null."
        )
    return ",".join(fields)


def stored_hash_key(account: Any) -> Optional[str]:
    """The account's own hash key, normalized, or ``None`` when it uses the default.

    Read from the top-level field, else from ``custom_properties.hash_key``
    (where Dispatcharr stores it).
    """
    if not isinstance(account, dict):
        return None
    raw = account.get("hash_key")
    if raw is None:
        custom = account.get("custom_properties")
        raw = custom.get("hash_key") if isinstance(custom, dict) else None
    fields, _ = parse_m3u_hash_key(raw)
    return ",".join(fields) or None


def same_hash_key(a: Any, b: Any) -> bool:
    """True when ``a`` and ``b`` name the same field set (``None``/``""`` alike)."""
    return frozenset(parse_m3u_hash_key(a)[0]) == frozenset(parse_m3u_hash_key(b)[0])


def describe(hash_key: Optional[str]) -> str:
    """``hash_key`` as an operator reads it in a sentence."""
    return hash_key if hash_key else "the global default"


def global_default_from_core_settings(rows: Any) -> Optional[str]:
    """The global default from Dispatcharr's core settings rows, or ``None``.

    ``stream_settings.m3u_hash_key``; an empty or unusable value is ``None``.
    """
    if isinstance(rows, dict):
        rows = rows.get("results")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("key") == "stream_settings":
            value = row.get("value")
            raw = value.get("m3u_hash_key") if isinstance(value, dict) else None
            fields, _ = parse_m3u_hash_key(raw)
            return ",".join(fields) or None
    return None
