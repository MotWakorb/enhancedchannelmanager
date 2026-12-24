"""What an ECM read of an M3U account may show (bead enhancedchannelmanager-nqob0).

Dispatcharr returns an account with its stored provider password in
``password``, and an Xtream Codes account's profiles carry the provider's own
reply to the login, which echoes the username and password, in
``profiles[].custom_properties.user_info``. ECM passed both through to every
signed-in caller. These helpers build the shape ECM returns instead.

Every caller:

* ``password`` is removed. ``password_configured`` says whether one is
  stored, as the settings read does for its secrets (``smtp_password_configured``
  and the rest): a boolean, not a partial mask, because the M3U edit form only
  needs to know whether to say "leave blank to keep". The redaction
  placeholder a standard backup restores reads as not stored
  (:func:`credential_sentinel.credential_is_present`).
* each profile's cached reply loses every credential-named key.
* ``last_message`` is scrubbed: Dispatcharr copies upstream errors into it,
  and an error can quote the request URL with its credentials.

A caller that is not a human admin (``sees_locators=False``: a signed-in
non-admin, or the MCP service principal) also gets no value that locates or
names the subscription. ``server_url`` is cut to ``scheme://host[:port]``
(a playlist URL often carries the credentials in its path or query), and the
username and each profile's search and replace patterns (which exist to swap
one set of credentials in a stream URL for another) are withheld. Names,
types, status and counts stay, which is what the non-admin pages list.

The helpers copy what they change and never mutate their input: the write
routes check the account object Dispatcharr returned (bead ekmum) and must
see the stored password.
"""
from __future__ import annotations

from credential_sentinel import (
    CREDENTIAL_SECRET_KEYS,
    PROVIDER_IDENTITY_KEYS,
    REDACTION_SENTINEL,
    credential_is_present,
)
from log_utils import journal_url_origin, redact_stored_credentials

# The most characters a mask (``***`` plus the last four) has; see
# :func:`is_password_placeholder`.
_MASK_PREFIX = "***"
_MASK_MAX_LENGTH = len(_MASK_PREFIX) + 4
_PROFILE_PATTERN_KEYS = ("search_pattern", "replace_pattern")


def is_password_placeholder(value: object) -> bool:
    """True when a written password is a placeholder ECM shows, not a secret.

    ECM's redaction sentinel (``***REDACTED***``) and the read mask the sync
    and cloud targets use (``***`` and up to 4 characters) are refused on
    write, as for the sync targets (bead ev1y8): saved as the password, they
    would replace the real one and fail at the provider. A longer value that
    starts with ``***`` is a real password.

    Args:
        value: The ``password`` a write body carries.

    Returns:
        True when the value is one of ECM's placeholders.
    """
    if not isinstance(value, str):
        return False
    if value == REDACTION_SENTINEL:
        return True
    return value.startswith(_MASK_PREFIX) and len(value) <= _MASK_MAX_LENGTH


def _without_keys(mapping: dict, keys: frozenset[str]) -> dict:
    return {k: v for k, v in mapping.items() if not (isinstance(k, str) and k.lower() in keys)}


def m3u_profile_read_shape(profile, *, sees_locators: bool):
    """The shape of one M3U account profile an ECM read returns.

    Args:
        profile: A profile as Dispatcharr returned it. Anything that is not a
            dict comes back as it is.
        sees_locators: True for a human admin, or with auth off.

    Returns:
        A copy without the cached provider credentials, and without the
        username and URL patterns when ``sees_locators`` is false.
    """
    if not isinstance(profile, dict):
        return profile
    shaped = dict(profile)
    hidden = CREDENTIAL_SECRET_KEYS if sees_locators else CREDENTIAL_SECRET_KEYS | PROVIDER_IDENTITY_KEYS
    custom = shaped.get("custom_properties")
    if isinstance(custom, dict) and isinstance(custom.get("user_info"), dict):
        shaped["custom_properties"] = {
            **custom, "user_info": _without_keys(custom["user_info"], hidden),
        }
    if not sees_locators:
        for key in _PROFILE_PATTERN_KEYS:
            if key in shaped:
                shaped[key] = None
    return shaped


def m3u_account_read_shape(account, *, sees_locators: bool):
    """The shape of one M3U account an ECM read returns.

    Args:
        account: An account as Dispatcharr returned it. Anything that is not
            a dict comes back as it is.
        sees_locators: True for a human admin, or with auth off.

    Returns:
        A copy with ``password`` replaced by ``password_configured`` and the
        profiles shaped by :func:`m3u_profile_read_shape`; without the
        username, and with the server URL cut to its origin, when
        ``sees_locators`` is false.
    """
    if not isinstance(account, dict):
        return account
    shaped = _without_keys(account, CREDENTIAL_SECRET_KEYS)
    shaped["password_configured"] = credential_is_present(account.get("password"))
    if "last_message" in shaped:
        shaped["last_message"] = redact_stored_credentials(shaped["last_message"])
    if not sees_locators:
        if "server_url" in shaped:
            shaped["server_url"] = journal_url_origin(shaped["server_url"])
        if "username" in shaped:
            shaped["username"] = None
    if isinstance(shaped.get("profiles"), list):
        shaped["profiles"] = [
            m3u_profile_read_shape(profile, sees_locators=sees_locators)
            for profile in shaped["profiles"]
        ]
    return shaped


def m3u_accounts_read_shape(accounts, *, sees_locators: bool):
    """:func:`m3u_account_read_shape` over a list; a non-list comes back as it is."""
    if not isinstance(accounts, list):
        return accounts
    return [m3u_account_read_shape(a, sees_locators=sees_locators) for a in accounts]


def m3u_profiles_read_shape(profiles, *, sees_locators: bool):
    """:func:`m3u_profile_read_shape` over a list; a non-list comes back as it is."""
    if not isinstance(profiles, list):
        return profiles
    return [m3u_profile_read_shape(p, sees_locators=sees_locators) for p in profiles]
