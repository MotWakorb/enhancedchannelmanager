"""What newer Dispatcharr versions refuse on a restore, checked before sending
(bead enhancedchannelmanager-wh220).

A backup taken on an older Dispatcharr can carry values a newer destination
now refuses with 400. Each rule here mirrors the upstream validator it names
(Dispatcharr v0.35.1 source), so a restore can fix the value or report it,
and its dry run predicts the same outcome.

* ``stream_settings.m3u_hash_key`` (0.35, ``core/serializers.py``
  ``CoreSettingsSerializer.validate``): every write of the group must carry a
  comma-separated list of known fields, at least one, with no unknown field
  (``apps/m3u/utils.py`` ``parse_m3u_hash_keys(strict=True)``).
* ``proxy_settings`` (0.34, ``ProxySettingsSerializer``): five fields are
  required and every declared number has a range; undeclared keys are dropped
  upstream.
* user ``username`` and ``custom_properties.xc_password`` (0.29,
  ``apps/accounts/serializers.py`` ``SAFE_CREDENTIAL_RE``): only letters,
  digits and ``. _ @ -``.
* user ``custom_properties.navOrder`` and ``hiddenNav`` (0.21,
  ``apps/accounts/serializers.py`` ``validate_nav_array``): a list of at most
  50 strings, each one of ``VALID_NAV_ITEM_IDS`` (bead v24bg). The list is the
  same in every release from v0.21.0 to v0.35.1.

Pure functions, no app imports. Values here are non-secret configuration; the
user rules only answer yes or no and never echo the credential.
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional

STREAM_SETTINGS_KEY = "stream_settings"
PROXY_SETTINGS_KEY = "proxy_settings"

# apps/m3u/utils.py M3U_HASH_KEY_FIELDS.
M3U_HASH_KEY_FIELDS: frozenset[str] = frozenset({"name", "url", "tvg_id", "m3u_id", "group"})
# The value Dispatcharr seeded on install (core/migrations/0009_m3u_hash_settings).
DEFAULT_M3U_HASH_KEY = "url"

# core/serializers.py ProxySettingsSerializer: field -> (kind, min, max, required).
PROXY_SETTINGS_SCHEMA: dict[str, tuple[str, float, float, bool]] = {
    "buffering_timeout": ("int", 0, 300, True),
    "buffering_speed": ("float", 0.1, 10.0, True),
    "redis_chunk_ttl": ("int", 10, 3600, True),
    "channel_shutdown_delay": ("int", 0, 300, True),
    "channel_init_grace_period": ("int", 0, 300, True),
    "channel_client_wait_period": ("int", 0, 300, False),
    "new_client_behind_seconds": ("int", 0, 120, False),
    "init_min_buffer_seconds": ("int", 0, 120, False),
    "init_buffer_max_wait_seconds": ("int", 0, 120, False),
    "stream_startup_timeout": ("int", 1, 120, False),
    "connection_timeout": ("int", 1, 120, False),
    "max_retries": ("int", 1, 10, False),
    "stream_retry_timeout": ("int", 0, 30, False),
}
# core/models.py CoreSettings.PROXY_SETTING_DEFAULTS (numeric fields).
PROXY_SETTING_DEFAULTS: dict[str, float] = {
    "buffering_timeout": 15,
    "buffering_speed": 1.0,
    "redis_chunk_ttl": 60,
    "channel_shutdown_delay": 0,
    "channel_init_grace_period": 60,
    "channel_client_wait_period": 5,
    "new_client_behind_seconds": 6,
    "init_min_buffer_seconds": 2,
    "init_buffer_max_wait_seconds": 3,
    "stream_startup_timeout": 8,
    "connection_timeout": 10,
    "max_retries": 3,
    "stream_retry_timeout": 3,
}

# apps/accounts/serializers.py SAFE_CREDENTIAL_RE.
_SAFE_CREDENTIAL_RE = re.compile(r"[A-Za-z0-9._@-]+")

# apps/accounts/serializers.py VALID_NAV_ITEM_IDS and validate_nav_array.
VALID_NAV_ITEM_IDS: frozenset[str] = frozenset({
    "channels", "vods", "sources", "guide", "dvr",
    "stats", "plugins", "integrations", "system", "settings",
})
NAV_FIELDS: tuple[str, ...] = ("navOrder", "hiddenNav")
NAV_VALIDATED_SINCE: tuple[int, int] = (0, 21)
MAX_NAV_ITEMS = 50
# A dropped entry is named in the restore report. A crafted backup can hold any
# text there, so each name is cut to this many characters.
_NAV_NAME_LIMIT = 40

# Settings keys whose value depends on the destination's current value.
SETTINGS_NEEDING_DESTINATION = frozenset({STREAM_SETTINGS_KEY, PROXY_SETTINGS_KEY})


def parse_m3u_hash_key(raw: Any) -> tuple[list[str], int]:
    """``(known fields in order without repeats, count of unknown tokens)``.

    Mirrors ``parse_m3u_hash_keys``: split on commas, strip, drop blanks. A
    non-string has no fields.
    """
    if not isinstance(raw, str):
        return [], 0
    fields: list[str] = []
    unknown = 0
    for token in raw.split(","):
        field = token.strip()
        if not field:
            continue
        if field not in M3U_HASH_KEY_FIELDS:
            unknown += 1
        elif field not in fields:
            fields.append(field)
    return fields, unknown


def m3u_hash_key_unknown_fields(raw: Any) -> list[str]:
    """The tokens of ``raw`` that are not hash key fields, in order, once each.

    Bead p85z2: :func:`parse_m3u_hash_key` counts them; a refusal names them.
    A non-string has none.
    """
    if not isinstance(raw, str):
        return []
    unknown: list[str] = []
    for token in raw.split(","):
        field = token.strip()
        if field and field not in M3U_HASH_KEY_FIELDS and field not in unknown:
            unknown.append(field)
    return unknown


def m3u_hash_key_is_valid(raw: Any) -> bool:
    """True when Dispatcharr 0.35 accepts ``raw`` as is (after normalising)."""
    fields, unknown = parse_m3u_hash_key(raw)
    return bool(fields) and unknown == 0


def needs_destination_value(setting_name: str, value: Any) -> bool:
    """True when adjusting ``value`` needs the destination's current value."""
    if setting_name == STREAM_SETTINGS_KEY:
        raw = value.get("m3u_hash_key") if isinstance(value, dict) else None
        return not parse_m3u_hash_key(raw)[0]
    if setting_name == PROXY_SETTINGS_KEY and isinstance(value, dict):
        return any(
            _number(value.get(field), kind) is None
            for field, (kind, _lo, _hi, required) in PROXY_SETTINGS_SCHEMA.items()
            if required or field in value
        )
    return False


def adjust_setting(
    setting_name: str, value: Any, destination_value: Any = None
) -> tuple[Any, list[str]]:
    """Return ``(value to send, notes)`` for one archived settings group.

    ``destination_value`` is the group's current value on the destination
    (``None`` when unknown). Notes are short sentences for the restore report;
    they name fields and Dispatcharr's limits, never an archived value.
    Groups other than the two checked here pass through unchanged.
    """
    if setting_name == STREAM_SETTINGS_KEY and isinstance(value, dict):
        return _adjust_stream_settings(value, destination_value)
    if setting_name == PROXY_SETTINGS_KEY and isinstance(value, dict):
        return _adjust_proxy_settings(value, destination_value)
    return value, []


def _adjust_stream_settings(value: dict, destination_value: Any) -> tuple[dict, list[str]]:
    fields, unknown = parse_m3u_hash_key(value.get("m3u_hash_key"))
    notes: list[str] = []
    if fields:
        if unknown:
            notes.append(
                "stream_settings: dropped %d M3U hash key field(s) this Dispatcharr "
                "does not know; kept %s." % (unknown, ",".join(fields))
            )
        return {**value, "m3u_hash_key": ",".join(fields)}, notes
    current = (
        destination_value.get("m3u_hash_key") if isinstance(destination_value, dict) else None
    )
    current_fields, _ = parse_m3u_hash_key(current)
    if current_fields:
        chosen = ",".join(current_fields)
        notes.append(
            "stream_settings: the backup has no usable M3U hash key, which this "
            "Dispatcharr requires; kept the destination's (%s)." % chosen
        )
    else:
        chosen = DEFAULT_M3U_HASH_KEY
        notes.append(
            "stream_settings: neither the backup nor the destination has a usable "
            "M3U hash key, which this Dispatcharr requires; set it to %s." % chosen
        )
    return {**value, "m3u_hash_key": chosen}, notes


def _number(raw: Any, kind: str) -> Optional[float]:
    """``raw`` as a finite number of ``kind``, or ``None`` when it is not one."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        number = float(raw)
    elif isinstance(raw, str):
        try:
            number = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    if kind == "int":
        return float(round(number))
    return number


def _as_kind(number: float, kind: str):
    return int(number) if kind == "int" else number


def _adjust_proxy_settings(value: dict, destination_value: Any) -> tuple[dict, list[str]]:
    adjusted = dict(value)
    notes: list[str] = []
    current = destination_value if isinstance(destination_value, dict) else {}
    for field, (kind, low, high, required) in PROXY_SETTINGS_SCHEMA.items():
        if field not in value and not required:
            continue
        number = _number(value.get(field), kind)
        if number is None:
            fallback = _number(current.get(field), kind)
            if fallback is None or not low <= fallback <= high:
                fallback = float(PROXY_SETTING_DEFAULTS[field])
                source = "Dispatcharr's default"
            else:
                source = "the destination's value"
            adjusted[field] = _as_kind(fallback, kind)
            missing = field not in value
            notes.append(
                "proxy_settings: %s was %s in the backup; used %s (%s)."
                % (
                    field,
                    "missing" if missing else "not a number",
                    source,
                    _as_kind(fallback, kind),
                )
            )
            continue
        clamped = min(max(number, low), high)
        if clamped != number:
            notes.append(
                "proxy_settings: %s was outside this Dispatcharr's range %s-%s; set to %s."
                % (field, _as_kind(low, kind), _as_kind(high, kind), _as_kind(clamped, kind))
            )
        adjusted[field] = _as_kind(clamped, kind)
    return adjusted, notes


def credential_charset_ok(value: Any) -> bool:
    """True when Dispatcharr 0.29+ accepts ``value`` as a username or XC password."""
    return isinstance(value, str) and _SAFE_CREDENTIAL_RE.fullmatch(value) is not None


def _nav_entry_name(entry: Any) -> str:
    text = entry if isinstance(entry, str) else str(entry)
    if len(text) > _NAV_NAME_LIMIT:
        text = text[:_NAV_NAME_LIMIT] + "..."
    return "'%s'" % text if isinstance(entry, str) else text


def filter_nav_array(value: Any) -> tuple[Optional[list[str]], list[str]]:
    """Return ``(entries Dispatcharr 0.21+ accepts, names of the entries dropped)``.

    Mirrors ``validate_nav_array``, which refuses the whole user when one entry
    is unknown. The kept entries keep their order. ``None`` in place of the
    list means the value was not a list at all, so the field must be left out
    (Dispatcharr then uses its default navigation). Repeats are removed only
    when there are more than ``MAX_NAV_ITEMS`` known entries, the one other
    case upstream refuses.

    Args:
        value: The archived ``navOrder`` or ``hiddenNav`` value.

    Returns:
        The list to send (or ``None``) and printable, bounded names of what
        was dropped, for the restore report.
    """
    if not isinstance(value, list):
        return None, [_nav_entry_name(value)]
    kept: list[str] = []
    dropped: list[str] = []
    for entry in value:
        if isinstance(entry, str) and entry in VALID_NAV_ITEM_IDS:
            kept.append(entry)
        else:
            dropped.append(_nav_entry_name(entry))
    if len(kept) > MAX_NAV_ITEMS:
        kept = list(dict.fromkeys(kept))
    return kept, dropped
