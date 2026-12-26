"""The ``dispatcharr_users`` restore importer — crown-jewel restore.

Bead ``enhancedchannelmanager-l1p4p``. This is the most SECURITY-SENSITIVE
importer in the Phase-2 epic: Dispatcharr user accounts are a
privilege-escalation surface, so this module is conservative-by-default and
fails closed.

Naming: this restores the DISPATCHARR users category (Django auth, pbkdf2),
labelled ``dispatcharr_users`` everywhere it surfaces. It is DISTINCT from ECM's
own users table (bcrypt, ``models.py``); do not conflate them.

MANDATORY security policy (spike ``tsfv0``, live-confirmed vs Dispatcharr
0.26.0 — DO NOT deviate):

1. **No ARCHIVE password/hash ever crosses the boundary.** Dispatcharr's User
   serializer exposes ``password`` as a WRITE-ONLY plaintext field; there is no
   ``password_hash`` field and a GET never returns a hash. The source instance's
   password is unrecoverable and is never carried, derived, or rehashed — the
   archive's ``password`` / ``password_hash`` keys are dropped and never read.

   Each restored user is instead created with a **freshly generated random
   password** (:func:`_generate_password`, :mod:`secrets`) that ECM discards
   immediately: it is never logged, never written to the report, never stored.
   The account is therefore still unusable until the operator sets a password
   out-of-band, and is flagged **force-reset** in the report notes.

   Why send one at all: Dispatcharr 0.28.2's user-create serializer reads
   ``validated_data['password']`` unconditionally, so a create without the key
   raises an uncaught ``KeyError`` and returns HTTP 500. That 500 aborted the
   entire restore on every real disaster-recovery rebuild — the archived
   superuser's name never matches the rebuilt instance's, so the category tries
   to CREATE rather than skip (bead ``enhancedchannelmanager-y65si``).

2. **Privilege flags are the real escalation surface** (``is_superuser``,
   ``is_staff``, ``user_level`` — all writable). We restore them
   CONSERVATIVELY: every restored user is forced NON-privileged regardless of
   what the archive claims. The archive's superuser/staff/level bits are dropped.

3. **The current operator is NEVER overwritten/deleted/disabled/demoted.** The
   operator is identified by AUTH SUBJECT — ``client.get_current_user()`` reads
   ``/api/accounts/users/me/`` and returns whoever the credentials authenticate
   as — NOT by a username or id from the archive (a cross-instance restore
   remaps ids, and the archive may carry a colliding username). A restored user
   that collides with the operator's identity is SKIPPED with
   ``SkipReason.CURRENT_ADMIN_PRESERVED``; the operator row is never touched.

4. **Username uniqueness** — a non-operator collision with an existing
   destination user is skipped ``ALREADY_EXISTS_IDENTICAL`` (never overwritten);
   a create that races into a conflict is failed ``CONFLICT``.

5. **Opt-in** — the category does nothing unless the operator selected it
   (``selected``).

6. **Capability check fails CLOSED.** Before creating anything, the importer
   reads the User-create write fields from ``/api/schema/``. If a
   ``password_hash`` (or similar pre-hashed-password) write field ever appears —
   a future Dispatcharr that accepts pre-hashed passwords — the importer raises
   ``UsersCapabilityError`` and creates nothing, rather than silently begin
   writing hashes. An unparseable schema is also treated as "cannot confirm
   safety" and fails closed.

7. **Audit/report carries usernames ONLY** — never a hash, never a password.

8. **api_key auth mode** — the importer issues only the calls above, which work
   under api_key mode (Dispatcharr 0.23.0+ throttles password-mode login at
   3/min IP-shared, breaking multi-call password-mode restore).

9. **The ``channel_profiles`` FK is REMAPPED, never forwarded raw** (bead
   ``enhancedchannelmanager-if05f``). ``channel_profiles`` is a LIST of
   ChannelProfile primary keys — 0.28.2's ``UserSerializer`` declares it
   ``PrimaryKeyRelatedField(many=True)`` and it is WRITABLE on create — and the
   destination assigns its own profile ids. Forwarding the source's raw pks
   bound the restored user to whatever profiles happened to occupy those ids on
   the destination: a SILENT WRONG BINDING, not the loud ``400`` the M3U
   account's scalar FKs produced. Every entry is now rewritten through the
   ``CHANNEL_PROFILE`` remap namespace, which the step registries populate
   BEFORE the USER step runs. See :func:`_plan_channel_profiles` for what
   happens to an entry that does not resolve — and why an all-unresolvable list
   SKIPS the user instead of degrading it.

10. **A redacted XC password is never written** (bead
    ``enhancedchannelmanager-gb50p``). A standard artifact carries
    ``custom_properties.xc_password`` as the redaction sentinel. Every sentinel
    is dropped from the create payload (absent means unset), and the user is
    recorded by username as needing its XC password re-entered. Dispatcharr
    0.35.1 rejects the sentinel's asterisks, which would fail the whole user;
    a release without that check would store it, and the user's XC login would
    become a password printed in ECM's source. An artifact written before this
    rule carries the real value, which is forwarded unchanged.

11. **``custom_properties.allowed_m3u_profile_ids`` is REMAPPED, never
    forwarded raw** (bead ``enhancedchannelmanager-v24bg``, the if05f class).
    It lists M3U account profile ids from the source instance. Each id is
    rewritten through the ``M3U_ACCOUNT_PROFILE`` namespace, which the M3U
    account step fills by pairing each archived profile with the destination's
    profile of the same name (bead 56kbr, ``dbas.m3u_account_profiles``). An id
    with no match is dropped and named by account and profile. This list's
    empty value is the SAFE one, the opposite of ``channel_profiles``:
    Dispatcharr 0.31+ reads a missing key as "every profile" and ``[]`` as "no
    profile" (``apps/m3u/utils.py`` ``get_allowed_m3u_profiles``). So a dropped
    id can only narrow access, the key is never removed, and a value that is
    not a list becomes ``[]``, which is also how Dispatcharr reads one when a
    stream plays.

12. **Navigation entries Dispatcharr does not know are dropped** (bead v24bg).
    From 0.21, ``custom_properties.navOrder`` and ``hiddenNav`` are checked
    against a fixed list, and one unknown entry refuses the whole user. They
    are display preferences, not access, so the unknown entries are dropped and
    named (:func:`dbas.dispatcharr_validation.filter_nav_array`).

Integration with the restore contracts (bead ``kxuj2``): results go into the
shared :class:`~dbas.restore_contracts.RestoreReport`
(``EntityType.USER`` category), and every created user is recorded in the
:class:`~dbas.restore_contracts.RollbackLedger` so a later failure compensates
by deleting them. This importer imports the contracts module READ-ONLY.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable

from credential_sentinel import is_redaction_sentinel, strip_redaction_sentinels
from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    RestoreReport,
    RollbackLedger,
    SkipDetail,
    SkipReason,
)
from dbas.dispatcharr_validation import (
    NAV_FIELDS,
    NAV_VALIDATED_SINCE,
    credential_charset_ok,
    filter_nav_array,
)
from dbas.m3u_account_profiles import profile_phrase
from dispatcharr_client import DispatcharrClient, dispatcharr_version_series
from log_utils import redact_exception_text, stored_exception_text

logger = logging.getLogger(__name__)

# Dispatcharr 0.29 began refusing usernames and XC passwords outside
# [A-Za-z0-9._@-] (apps/accounts/serializers.py SAFE_CREDENTIAL_RE).
_CREDENTIAL_CHARSET_SINCE = (0, 29)
_XC_PASSWORD_KEY = "xc_password"
_CUSTOM_PROPERTIES = "custom_properties"
_ALLOWED_M3U_PROFILES_KEY = "allowed_m3u_profile_ids"
# A crafted backup can hold any number of unknown nav entries; one note names
# at most this many and counts the rest.
_NAV_NAMES_IN_NOTE = 10
_USERNAME_CHARSET_MESSAGE = (
    "Not restored: this Dispatcharr allows only letters, digits, periods, "
    "underscores, at signs and hyphens in a username. Create the user again "
    "under an allowed name."
)

# The operator-facing label for this category. Distinct from ECM's own users.
CATEGORY_LABEL = "dispatcharr_users"

# Write fields that, if present in the User-create schema, mean Dispatcharr would
# accept a pre-computed/pre-hashed password. Their appearance fails the category
# closed (policy item 6) — we must never silently start writing a hash.
_FORBIDDEN_SCHEMA_WRITE_FIELDS = frozenset(
    {"password_hash", "hashed_password", "password_hashes"}
)

# Keys never forwarded to create_user: secret material (defense in depth — the
# client also strips these) and the archive's privilege bits, which we override
# conservatively rather than trust (policy item 2).
_DROPPED_KEYS = frozenset(
    {
        "password",
        "password_hash",
        "hashed_password",
        "is_superuser",
        "is_staff",
        "is_active",
        "user_level",
        # Archive-source identifiers that the destination assigns itself.
        "id",
        "pk",
        "last_login",
        "date_joined",
    }
)

# The ONE foreign key a Dispatcharr 0.28.2 User carries into another restored
# entity (bead …-if05f). Deliberately NOT in ``_DROPPED_KEYS``: that set is for
# keys that are never meaningful on a create, whereas this one is RESOLVED
# through the ``CHANNEL_PROFILE`` remap namespace — see
# ``_plan_channel_profiles``. Verified against a live 0.28.2 ``/api/schema/``:
# the User-create writable set is username / email / user_level / password /
# channel_profiles / custom_properties / avatar_config / stream_limit /
# is_staff / is_superuser / last_login / date_joined / first_name / last_name,
# and ``channel_profiles`` is the only relational field among them
# (``custom_properties`` holds nav-item name strings, ``avatar_config`` a style
# dict — neither carries an entity id).
_CHANNEL_PROFILES_FK = "channel_profiles"


# Conservative, NON-privileged defaults forced onto every restored user. These
# OVERRIDE whatever the archive claimed (policy item 2). ``user_level`` 0 is the
# lowest Dispatcharr privilege level (standard user).
_CONSERVATIVE_PRIVILEGE_DEFAULTS = {
    "is_superuser": False,
    "is_staff": False,
    "user_level": 0,
}


# Bytes of entropy per generated password. 32 bytes -> a 43-character
# URL-safe token; far beyond anything Django's password validators reject and
# beyond brute force. The value is generated, sent, and forgotten.
_GENERATED_PASSWORD_BYTES = 32


def _generate_password() -> str:
    """Return a fresh, cryptographically random password for ONE restored user.

    Policy item 1 (bead ``…-y65si``): Dispatcharr's serializer requires a
    ``password`` key, so ECM supplies one that it does not keep. The value is
    never derived from archive material, never reused across users, never
    logged, and never recorded in the report or the ledger — the operator resets
    the account out-of-band.
    """
    return secrets.token_urlsafe(_GENERATED_PASSWORD_BYTES)


class UsersCapabilityError(RuntimeError):
    """Raised when the destination's User schema is unsafe for restore.

    Carries a sanitized message naming the offending capability (e.g. the field
    name) but NEVER any secret material. When raised, the importer has created
    nothing — the category fails CLOSED.
    """


def _sanitize(message: str) -> str:
    """Best-effort scrub of a message destined for an operator-facing surface.

    The importer never deliberately puts a secret in a message, but upstream
    error bodies can echo a field value. This keeps the report free of obvious
    secret markers; usernames pass through unchanged.
    """
    return (message or "").strip()


def _resolve_channel_profiles(source_value, remap: IdRemapTable) -> tuple[list[int], list]:
    """Rewrite ONE archived ``channel_profiles`` list into destination ids.

    Args:
        source_value: The archive's raw value for the field. 0.28.2 serializes a
            list of integer ChannelProfile pks; anything else is treated as
            carrying no resolvable membership.
        remap: The shared :class:`IdRemapTable`.

    Returns:
        ``(resolved_dest_ids, unresolved_source_entries)``. Destination ids are
        de-duplicated and keep their first-seen order, so the payload is
        deterministic when two source profiles adopt the same destination row.
        An entry that is not an int, or whose pk has no ``CHANNEL_PROFILE``
        mapping, lands in ``unresolved_source_entries`` and NEVER in the payload
        — a raw source pk is never sent upstream.
    """
    if not isinstance(source_value, list):
        # ``None`` is "no membership recorded" and needs no report; any other
        # non-list shape is unresolvable material we refuse to forward.
        return ([], [] if source_value is None else [source_value])

    resolved: list[int] = []
    unresolved: list = []
    for entry in source_value:
        if isinstance(entry, bool) or not isinstance(entry, int):
            # Reject bools and non-ints outright rather than coercing: int(True)
            # is 1, which would silently bind profile id 1.
            try:
                source_id = int(str(entry))
            except (TypeError, ValueError):
                unresolved.append(entry)
                continue
        else:
            source_id = entry
        dest_id = remap.resolve(EntityType.CHANNEL_PROFILE, source_id)
        if dest_id is None:
            unresolved.append(source_id)
            continue
        dest_id = int(dest_id)
        if dest_id not in resolved:
            resolved.append(dest_id)
    return (resolved, unresolved)


def _plan_channel_profiles(
    archive_user: dict, write_fields: set[str], remap: IdRemapTable
) -> tuple[list[int] | None, list, bool]:
    """Decide what this user's ``channel_profiles`` FK becomes on the destination.

    Bead ``…-if05f``. ``channel_profiles`` is a LIST-VALUED foreign key into the
    ChannelProfile table, and the destination assigns its own profile ids. The
    importer used to forward the source's raw pks, which bound the restored user
    to whatever profiles happened to occupy those ids on the destination — a
    silent wrong binding, invisible in a report that said ``created``.

    THE UNRESOLVABLE-ENTRY DECISION, and why it is not the sibling's decision.
    The M3U account's scalar ``user_agent`` FK (bead ``…-9h6cv``) drops the
    field and keeps the row, because an account without an agent falls back to a
    safe default. That reasoning does NOT transfer wholesale here, because an
    EMPTY ``channel_profiles`` list is not a safe default in Dispatcharr 0.28.2 —
    it means UNRESTRICTED. Five separate code paths (``apps/output/views.py``
    M3U + channel-group + XC listings, ``apps/output/epg.py``,
    ``apps/timeshift/views.py``, ``apps/proxy/live_proxy/views.py``) branch on
    ``user.channel_profiles.count() == 0`` and, when it is zero, drop profile
    filtering entirely: "If user has ALL profiles or NO profiles, give
    unrestricted access". ``Channel.user_level`` defaults to 0 and restored users
    are forced to ``user_level`` 0, so the unfiltered branch shows them the whole
    default lineup. So the disposition splits:

    * **Some entries resolve** -> send the RESOLVED SUBSET and drop the rest.
      The restored user's visibility is a subset of what the archive granted, so
      the degradation can only ever NARROW access. Reported, never silent.
    * **A non-empty list resolves to NOTHING** -> the user is SKIPPED
      ``DEPENDENCY_UNRESOLVED`` and never created. Creating it would send an
      empty list, which Dispatcharr reads as unrestricted — turning a
      profile-scoped archive user into an unscoped destination user. That is a
      privilege WIDENING, which policy item 2 forbids, so the category fails
      closed on it exactly as it does everywhere else.
    * **The archive's list is genuinely empty** -> unrestricted was what the
      archive said, so an empty list is faithful. Not a degradation.

    The field is only in play when the DESTINATION accepts it: if
    ``channel_profiles`` is absent from the parsed User-create write fields, the
    allowlist in :func:`_build_create_payload` never admits it, there is no
    binding to get wrong, and this returns "not in play" rather than skipping
    users for a field the destination would ignore.

    Returns:
        ``(resolved, unresolved, membership_lost)``. ``resolved`` is ``None``
        when the field is not in play (destination does not accept it, or the
        archive record has no such key); otherwise the destination-id list to
        send. ``membership_lost`` is ``True`` only for the all-unresolvable case
        above, and is the caller's signal to SKIP the user.
    """
    if _CHANNEL_PROFILES_FK not in write_fields:
        return (None, [], False)
    if _CHANNEL_PROFILES_FK not in archive_user:
        return (None, [], False)

    resolved, unresolved = _resolve_channel_profiles(
        archive_user.get(_CHANNEL_PROFILES_FK), remap
    )
    membership_lost = bool(unresolved) and not resolved
    return (resolved, unresolved, membership_lost)


def _build_create_payload(
    archive_user: dict,
    write_fields: set[str],
    resolved_channel_profiles: list[int] | None,
) -> dict:
    """Build the create_user payload from an archive user record (ALLOWLIST).

    Keys are admitted only when they are BOTH (a) in the destination's parsed
    User-create write-field set (``write_fields`` from ``/api/schema/``) AND
    (b) not in ``_DROPPED_KEYS`` (secret/privilege/source-id material, dropped as
    defense-in-depth even if the schema would accept them). An unknown archive
    key the schema does not list is silently dropped rather than forwarded — an
    allowlist intersected with the schema's write-fields, not a denylist of known
    bad keys (bead l1p4p, follow-up 2). The privilege fields are then forced to
    the conservative non-privileged defaults regardless of the archive.

    THE ``channel_profiles`` FK (bead ``…-if05f``). The archive's raw list of
    SOURCE ChannelProfile pks is unconditionally removed here and replaced with
    ``resolved_channel_profiles`` — the destination ids
    :func:`_plan_channel_profiles` produced. The removal is unconditional so the
    raw list cannot reach the wire through any path, including a caller that
    forgot to plan it (in which case the field is simply absent, never wrong).

    The result NEVER carries a password, a hash, an elevated privilege flag, or
    a source-side foreign key.

    Args:
        archive_user: One user record from the export archive.
        write_fields: The destination's writable User-create field names.
        resolved_channel_profiles: Destination ChannelProfile ids from
            :func:`_plan_channel_profiles`, or ``None`` when the field is not in
            play (the key is then absent from the payload entirely).

    Returns:
        The create payload — schema-known, non-secret keys, the remapped
        ``channel_profiles`` list, plus the forced conservative privilege
        defaults.
    """
    payload = {
        k: v
        for k, v in archive_user.items()
        if k in write_fields and k not in _DROPPED_KEYS
    }
    # Never forward a SOURCE profile pk: strip first, then re-add only what the
    # CHANNEL_PROFILE remap resolved.
    payload.pop(_CHANNEL_PROFILES_FK, None)
    if resolved_channel_profiles is not None:
        payload[_CHANNEL_PROFILES_FK] = list(resolved_channel_profiles)
    payload.update(_CONSERVATIVE_PRIVILEGE_DEFAULTS)
    return payload


async def _assert_capability(client: DispatcharrClient) -> set[str]:
    """Fail CLOSED unless the destination User-create schema is safe.

    Reads the writable User-create fields from ``/api/schema/``. Raises
    :class:`UsersCapabilityError` if a forbidden pre-hashed-password write field
    is present, OR if no write fields could be parsed at all (cannot confirm
    safety). The message names the issue but carries no secret.

    Returns:
        The set of writable User-create field names — the allowlist
        :func:`_build_create_payload` intersects the archive keys against.
    """
    try:
        write_fields = await client.get_user_schema_write_fields()
    except Exception as exc:  # pragma: no cover - defensive; schema fetch error
        logger.warning(
            "[DBAS-USERS] Could not read User schema for capability check: %s",
            redact_exception_text(exc),
        )
        raise UsersCapabilityError(
            "Cannot confirm Dispatcharr User schema is safe for restore "
            "(schema unavailable); failing the dispatcharr_users category closed."
        ) from exc

    write_fields = set(write_fields)
    forbidden = sorted(_FORBIDDEN_SCHEMA_WRITE_FIELDS & write_fields)
    if forbidden:
        logger.error(
            "[DBAS-USERS] Capability check FAILED CLOSED: forbidden write field(s) %s "
            "in User schema — refusing to restore dispatcharr_users.",
            forbidden,
        )
        raise UsersCapabilityError(
            "Dispatcharr User schema exposes a pre-hashed-password write field "
            f"({', '.join(forbidden)}); failing the dispatcharr_users category "
            "closed to avoid writing password material."
        )

    if not write_fields:
        logger.error(
            "[DBAS-USERS] Capability check FAILED CLOSED: User-create schema had no "
            "parseable write fields — cannot confirm safety."
        )
        raise UsersCapabilityError(
            "Could not parse the Dispatcharr User-create schema; failing the "
            "dispatcharr_users category closed (cannot confirm safety)."
        )

    return write_fields


async def _destination_series(client: DispatcharrClient) -> tuple[int, int] | None:
    """The destination's ``(major, minor)`` version, or ``None`` when unknown.

    A caller treats ``None`` as the newest rules (bead …-wh220): predicting a
    refusal that does not happen costs one reported user or entry, while
    missing one costs a failed create the dry run said would succeed.
    """
    try:
        info = await client.get_version(retry_on_401=False)
    except Exception as exc:  # noqa: BLE001 - version is advisory here
        logger.info(
            "[DBAS-USERS] Destination version unavailable (%s); applying the "
            "newest user rules.", type(exc).__name__,
        )
        return None
    series = dispatcharr_version_series(info.get("version") if isinstance(info, dict) else None)
    if series is None:
        return None
    major, minor = (int(part) for part in series.split("."))
    return (major, minor)


def _enforced(series: tuple[int, int] | None, since: tuple[int, int]) -> bool:
    return series is None or series >= since


def _m3u_profile_phrases(archive_m3u_accounts: list[dict] | None) -> dict[int, str]:
    """Source profile id -> "M3U account 'A', profile 'P'", from the backup's accounts."""
    phrases: dict[int, str] = {}
    for account in archive_m3u_accounts or []:
        if not isinstance(account, dict) or not isinstance(account.get("profiles"), list):
            continue
        for profile in account["profiles"]:
            if not isinstance(profile, dict):
                continue
            profile_id = profile.get("id")
            if isinstance(profile_id, int) and not isinstance(profile_id, bool):
                phrases.setdefault(profile_id, profile_phrase(account.get("name"), profile.get("name")))
    return phrases


def _resolve_allowed_m3u_profiles(
    source_ids: list, remap: IdRemapTable
) -> tuple[list[int], list[int], int]:
    """``(destination ids, unmatched source ids, entries that are not ids)``.

    Destination ids keep backup order without repeats. An entry that is not a
    positive int is never sent: Dispatcharr refuses the whole list for it.
    """
    resolved: list[int] = []
    unmatched: list[int] = []
    not_ids = 0
    for entry in source_ids:
        if isinstance(entry, bool) or not isinstance(entry, int) or entry <= 0:
            not_ids += 1
            continue
        destination_id = remap.resolve(EntityType.M3U_ACCOUNT_PROFILE, entry)
        if destination_id is None:
            unmatched.append(entry)
        elif int(destination_id) not in resolved:
            resolved.append(int(destination_id))
    return resolved, unmatched, not_ids


def _allowed_profiles_note(
    label: str,
    *,
    kept: int,
    unmatched: list[int],
    not_ids: int,
    phrases: dict[int, str],
    m3u_deselected: bool,
) -> str:
    """The report sentence for an allowlist that lost entries. Names, never ids."""
    named = [phrases[i] for i in unmatched if i in phrases]
    undescribed = sum(1 for i in unmatched if i not in phrases)
    parts = list(dict.fromkeys(named))
    if undescribed:
        parts.append("%d M3U profile(s) not described in this backup" % undescribed)
    if not_ids:
        parts.append("%d entr(ies) that are not M3U profile ids" % not_ids)
    note = (
        "%s: '%s' was allowed M3U profiles that are not on this destination, so "
        "they were left out of its M3U profile list: %s." % (CATEGORY_LABEL, label, "; ".join(parts))
    )
    if m3u_deselected:
        note += " M3U accounts were not part of this restore, so none of their profiles could be matched."
    if kept:
        note += " It keeps the %d that are." % kept
    else:
        note += (
            " It was restored with access to no M3U profiles. Choose the profiles "
            "it should use in Dispatcharr."
        )
    return note


def _adjust_custom_properties(
    archive_user: dict,
    *,
    label: str,
    remap: IdRemapTable,
    phrases: dict[int, str],
    enforce_nav: bool,
) -> tuple[dict, list[str]]:
    """The user record with its profile allowlist remapped and its nav entries checked.

    Pure: issues no request and returns a copy, so the dry run and the apply
    reach the same record and the same notes. Policy items 11 and 12.
    """
    props = archive_user.get(_CUSTOM_PROPERTIES)
    if not isinstance(props, dict):
        return archive_user, []
    adjusted = dict(props)
    notes: list[str] = []

    if _ALLOWED_M3U_PROFILES_KEY in props and props[_ALLOWED_M3U_PROFILES_KEY] is not None:
        source_ids = props[_ALLOWED_M3U_PROFILES_KEY]
        if not isinstance(source_ids, list):
            adjusted[_ALLOWED_M3U_PROFILES_KEY] = []
            notes.append(
                "%s: '%s' had an M3U profile list that was not a list, so it was "
                "restored with access to no M3U profiles. Choose the profiles it "
                "should use in Dispatcharr." % (CATEGORY_LABEL, label)
            )
        else:
            resolved, unmatched, not_ids = _resolve_allowed_m3u_profiles(source_ids, remap)
            adjusted[_ALLOWED_M3U_PROFILES_KEY] = resolved
            if unmatched or not_ids:
                notes.append(_allowed_profiles_note(
                    label, kept=len(resolved), unmatched=unmatched, not_ids=not_ids,
                    phrases=phrases,
                    m3u_deselected=remap.category_deselected(EntityType.M3U_ACCOUNT),
                ))
                logger.warning(
                    "[DBAS-USERS] User '%s': %d M3U profile id(s) have no match on this "
                    "destination and were left out; %d kept.",
                    label, len(unmatched) + not_ids, len(resolved),
                )

    if enforce_nav:
        for nav_field in NAV_FIELDS:
            if nav_field not in props:
                continue
            kept, dropped = filter_nav_array(props[nav_field])
            if kept is None:
                adjusted.pop(nav_field)
                notes.append(
                    "%s: '%s': %s was not a list, so it was left out and Dispatcharr "
                    "uses its default navigation." % (CATEGORY_LABEL, label, nav_field)
                )
                continue
            adjusted[nav_field] = kept
            if dropped:
                names = ", ".join(dropped[:_NAV_NAMES_IN_NOTE])
                if len(dropped) > _NAV_NAMES_IN_NOTE:
                    names += " and %d more" % (len(dropped) - _NAV_NAMES_IN_NOTE)
                notes.append(
                    "%s: '%s': this Dispatcharr does not know the navigation "
                    "entr(ies) %s in %s, so they were left out."
                    % (CATEGORY_LABEL, label, names, nav_field)
                )
    return {**archive_user, _CUSTOM_PROPERTIES: adjusted}, notes


def _xc_password_refused(archive_user: dict) -> bool:
    """True when the archived XC password is one 0.29+ refuses (empty passes).

    The redaction placeholder is not a password: a standard backup carries it
    in place of the real one (bead gb50p), and the payload build strips it and
    reports the user as needing the XC password re-entered. Judged by the
    charset rule it would fail on its asterisks and add a second, wrong note.
    """
    props = archive_user.get("custom_properties")
    if not isinstance(props, dict):
        return False
    xc_password = props.get(_XC_PASSWORD_KEY)
    if is_redaction_sentinel(xc_password):
        return False
    return bool(xc_password) and not credential_charset_ok(xc_password)


def _without_xc_password(payload: dict) -> dict:
    """``payload`` with ``custom_properties.xc_password`` removed (copies)."""
    props = payload.get("custom_properties")
    if not isinstance(props, dict) or _XC_PASSWORD_KEY not in props:
        return payload
    return {
        **payload,
        "custom_properties": {k: v for k, v in props.items() if k != _XC_PASSWORD_KEY},
    }


def _operator_username(operator: dict) -> str | None:
    """Return the auth subject's username, or None if unknowable.

    The username reported by ``/api/accounts/users/me/`` is the stable
    cross-instance identifier for the current operator. (The id is NOT — it is
    remapped per instance.)
    """
    username = operator.get("username")
    return username if isinstance(username, str) and username else None


async def import_users(
    *,
    archive_users: list[dict],
    client: DispatcharrClient,
    selected: bool,
    report: RestoreReport,
    ledger: RollbackLedger,
    remap: IdRemapTable,
    is_dry_run: bool = False,
    persist_ledger: Callable[[], None] | None = None,
    archive_m3u_accounts: list[dict] | None = None,
) -> None:
    """Restore the ``dispatcharr_users`` category into the destination instance.

    Args:
        archive_users: The user records from the export archive. Each is a dict;
            any password/hash/privilege fields are dropped, never trusted.
        client: The Dispatcharr API client (used in api_key mode).
        selected: The per-category opt-in flag. When ``False`` the entire
            category is skipped (policy item 5) — no schema check, no creates.
        report: The shared :class:`RestoreReport`; results land in the
            ``EntityType.USER`` category.
        ledger: The shared :class:`RollbackLedger`; each created user is recorded
            for compensating deletes.
        remap: The shared :class:`IdRemapTable`, READ for the ``CHANNEL_PROFILE``
            namespace (policy item 9). REQUIRED, not optional: both step
            registries import CHANNEL_PROFILE before USER precisely so this
            namespace is populated here, and a call that could omit it would
            silently degrade every profile-scoped user.
        is_dry_run: When ``True``, no user is created — the importer only reports
            ``would_create`` / ``would_skip`` so the operator sees the plan.
        persist_ledger: Optional durable-flush callback (wired by the
            orchestrator to ``persist_ledger``). Called IMMEDIATELY after each
            created user is recorded in the ledger and BEFORE the next create, so
            a mid-category crash leaves a recoverable record of every user
            created so far (RollbackLedger durability contract — bead l1p4p). On
            a dry-run or when ``None`` it is not invoked.
        archive_m3u_accounts: The backup's M3U account records, read only to
            name a profile a user's ``allowed_m3u_profile_ids`` loses (policy
            item 11). The remap itself comes from ``remap``. Without them a
            lost profile is counted rather than named.

    Raises:
        UsersCapabilityError: when the destination User schema is unsafe
            (policy item 6). Nothing is created when this is raised.
    """
    cat = report.category(EntityType.USER)

    # Policy 5 — OPT-IN. Off unless the operator selected dispatcharr_users.
    if not selected:
        logger.info("[DBAS-USERS] Category not selected; skipping dispatcharr_users.")
        for archive_user in archive_users:
            label = str(archive_user.get("username", "<unknown>"))
            _skip(cat, SkipReason.EXCLUDED_BY_OPERATOR, label, archive_user.get("id"), is_dry_run)
        return

    # Policy 6 — capability check FAILS CLOSED before anything is created. It
    # also returns the schema write-field allowlist the payload builder uses.
    write_fields = await _assert_capability(client)

    # Policy 3 — identify the current operator by AUTH SUBJECT, not archive data.
    operator = await client.get_current_user()
    operator_username = _operator_username(operator)
    logger.info(
        "[DBAS-USERS] Restoring dispatcharr_users (dry_run=%s); operator subject=%s",
        is_dry_run,
        operator_username,
    )

    # Policy 4 — pre-fetch existing usernames to detect non-operator collisions.
    try:
        existing = await client.get_users()
    except Exception as exc:
        logger.warning(
            "[DBAS-USERS] Could not list existing users: %s", redact_exception_text(exc)
        )
        existing = []
    existing_usernames = {
        u.get("username")
        for u in existing
        if isinstance(u, dict) and u.get("username")
    }
    series = await _destination_series(client)
    enforce_charset = _enforced(series, _CREDENTIAL_CHARSET_SINCE)
    enforce_nav = _enforced(series, NAV_VALIDATED_SINCE)
    # Policy 11/12 only touch custom_properties, so they apply when the
    # destination accepts it; otherwise the allowlist never admits it.
    adjust_custom_properties = _CUSTOM_PROPERTIES in write_fields
    profile_phrases = _m3u_profile_phrases(archive_m3u_accounts) if adjust_custom_properties else {}

    for archive_user in archive_users:
        username = archive_user.get("username")
        label = str(username) if username else "<unknown>"

        # Policy 3 — never touch the operator row. Match by auth-subject username.
        if operator_username is not None and username == operator_username:
            logger.info(
                "[DBAS-USERS] Skipping archive user '%s' — collides with current "
                "operator (preserved by auth subject).",
                label,
            )
            _skip(cat, SkipReason.CURRENT_ADMIN_PRESERVED, label, archive_user.get("id"), is_dry_run)
            continue

        # Policy 4 — non-operator username already on the destination: never
        # overwrite; skip already-exists.
        if username in existing_usernames:
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, label, archive_user.get("id"), is_dry_run)
            continue

        # Dispatcharr 0.29+ refuses this username (bead …-wh220). A fact about
        # the archive and the destination, so it is reported on the dry run
        # too; the category is non-fatal, so the rest of the restore goes on.
        if enforce_charset and not credential_charset_ok(username):
            cat.failed += 1
            cat.failure_details.append(
                FailureDetail(
                    reason=FailureReason.VALIDATION_ERROR,
                    label=label,
                    message=_USERNAME_CHARSET_MESSAGE,
                    source_export_id=archive_user.get("id"),
                )
            )
            logger.warning(
                "[DBAS-USERS] User '%s' not restored: username uses characters "
                "this Dispatcharr refuses.", label,
            )
            continue
        drop_xc_password = enforce_charset and _xc_password_refused(archive_user)
        if drop_xc_password:
            # Dropping the credential only narrows access: the user cannot sign
            # in over XC until the operator sets a new one. Never echoed.
            report.notes.append(
                "%s: '%s' is restored without its XC password, which uses "
                "characters this Dispatcharr refuses. Set a new XC password for "
                "this user." % (CATEGORY_LABEL, label)
            )

        # Policy 9 — resolve the LIST-VALUED channel_profiles FK BEFORE the
        # dry-run branch, so the preview and the apply reach the same verdict
        # (the dry-run/apply parity contract). Pure; issues no request.
        resolved_profiles, unresolved_profiles, membership_lost = (
            _plan_channel_profiles(archive_user, write_fields, remap)
        )
        if membership_lost:
            # FAIL CLOSED (…-if05f). Every archived profile is missing here, so
            # the only list we could send is empty — and Dispatcharr reads an
            # empty channel_profiles as UNRESTRICTED, which would widen this
            # user's access rather than restore it. Skip instead.
            logger.warning(
                "[DBAS-USERS] Skipping archive user '%s' — none of its %d channel "
                "profile(s) exist on this destination, and creating it without "
                "them would grant unrestricted channel access.",
                label,
                len(unresolved_profiles),
            )
            report.notes.append(
                "%s: '%s' was NOT restored — none of the channel profiles it was "
                "limited to exist on this destination, and Dispatcharr treats a "
                "user with no profiles as having unrestricted access. Restore "
                "the channel profiles first, then re-run this category."
                % (CATEGORY_LABEL, label)
            )
            # A USER is a first-class entity the operator selected, so the
            # replica is missing something it was asked for — reported whether or
            # not the profile category was deselected (bead …-4mkoe). The note
            # above already names it; this makes it reach the outcome too.
            report.record_dependency_unresolved(
                recorded_under=EntityType.USER,
                dependency=EntityType.CHANNEL_PROFILE,
                label=label,
                remap=remap,
                is_dry_run=is_dry_run,
                source_export_id=archive_user.get("id"),
            )
            continue

        if unresolved_profiles:
            # DEGRADED, not failed: at least one profile resolved, so the user is
            # created with a NARROWER scope than the archive granted. Never
            # silent — same idiom as the M3U account's dropped FKs (…-9h6cv /
            # …-g8tyd). Reported on BOTH the preview and the apply.
            logger.warning(
                "[DBAS-USERS] User '%s' references %d channel profile(s) that are "
                "not on this destination; it is restored with the %d that are.",
                label,
                len(unresolved_profiles),
                len(resolved_profiles),
            )
            report.notes.append(
                "%s: '%s' was limited to %d channel profile(s) that do not exist "
                "on this destination, so it was restored with only the %d that "
                "do. Re-assign the missing profiles if this user should see more."
                % (
                    CATEGORY_LABEL,
                    label,
                    len(unresolved_profiles),
                    len(resolved_profiles),
                )
            )

        # Policy 1 + 2 — payload is an allowlist (schema write-fields ∩ archive),
        # omits the archive's password/hash, forces non-privileged. The password
        # travels as a separate argument so it can never be confused with, or
        # sourced from, archive material. Policy 9 — channel_profiles carries
        # DESTINATION ids, never the archive's. Policy 10 — no redaction
        # sentinel is sent; the fields it held are the operator's action item.
        # Built before the dry-run branch so the preview reports the same item.
        # Policy 11/12: M3U profile ids carry DESTINATION ids and the nav
        # entries are ones this Dispatcharr accepts.
        record = archive_user
        if adjust_custom_properties:
            record, property_notes = _adjust_custom_properties(
                archive_user, label=label, remap=remap, phrases=profile_phrases,
                enforce_nav=enforce_nav,
            )
            report.notes.extend(property_notes)
        payload, redacted_fields = strip_redaction_sentinels(
            _build_create_payload(record, write_fields, resolved_profiles)
        )

        if is_dry_run:
            cat.would_create += 1
            report.record_credential_reentry(
                EntityType.USER,
                label,
                redacted_fields,
                source_export_id=archive_user.get("id"),
            )
            continue

        if drop_xc_password:
            payload = _without_xc_password(payload)
        generated_password = _generate_password()
        try:
            created = await client.create_user(payload, password=generated_password)
        except Exception as exc:
            reason = _failure_reason_for(exc)
            cat.failed += 1
            cat.failure_details.append(
                FailureDetail(
                    reason=reason,
                    label=label,
                    message=_sanitize_failure(exc, generated_password),
                    source_export_id=archive_user.get("id"),
                )
            )
            logger.warning("[DBAS-USERS] Failed to restore user '%s': %s", label, reason.value)
            continue

        dest_id = created.get("id") if isinstance(created, dict) else None
        cat.created += 1
        if dest_id is not None:
            ledger.record_created(EntityType.USER, int(dest_id), label)
            # Durability contract (bead l1p4p): flush the ledger to disk NOW,
            # before the next create is issued, so a mid-category crash leaves a
            # recoverable record of every user created so far — not only those
            # from completed steps. No-op on dry-run / when unwired.
            if persist_ledger is not None:
                persist_ledger()
        report.record_credential_reentry(
            EntityType.USER,
            label,
            redacted_fields,
            source_export_id=archive_user.get("id"),
            destination_id=int(dest_id) if dest_id is not None else None,
        )
        # Policy 1 — flag force-reset (usernames only; no secret). The generated
        # password is discarded here: ECM never recorded it, so nobody — operator
        # or attacker — can log into the restored account until it is reset.
        report.notes.append(
            f"{CATEGORY_LABEL}: '{label}' restored with a randomly generated "
            "password that ECM does not record — force-reset required (the "
            "operator must set a new password out-of-band before this account "
            "can be used)."
        )
        logger.info("[DBAS-USERS] Restored user '%s' (id=%s); flagged force-reset.", label, dest_id)


def _skip(
    cat,
    reason: SkipReason,
    label: str,
    source_export_id,
    is_dry_run: bool,
) -> None:
    """Record a skip in both the count and the reasoned detail list."""
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(
        SkipDetail(reason=reason, label=label, source_export_id=source_export_id)
    )


def _failure_reason_for(exc: Exception) -> FailureReason:
    """Classify a create_user failure into a restore-contract FailureReason.

    A username/uniqueness conflict (the create_user error body echoing
    "already exists" / "unique") maps to ``CONFLICT``; everything else is an
    upstream API error.
    """
    text = str(exc).lower()  # local-exception-text: classification only; the text is never stored
    if (
        "already exists" in text
        or "unique" in text
        or ("username" in text and "exists" in text)
    ):
        return FailureReason.CONFLICT
    return FailureReason.UPSTREAM_API_ERROR


def _sanitize_failure(exc: Exception, generated_password: str | None = None) -> str:
    """Produce a sanitized, operator-facing failure message with no secrets.

    A Dispatcharr error CAN echo request-body material (e.g. an Authorization
    header, a token, an api_key field) verbatim. Route the message through the
    shared credential masker so any such echoed secret is redacted before it
    reaches the operator-facing :class:`FailureDetail` (bead l1p4p, follow-up 3 —
    defense in depth).

    ``generated_password`` is the value this create sent (bead ``…-y65si``). A
    DRF validation error normally echoes field NAMES, not values, but a
    high-entropy random token is not something the generic masker can pattern-
    match — so it is removed by exact substring before anything else runs. It
    must never reach the report: nobody is meant to be able to recover it.
    """
    # Lazy import: keep the dbas importer free of a cloud_storage dependency at
    # module-import time (same pattern as tasks.dbas_backup). redact_secrets is the
    # canonical credential masker (precompiled patterns; never raises).
    from cloud_storage.upload_security import redact_secrets

    generic = "Upstream rejected the user creation request."
    if generated_password:
        # Checked on the raw text, before the bounded detail mapping could cut
        # the token and leave a prefix the exact-substring removal misses.
        try:
            echoed = generated_password in str(exc)  # local-exception-text: substring test only; the text is never stored
        except Exception:  # noqa: BLE001 - an unprintable error stores the fixed text
            echoed = True
        if echoed:
            return generic
    # The upstream status and scrubbed body fields, or fixed text: never the raw
    # exception text (enhancedchannelmanager-f88y3.14).
    text = _sanitize(stored_exception_text(exc, fallback=generic))
    return redact_secrets(text) or generic
