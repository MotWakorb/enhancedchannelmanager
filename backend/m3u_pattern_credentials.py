"""An M3U account's own login inside its profiles' URL patterns (bead vo5br).

Cross-cutting utility (``docs/style_guide.md``, "cross-cutting utilities at top
level"): it imports only the standard library and other leaves
(``credential_sentinel``, ``obfuscate``, ``safe_regex``), so the backup producer
(``routers.backup``) and the restore consumers (``dbas.importers.m3u_accounts``
and the legacy YAML restore) share one definition without an import cycle.

WHY THIS EXISTS
---------------

Dispatcharr applies an M3U account profile's ``search_pattern`` and
``replace_pattern`` to the synthetic URL
``{server}/live/{username}/{password}/1234.ts`` to work out the profile's login
(upstream ``apps/m3u/credentials.py``), and to stream URLs
(``apps/proxy/live_proxy/url_utils.transform_url``). A profile that swaps one
login for another therefore holds the account's own username and password as
plain text inside a regex. A standard backup redacts credential-NAMED fields,
so the patterns carried the login in clear.

WHAT A STANDARD BACKUP WRITES INSTEAD
-------------------------------------

Each occurrence of the account's own username or password inside its profiles'
patterns is replaced by a placeholder naming the credential and the spelling
it had:

* ``RAW``: the text as typed (what matches Dispatcharr's synthetic URL, which
  is built with an f-string and no encoding).
* ``URL`` and ``URLPLUS``: percent-encoded (``quote(safe="")`` and
  ``quote_plus``), the spellings a playlist's stream URL can carry.
* ``_RE`` after any of those: the same text through ``re.escape``, as a search
  pattern that escapes the credential's metacharacters holds it.

The restore computes the same spelling of the value it has, so the text it puts
back is exactly what the backup took out when the value is unchanged, and the
new value in the same spelling when the operator re-entered a rotated one.
Placeholders are capitals, digits and underscores, starting and ending with
``__``: literal in a regex, in a character class and in a replacement template
(a ``$`` or ``\\`` before one meets an underscore, never a digit), so a
redacted pattern stays a pattern. When replacing the credential text would still leave the search
pattern unparsable (the credential's text spans a group boundary, say), the
pattern is replaced whole by :data:`PATTERN_WITHHELD` rather than shipped broken
or in clear.

Only values of at least :data:`MIN_PATTERN_CREDENTIAL_LENGTH` characters are
replaced, the log scrubber's floor for an unanchored literal sweep
(``obfuscate._MIN_LITERAL_SWEEP_LENGTH``): a one-character password replaced
everywhere would destroy every pattern without protecting anything.

WHAT IS NOT COVERED (an accepted residual exposure)
---------------------------------------------------

A login in a pattern that is not the account's own ``username`` or
``password`` field (the alternate login a profile switches TO, or a credential
shorter than the floor, or one Dispatcharr did not return to ECM) stays in the
backup as typed. ECM cannot tell such text from the rest of a regex.

Where the username and password overlap in a pattern without one containing
the other, the password is replaced first, so a fragment of the username can
stay; the password, the secret half, never leaves a fragment.

THE RESTORE RULE
----------------

Never write a placeholder into Dispatcharr. :func:`resolve_profile_pattern_placeholders`
puts the account's values back where the payload has them, and otherwise drops
the pattern and names the profile.
"""

from __future__ import annotations

import re
from urllib.parse import quote, quote_plus

from credential_sentinel import credential_is_present
from obfuscate import _MIN_LITERAL_SWEEP_LENGTH
import safe_regex

PATTERN_KEYS: tuple[str, ...] = ("search_pattern", "replace_pattern")
SEARCH_PATTERN_KEY = "search_pattern"

# The same floor as the log scrubber's literal sweep, for the same reason.
MIN_PATTERN_CREDENTIAL_LENGTH = _MIN_LITERAL_SWEEP_LENGTH

# A redacted pattern can be longer than the 255 characters Dispatcharr stores,
# because a placeholder is longer than a short credential. This bounds only the
# syntax check of the redacted text.
MAX_REDACTED_PATTERN_LENGTH = 8192

_USERNAME = "USERNAME"
_PASSWORD = "PASSWORD"


def _identity(value: str) -> str:
    return value


def _quote_all(value: str) -> str:
    return quote(value, safe="")


# Spelling name -> how the value is spelled. Each also has an ``_RE`` variant.
_SPELLINGS: tuple[tuple[str, object], ...] = (
    ("RAW", _identity),
    ("URL", _quote_all),
    ("URLPLUS", quote_plus),
)


def _placeholder(field: str, spelling: str) -> str:
    return "__ECM_M3U_%s_%s__" % (field, spelling)


def _spell(value: str, spelling: str) -> str:
    base, _, regex = spelling.partition("_")
    text = dict(_SPELLINGS)[base](value)
    return re.escape(text) if regex else text


_SPELLING_NAMES: tuple[str, ...] = tuple(
    name for base, _ in _SPELLINGS for name in (base, base + "_RE")
)
PLACEHOLDERS: tuple[str, ...] = tuple(
    _placeholder(field, spelling)
    for field in (_USERNAME, _PASSWORD)
    for spelling in _SPELLING_NAMES
)
USERNAME_PLACEHOLDER = _placeholder(_USERNAME, "RAW")
PASSWORD_PLACEHOLDER = _placeholder(_PASSWORD, "RAW")
# A whole pattern ECM could not redact without breaking its syntax.
PATTERN_WITHHELD = "__ECM_M3U_PATTERN_WITHHELD__"

_PLACEHOLDER_RE = re.compile(
    r"__ECM_M3U_(?:(USERNAME|PASSWORD)_(RAW|URL|URLPLUS)(_RE)?|PATTERN_WITHHELD)__"
)


def _usable(value: object) -> bool:
    return (
        isinstance(value, str)
        and credential_is_present(value)
        and len(value) >= MIN_PATTERN_CREDENTIAL_LENGTH
    )


def _needles(username: object, password: object) -> list[tuple[str, str]]:
    """``(text, placeholder)`` pairs in the order they are replaced.

    The password's spellings come first, then the username's, except that a
    username spelling CONTAINING a password spelling goes before it, so neither
    credential leaves a fragment when one sits inside the other. Within a group
    the longer text goes first, which also orders a spelling before any shorter
    one it contains. A text already taken (the username equal to the password,
    or two spellings that coincide) keeps its first placeholder.
    """
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for field, value in ((_PASSWORD, password), (_USERNAME, username)):
        if not _usable(value):
            continue
        for spelling in _SPELLING_NAMES:
            text = _spell(value, spelling)
            if text in seen:
                continue
            seen.add(text)
            found.append((field, text, _placeholder(field, spelling)))
    password_texts = [text for field, text, _ in found if field == _PASSWORD]

    def group(entry: tuple[str, str, str]) -> int:
        field, text, _ = entry
        if field == _PASSWORD or any(p in text for p in password_texts):
            return 0
        return 1

    ordered = sorted(found, key=lambda entry: (group(entry), -len(entry[1])))
    return [(text, placeholder) for _, text, placeholder in ordered]


def redact_pattern_credentials(text: str, username: object, password: object) -> str:
    """``text`` with each spelling of the account's login replaced by its placeholder.

    Plain string splitting, never a regex built from the values. Text already
    replaced is not searched again, so a value that contains a placeholder's
    spelling cannot be half-replaced.

    Args:
        text: A ``search_pattern`` or ``replace_pattern``.
        username: The account's ``username`` as Dispatcharr returned it.
        password: The account's ``password`` as Dispatcharr returned it.

    Returns:
        The redacted text; ``text`` itself when nothing matched.
    """
    if not isinstance(text, str) or not text:
        return text
    # Each piece is (is_placeholder, text).
    pieces: list[tuple[bool, str]] = [(False, text)]
    for needle, placeholder in _needles(username, password):
        split: list[tuple[bool, str]] = []
        for is_placeholder, piece in pieces:
            if is_placeholder or needle not in piece:
                split.append((is_placeholder, piece))
                continue
            for index, part in enumerate(piece.split(needle)):
                if index:
                    split.append((True, placeholder))
                if part:
                    split.append((False, part))
        pieces = split
    return "".join(piece for _, piece in pieces)


def pattern_has_placeholder(text: object) -> bool:
    """True when ``text`` holds a placeholder this module writes."""
    return isinstance(text, str) and _PLACEHOLDER_RE.search(text) is not None


def restore_pattern_credentials(text: str, username: object, password: object) -> str | None:
    """The inverse of :func:`redact_pattern_credentials`, in one pass.

    Args:
        text: A pattern as a backup carries it.
        username: The account's username as the restore has it.
        password: The account's password as the restore has it.

    Returns:
        ``text`` with each placeholder replaced by the same spelling of the
        value; ``text`` unchanged when it holds none (an older backup); or None
        when it needs a value that is absent or ECM's redaction placeholder, or
        holds :data:`PATTERN_WITHHELD`. None means: do not write this pattern.
    """
    if not isinstance(text, str):
        return text
    values = {_USERNAME: username, _PASSWORD: password}
    missing = False

    def put_back(match: re.Match) -> str:
        nonlocal missing
        field, base, regex = match.group(1), match.group(2), match.group(3)
        value = values.get(field) if field else None
        if not (isinstance(value, str) and credential_is_present(value)):
            missing = True
            return match.group(0)
        return _spell(value, base + (regex or ""))

    restored = _PLACEHOLDER_RE.sub(put_back, text)
    return None if missing else restored


def _search_pattern_parses(text: str) -> bool:
    # The non-logging check: a redacted pattern still holds any other login
    # typed into it, and safe_regex.compile logs a refused pattern's excerpt.
    return safe_regex.pattern_compiles(text, max_pattern_len=MAX_REDACTED_PATTERN_LENGTH)


def redact_account_profile_patterns(account: object) -> object:
    """A copy of one M3U account with its own login taken out of its profiles' patterns.

    Called on the RAW gathered account, before the deep redactor replaces its
    ``username`` and ``password`` with the redaction sentinel, because those
    are the values to look for.

    Args:
        account: One account as ``GET /api/m3u/accounts/`` returned it.
            Anything that is not a dict with a ``profiles`` list comes back as
            it is.

    Returns:
        The account, copied where a pattern changed.
    """
    if not isinstance(account, dict) or not isinstance(account.get("profiles"), list):
        return account
    username, password = account.get("username"), account.get("password")
    profiles = []
    for profile in account["profiles"]:
        if not isinstance(profile, dict):
            profiles.append(profile)
            continue
        shaped = dict(profile)
        for key in PATTERN_KEYS:
            value = shaped.get(key)
            redacted = redact_pattern_credentials(value, username, password)
            if redacted == value:
                continue
            if key == SEARCH_PATTERN_KEY and not _search_pattern_parses(redacted):
                redacted = PATTERN_WITHHELD
            shaped[key] = redacted
        profiles.append(shaped)
    return {**account, "profiles": profiles}


def resolve_profile_pattern_placeholders(payload: dict) -> tuple[dict, list[str]]:
    """Put the account's login back into its profiles' patterns, or drop them.

    The restore side of the rule: no placeholder reaches Dispatcharr. The
    values come from the payload itself, the account's ``username`` and
    ``password`` as the restore is about to send them (an encrypted backup with
    credentials carries them; a standard backup's are already stripped, so its
    placeholder-bearing patterns are dropped).

    Args:
        payload: An M3U account create payload, after
            ``strip_redaction_sentinels``.

    Returns:
        ``(payload, unresolved)``: a copy with every placeholder resolved or
        its pattern removed, and the names of the profiles that lost a pattern,
        each once, in order. A payload with no placeholder comes back equal to
        the input.
    """
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    if not isinstance(profiles, list):
        return payload, []
    username, password = payload.get("username"), payload.get("password")
    unresolved: list[str] = []
    shaped_profiles = []
    for profile in profiles:
        if not isinstance(profile, dict):
            shaped_profiles.append(profile)
            continue
        shaped = dict(profile)
        for key in PATTERN_KEYS:
            value = shaped.get(key)
            if not pattern_has_placeholder(value):
                continue
            restored = restore_pattern_credentials(value, username, password)
            if restored is None:
                del shaped[key]
                name = str(profile.get("name") or "")
                if name not in unresolved:
                    unresolved.append(name)
            else:
                shaped[key] = restored
        shaped_profiles.append(shaped)
    return {**payload, "profiles": shaped_profiles}, unresolved
