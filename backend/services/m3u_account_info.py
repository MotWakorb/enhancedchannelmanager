"""A provider's account info, as ECM may show it (bead h7xxj.2).

Dispatcharr 0.35 asks an Xtream Codes provider for its account info
(``POST /api/m3u/refresh-account-info/{profile_id}/``) and stores the reply on
the M3U profile: ``custom_properties.user_info`` (status, expiry, connection
counts, and the provider USERNAME and PASSWORD in clear, plus free text),
``custom_properties.server_info`` (the provider host), ``last_refresh`` and
``exp_date``. The account itself carries the password, server URL and a
``last_message`` that can quote the provider's whole reply.

This module builds the shape ECM returns from that: an allow-list of named
fields, each parsed to a number, a boolean, a timestamp or a short status
word. No field of the stored reply is copied through, so a credential, host or
message cannot reach the answer whatever key the provider used. The profile is
first passed through :func:`services.m3u_account_read.m3u_profile_read_shape`
as the non-admin read does (credentials, provider identity and URL patterns
removed), so even this module never sees them.

``None`` means unknown and is never turned into 0: ``max_connections`` 0 is the
provider saying 0.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from services.m3u_account_read import m3u_profile_read_shape

logger = logging.getLogger(__name__)

# Expiry within this many days reads "soon" (the UI warns).
EXPIRY_WARNING_DAYS = 7

# The provider status is a word such as "Active", "Expired", "Banned".
_STATUS_MAX_LENGTH = 32

# An Xtream Codes account (Dispatcharr ``M3UAccount.Types.XC``).
XC_ACCOUNT_TYPE = "XC"


def utc_now() -> datetime:
    """The current time (a seam for the tests)."""
    return datetime.now(timezone.utc)


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _bool_or_none(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return value.strip() == "1"
    return None


def _status_or_none(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    word = value.strip()
    if not word or len(word) > _STATUS_MAX_LENGTH or not all(c.isalnum() or c in " -_" for c in word):
        return None
    return word


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_unix(value: Any) -> Optional[datetime]:
    seconds = _int_or_none(value)
    if seconds is None or seconds == 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _iso_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refreshed_at(custom: dict) -> Optional[str]:
    parsed = _parse_iso(custom.get("last_refresh"))
    return custom["last_refresh"].strip() if parsed else None


def _expiry(profile: dict, user_info: Optional[dict], now: datetime) -> tuple[Optional[str], str, Optional[int]]:
    """``(expires_at, state, days_until_expiry)`` for one profile.

    ``state`` is ``unknown`` (nothing reported), ``none`` (the provider
    answered and reported no expiry), ``expired``, ``soon`` (within
    :data:`EXPIRY_WARNING_DAYS`) or ``ok``.
    """
    expires = _parse_iso(profile.get("exp_date"))
    if expires is None and isinstance(user_info, dict):
        expires = _parse_unix(user_info.get("exp_date"))
    if expires is None:
        answered = isinstance(user_info, dict) and user_info.get("auth") is not None
        return None, ("none" if answered else "unknown"), None
    remaining = expires - now
    days = int(remaining.total_seconds() // 86400)
    if remaining.total_seconds() <= 0:
        state = "expired"
    elif remaining.total_seconds() <= EXPIRY_WARNING_DAYS * 86400:
        state = "soon"
    else:
        state = "ok"
    return _iso_z(expires), state, days


def profile_account_info(profile: Any, *, now: Optional[datetime] = None) -> Optional[dict]:
    """The allow-listed account info of one M3U profile, or ``None`` if unreadable."""
    shaped = m3u_profile_read_shape(profile, sees_locators=False)
    if not isinstance(shaped, dict) or not isinstance(shaped.get("id"), int):
        return None
    custom = shaped.get("custom_properties")
    custom = custom if isinstance(custom, dict) else {}
    user_info = custom.get("user_info")
    user_info = user_info if isinstance(user_info, dict) else None
    expires_at, expiry, days = _expiry(shaped, user_info, now or utc_now())
    name = shaped.get("name")
    return {
        "profile_id": shaped["id"],
        "profile_name": name if isinstance(name, str) else None,
        "is_active": shaped.get("is_active") if isinstance(shaped.get("is_active"), bool) else None,
        "is_default": shaped.get("is_default") if isinstance(shaped.get("is_default"), bool) else None,
        "refreshed_at": _refreshed_at(custom),
        "provider_status": _status_or_none(user_info.get("status")) if user_info else None,
        "authenticated": _bool_or_none(user_info.get("auth")) if user_info else None,
        "is_trial": _bool_or_none(user_info.get("is_trial")) if user_info else None,
        "expires_at": expires_at,
        "expiry": expiry,
        "days_until_expiry": days,
        "max_connections": _int_or_none(user_info.get("max_connections")) if user_info else None,
        "active_connections": _int_or_none(user_info.get("active_cons")) if user_info else None,
    }


def is_xc_account(account: Any) -> bool:
    return isinstance(account, dict) and account.get("account_type") == XC_ACCOUNT_TYPE


def account_info_rows(accounts: Any, *, now: Optional[datetime] = None) -> list[dict]:
    """Every Xtream Codes account with its profiles' account info, by account id."""
    if not isinstance(accounts, list):
        return []
    moment = now or utc_now()
    rows = []
    for account in accounts:
        if not is_xc_account(account) or not isinstance(account.get("id"), int):
            continue
        profiles = account.get("profiles") if isinstance(account.get("profiles"), list) else []
        infos = [profile_account_info(p, now=moment) for p in profiles]
        name = account.get("name")
        rows.append({
            "account_id": account["id"],
            "account_name": name if isinstance(name, str) else None,
            "is_active": account.get("is_active") if isinstance(account.get("is_active"), bool) else None,
            "profiles": sorted((i for i in infos if i is not None), key=lambda i: i["profile_id"]),
        })
    return sorted(rows, key=lambda r: r["account_id"])
