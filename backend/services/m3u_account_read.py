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

* ``server_url`` loses its credential parts (bead 5ke10): a playlist URL
  often carries the subscription's username and password in its query, path
  or userinfo. ``server_url_redacted`` says whether what is shown differs
  from what is stored. The edit form shows that URL and sends it back on
  Save, so a write whose ``server_url`` is exactly the shown URL keeps the
  stored one (:func:`server_url_as_sent`), the sync-target rule of bead g1aw4.

A caller that is not a human admin (``sees_locators=False``: a signed-in
non-admin, or the MCP service principal) also gets no value that locates or
names the subscription. ``server_url`` is cut to ``scheme://host[:port]``,
and the username and each profile's search and replace patterns (which exist
to swap one set of credentials in a stream URL for another) are withheld.
Names, types, status and counts stay, which is what the non-admin pages list.

The helpers copy what they change and never mutate their input: the write
routes check the account object Dispatcharr returned (bead ekmum) and must
see the stored password.
"""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from credential_sentinel import (
    CREDENTIAL_SECRET_KEYS,
    PROVIDER_IDENTITY_KEYS,
    REDACTION_SENTINEL,
    credential_is_present,
)
from log_utils import journal_url_origin, redact_stored_credentials
from m3u_pattern_credentials import PLAYLIST_PAIR_QUERY_KEYS
from obfuscate import redact_url_credentials

# The most characters a mask (``***`` plus the last four) has; see
# :func:`is_password_placeholder`.
_MASK_PREFIX = "***"
_MASK_MAX_LENGTH = len(_MASK_PREFIX) + 4
_PROFILE_PATTERN_KEYS = ("search_pattern", "replace_pattern")
# The short credential pair a provider playlist URL can use (``?u=…&p=…``),
# masked by name on top of the shared vocabulary, as the persistent log
# does. Masking a ``p`` that is a page number costs only the display: the
# shown URL sent back still keeps the stored one. One definition, shared with
# the backup's pattern redaction, which reads the login by the same rule
# (bead xwmtp).
_PLAYLIST_PAIR_QUERY_KEYS = PLAYLIST_PAIR_QUERY_KEYS


def shown_server_url(server_url):
    """``server_url`` as a human admin's read shows it (bead 5ke10).

    The credential parts are masked by :func:`obfuscate.redact_url_credentials`
    (userinfo, credential-named query values, an Xtream Codes path pair) and
    the short ``u``/``p`` pair. The scheme, host, port, the rest of the path
    and the other query values stay. A URL with nothing to mask comes back as
    stored.

    That rule writes a path pair as the words ``user`` and ``pass``, which is
    right for a log line but not for an edit form: an admin who edits the host
    and keeps the path would save "user" and "pass" as the credentials, and
    nothing would mark the URL as masked. So every path segment the rule
    rewrote is shown as ``***REDACTED***`` instead, the mask the write side
    refuses in an edited URL (:func:`server_url_holds_mask`). The shared rule
    itself is unchanged, so log output stays as it is.

    Args:
        server_url: The stored URL. Anything that is not a non-empty string
            comes back as it is.

    Returns:
        The URL to show.
    """
    if not isinstance(server_url, str) or not server_url:
        return server_url
    shown = redact_url_credentials(server_url, _PLAYLIST_PAIR_QUERY_KEYS)
    if shown == server_url:
        return shown
    return _mask_rewritten_path_segments(server_url, shown)


def _mask_rewritten_path_segments(stored: str, shown: str) -> str:
    """``shown`` with each path segment that differs from ``stored`` masked."""
    try:
        before, after = urlsplit(stored), urlsplit(shown)
    except ValueError:
        return shown
    old, new = before.path.split("/"), after.path.split("/")
    if len(old) != len(new):
        return shown
    path = "/".join(
        segment if segment == original else REDACTION_SENTINEL
        for original, segment in zip(old, new)
    )
    if path == after.path:
        return shown
    return urlunsplit(after._replace(path=path))


def server_url_as_sent(sent, stored):
    """The stored URL when a write sent back the shown one, else what was sent.

    The edit form shows :func:`shown_server_url` and sends it back on Save;
    that means "keep the URL", not "replace the credentials with the mask".

    Args:
        sent: The ``server_url`` the write body carries.
        stored: The account's ``server_url`` as Dispatcharr returned it.

    Returns:
        ``stored`` when ``sent`` is exactly its shown form, else ``sent``.
    """
    if (
        isinstance(sent, str) and isinstance(stored, str)
        and sent != stored and sent == shown_server_url(stored)
    ):
        return stored
    return sent


def server_url_holds_mask(sent, stored) -> bool:
    """True when a written ``server_url`` still holds the mask a read shows.

    Called after :func:`server_url_as_sent`: a URL that is neither the stored
    one nor its shown form but still contains ``***REDACTED***`` is the shown
    URL with another part edited. Saved, the mask would replace the real
    credentials and the account would fail at the provider.

    Args:
        sent: The ``server_url`` the write body carries, after the keep rule.
        stored: The account's stored ``server_url``; None on create.

    Returns:
        True when the write must be refused.
    """
    return isinstance(sent, str) and sent != stored and REDACTION_SENTINEL in sent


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
        A copy with ``password`` replaced by ``password_configured``, the
        server URL shown by :func:`shown_server_url` with
        ``server_url_redacted`` beside it, and the profiles shaped by
        :func:`m3u_profile_read_shape`; without the username, and with the
        server URL cut to its origin, when ``sees_locators`` is false.
    """
    if not isinstance(account, dict):
        return account
    shaped = _without_keys(account, CREDENTIAL_SECRET_KEYS)
    shaped["password_configured"] = credential_is_present(account.get("password"))
    if "last_message" in shaped:
        shaped["last_message"] = redact_stored_credentials(shaped["last_message"])
    stored_url = shaped.get("server_url")
    if "server_url" in shaped:
        shaped["server_url"] = (
            shown_server_url(stored_url) if sees_locators else journal_url_origin(stored_url)
        )
    shaped["server_url_redacted"] = (
        isinstance(stored_url, str) and shaped.get("server_url") != stored_url
    )
    if not sees_locators and "username" in shaped:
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
