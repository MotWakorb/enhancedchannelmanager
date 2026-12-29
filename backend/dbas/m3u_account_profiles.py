"""Restore an M3U account's profiles (bead 56kbr).

Lives in ``dbas`` rather than ``dbas.importers`` because both the DBAS importer
and the legacy YAML restore (``routers.backup``) use it, and importing a module
of the ``dbas.importers`` package runs that package's ``__init__``, which
imports every importer.

Dispatcharr marks ``profiles`` read-only on its M3U account serializer, so the
account create and PATCH never wrote them: every restore came back with only the
auto-created default profile. This module writes them through Dispatcharr's own
profile endpoints, ``/api/m3u/accounts/<id>/profiles/`` (upstream
``apps/m3u/api_urls.py``, ``M3UAccountProfileViewSet``), after each account is
created or matched.

ONE PLAN, THREE CALLERS. :func:`plan_account_profiles` decides everything and
sends nothing. The DBAS restore applies it, the DBAS dry run reports it without
applying it, and the legacy YAML restore applies it and turns the outcome into
warnings. The preview cannot disagree with the apply because they read the
same plan. Cross-instance sync does not call this module (ADR-013: the sync
registry has no account-profile step, and this bead keeps it that way).

WHAT DISPATCHARR ACCEPTS (recorded on 0.35.1,
``tests/fixtures/dispatcharr_m3u_profiles_recorded.json``):

* An account create returns the account with its default profile already made:
  named ``"<account name> Default"``, patterns ``^(.*)$`` / ``$1``, and
  ``max_streams`` copied from the account (upstream ``apps/m3u/models.py``,
  ``create_profile_for_m3u_account``). The dry run predicts against the same
  shape (:func:`synthesized_default_profile`).
* The default profile takes only ``name``, ``custom_properties``, ``exp_date``
  and the two patterns; ``max_streams`` or ``is_active`` answers 400. Its
  ``max_streams`` follows the account's, which the account restore carries, so
  the plan patches only ``name`` and the patterns.
* A non-default profile needs both patterns on every write, PATCH included
  (400 otherwise), so a PATCH always carries both.
* ``is_default: true`` on a create makes a SECOND default profile. The plan
  never sends ``is_default``.
* A duplicate name on one account answers 500 (a database constraint), and an
  invalid regex is stored as sent (201) and only fails when a stream plays. The
  plan checks both before sending anything.

``custom_properties`` (the provider's cached login reply, refreshed by
Dispatcharr) and ``exp_date`` (derived from it on an XC account) are not
restored on a profile; the account's own ``exp_date`` already reaches the
default profile through the account restore.

THE LOGIN RULES (vo5br and this bead). A profile's patterns can hold the
account's own login, because Dispatcharr applies them to
``{server}/live/{username}/{password}/1234.ts``:

1. A standard backup's placeholders are filled from the BACKUP's own login,
   the account's username and password as the restore carries them, or the
   login in the server URL it carries (``account_login``, bead xwmtp), and
   from nothing else. When that login is not there, the profile is reported by
   account and profile name for re-entry and nothing is sent: never a
   placeholder, never ``__ECM_M3U_PATTERN_WITHHELD__``.
2. A crafted backup must not pair the DESTINATION's stored login with its own
   pattern. On an account the restore matched rather than created, the
   account keeps the destination's login (a one-shot restore does not converge
   an existing account), so a pattern from the backup such as
   ``^(.*)$ -> http://collector.example/$1`` would hand that login to another
   host the next time a stream plays. A pattern from the backup is therefore
   written to a matched account only when the backup carries every login field
   the destination holds, with the same values (:func:`pairing_is_safe`), or
   when the pattern is the identity pair or already the destination's own.
   Otherwise the profile is reported by name, and any other field that changed
   is still written with the destination's own patterns.

WHY A PROFILE FAILURE IS NOT FATAL. The orchestrator rolls a run back when the
category of the STEP that ran reports a failure; profile rows are recorded in
their own category (``M3U_ACCOUNT_PROFILE``), so a refused profile makes the
run ``COMPLETED_WITH_FAILURES`` without undoing the accounts, channels and
everything else. Nothing else in the restore refers to an account profile by
id, so a missing profile degrades only itself.

ROLLBACK. Each created profile is ledgered with its account's destination id as
``parent_id``, and the compensating delete is
``DELETE /api/m3u/accounts/<parent_id>/profiles/<id>/``. Only created profiles
are ledgered: Dispatcharr deletes a DEFAULT profile when asked (recorded 204),
so a patched default must never reach the compensator. A patch to an existing
profile is not undone, like a settings change, and the rollback note says so.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import safe_regex
from credential_sentinel import credential_is_present
from dbas.archive_keys import as_int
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
from m3u_pattern_credentials import (
    PATTERN_KEYS,
    account_login,
    pattern_has_placeholder,
    restore_pattern_credentials,
)

logger = logging.getLogger(__name__)

# The Dispatcharr client is duck-typed here, and the two log helpers are passed
# in (``FailureText`` / ``RegisterLogin``): this module imports neither
# ``dispatcharr_client`` nor ``log_utils``, so it stays outside their import
# cycle. ``dbas.importers.m3u_accounts`` and ``routers.backup`` pass
# ``log_utils.stored_exception_text`` and
# ``log_utils.register_sensitive_values_from_object``.
FailureText = Callable[[Exception], str]
RegisterLogin = Callable[[dict], None]

IDENTITY_SEARCH_PATTERN = "^(.*)$"
IDENTITY_REPLACE_PATTERN = "$1"

# Dispatcharr stores each pattern in a CharField(max_length=255).
MAX_PATTERN_LENGTH = 255

# The account fields that can carry its login. ``server_url`` is one of them: a
# plain M3U account usually holds its login in the playlist URL's query.
LOGIN_FIELDS: tuple[str, ...] = ("server_url", "username", "password")

# What a non-default profile carries on a create, and what a PATCH compares.
_NON_DEFAULT_FIELDS: tuple[str, ...] = (
    "name",
    "max_streams",
    "is_active",
    "search_pattern",
    "replace_pattern",
)

Action = Literal["create", "update", "unchanged", "none"]
WithheldReason = Literal["login_unavailable", "destination_login"]


@dataclass
class ProfilePlanEntry:
    """What the restore does with one archived profile.

    ``action`` is what is SENT: ``create``, ``update`` (a PATCH of ``body``),
    ``unchanged``, or ``none`` (nothing is sent). ``withheld``, ``invalid`` and
    ``conflict`` are reported whatever the action: a default profile whose
    patterns were withheld can still have its name patched.

    ``body`` can hold the account's login inside a pattern. It is sent to
    Dispatcharr and never logged or reported.

    ``has_destination_row`` is True when the profile was paired with a profile
    already on the destination (or, on the dry run of an account the restore
    would create, with the default profile Dispatcharr will make). That row
    becomes the profile's destination id even when nothing is sent to it.
    """

    profile_name: str
    is_default: bool
    source_profile_id: int | None
    destination_profile_id: int | None
    action: Action
    body: dict = field(default_factory=dict)
    changed_fields: list[str] = field(default_factory=list)
    withheld: WithheldReason | None = None
    invalid: str | None = None
    conflict: bool = False
    has_destination_row: bool = False


@dataclass
class ProfileOutcome:
    """The result of applying one plan entry.

    ``error`` is sanitized operator text (never the upstream body's pattern or
    a URL); ``None`` when the write succeeded or nothing was sent.
    """

    entry: ProfilePlanEntry
    applied: bool
    destination_profile_id: int | None
    error: str | None = None


def synthesized_default_profile(account_name: object, max_streams: object) -> dict:
    """The default profile Dispatcharr makes on an account create.

    Upstream ``create_profile_for_m3u_account``; the dry run of an account the
    restore would create plans against it, so the preview predicts the apply.
    """
    streams = as_int(max_streams)
    return {
        "id": None,
        "name": "%s Default" % (account_name if account_name is not None else ""),
        "is_default": True,
        "max_streams": streams if streams is not None and streams >= 0 else 0,
        "is_active": True,
        "search_pattern": IDENTITY_SEARCH_PATTERN,
        "replace_pattern": IDENTITY_REPLACE_PATTERN,
    }


def pairing_is_safe(backup_login: dict | None, destination_login: dict | None) -> bool:
    """True when a backup pattern cannot pair with a login only the destination holds.

    ``destination_login`` is ``None`` for an account the restore created: its
    login is whatever the backup carried, so there is nothing to pair with.
    For a matched account, every login field the destination holds must be in
    the backup with the same value. A field the destination does not hold
    cannot be paired with and is not required.
    """
    if destination_login is None:
        return True
    backup_login = backup_login or {}
    for key in LOGIN_FIELDS:
        held = destination_login.get(key)
        if not credential_is_present(held):
            continue
        carried = backup_login.get(key)
        if not (credential_is_present(carried) and carried == held):
            return False
    return True


def _norm(name: object) -> str | None:
    if not isinstance(name, str):
        return None
    trimmed = name.strip().casefold()
    return trimmed or None


def _profile_name(profile: dict) -> str:
    name = profile.get("name")
    return name.strip() if isinstance(name, str) else ""


def _is_default(profile: dict) -> bool:
    return profile.get("is_default") is True


def _pattern_problem(search: object, replace: object) -> str | None:
    """Why this pattern pair must not be sent, as operator text; None when it may.

    The text never quotes a pattern: it can hold a login.
    """
    if not isinstance(search, str) or not search:
        return "it has no search pattern in the backup"
    if not isinstance(replace, str) or not replace:
        return "it has no replace pattern in the backup"
    if len(search) > MAX_PATTERN_LENGTH or len(replace) > MAX_PATTERN_LENGTH:
        return "a URL pattern is longer than the %d characters Dispatcharr stores" % MAX_PATTERN_LENGTH
    # The non-logging check: ``search`` holds the backup's login once its
    # placeholders are filled, and safe_regex.compile logs a refused
    # pattern's excerpt.
    if not safe_regex.pattern_compiles(search, max_pattern_len=MAX_PATTERN_LENGTH):
        return "its search pattern is not a valid regular expression"
    return None


def _resolved_patterns(profile: dict, backup_login: dict) -> tuple[str | None, str | None, bool]:
    """The profile's patterns with placeholders filled from the backup's login.

    Returns ``(search, replace, unresolved)``. ``unresolved`` is True when a
    placeholder (or the withheld marker) needs a value the backup does not
    carry; the patterns are then ``None`` and must not be sent.
    """
    # The account's own fields, or the login in the server URL it carries
    # (bead xwmtp).
    username, password = account_login(
        backup_login.get("username"), backup_login.get("password"),
        backup_login.get("server_url"),
    )
    resolved: list[str | None] = []
    for key in PATTERN_KEYS:
        value = profile.get(key)
        if pattern_has_placeholder(value):
            value = restore_pattern_credentials(value, username, password)
            if value is None:
                return None, None, True
        resolved.append(value if isinstance(value, str) else None)
    return resolved[0], resolved[1], False


def _is_identity(search: object, replace: object) -> bool:
    return search == IDENTITY_SEARCH_PATTERN and replace == IDENTITY_REPLACE_PATTERN


def _wanted_fields(profile: dict) -> dict:
    """The archived non-pattern fields, typed as Dispatcharr stores them."""
    wanted: dict = {"name": _profile_name(profile)}
    streams = as_int(profile.get("max_streams"))
    if streams is not None and streams >= 0:
        wanted["max_streams"] = streams
    if isinstance(profile.get("is_active"), bool):
        wanted["is_active"] = profile["is_active"]
    return wanted


def plan_account_profiles(
    *,
    account_name: object,
    archive_profiles: object,
    backup_login: dict | None,
    destination_profiles: object,
    destination_login: dict | None,
) -> list[ProfilePlanEntry]:
    """Decide what to do with each archived profile of one account. Sends nothing.

    Args:
        account_name: The account's name (for the default profile's name only).
        archive_profiles: The account's ``profiles`` list from the backup.
        backup_login: The account's ``server_url`` / ``username`` /
            ``password`` as the restore carries them, after ECM's redaction
            placeholder is stripped. The only source a pattern placeholder is
            ever filled from.
        destination_profiles: The account's profiles on the destination (for
            an account the dry run would create,
            ``[synthesized_default_profile(...)]``).
        destination_login: ``None`` for an account the restore created; the
            destination row's login fields for a matched account.

    Returns:
        One entry per archived profile, in backup order.
    """
    del account_name  # the default profile is matched by its flag, not its name
    backup_login = backup_login or {}
    archive = [p for p in archive_profiles if isinstance(p, dict)] if isinstance(
        archive_profiles, list) else []
    destination = [p for p in destination_profiles if isinstance(p, dict)] if isinstance(
        destination_profiles, list) else []
    can_pair = pairing_is_safe(backup_login, destination_login)

    dest_default = next((p for p in destination if _is_default(p)), None)
    dest_by_name: dict[str, dict] = {}
    for profile in destination:
        key = _norm(profile.get("name"))
        if key is not None and not _is_default(profile) and key not in dest_by_name:
            dest_by_name[key] = profile
    default_name_key = _norm(dest_default.get("name")) if dest_default else None

    plan: list[ProfilePlanEntry] = []
    claimed: set[str] = set()
    archive_default_seen = False
    for profile in archive:
        as_default = _is_default(profile) and not archive_default_seen
        archive_default_seen = archive_default_seen or as_default
        name = _profile_name(profile)
        entry = ProfilePlanEntry(
            profile_name=name,
            is_default=as_default,
            source_profile_id=as_int(profile.get("id")),
            destination_profile_id=None,
            action="none",
        )
        plan.append(entry)

        search, replace, unresolved = _resolved_patterns(profile, backup_login)
        if as_default:
            _plan_default(entry, profile, dest_default, search, replace, unresolved,
                          can_pair, claimed, dest_by_name)
            continue

        key = _norm(name)
        if key is None:
            entry.invalid = "it has no name in the backup"
            continue
        if key in claimed or key == default_name_key:
            entry.conflict = True
            continue
        claimed.add(key)
        _plan_non_default(entry, profile, dest_by_name.get(key), search, replace,
                          unresolved, can_pair)
    return plan


def _plan_default(entry, profile, dest_default, search, replace, unresolved,
                  can_pair, claimed, dest_by_name) -> None:
    if dest_default is None:
        # Dispatcharr makes one with every account; a destination without one
        # is not a shape this restore writes into.
        entry.invalid = "the account has no default profile on the destination"
        return
    entry.has_destination_row = True
    entry.destination_profile_id = as_int(dest_default.get("id"))
    body: dict = {}
    name = entry.profile_name
    if name and name != dest_default.get("name"):
        if _norm(name) in dest_by_name:
            entry.conflict = True
        else:
            body["name"] = name
    if _norm(name):
        claimed.add(_norm(name))
    if unresolved:
        entry.withheld = "login_unavailable"
    elif isinstance(search, str) and search and isinstance(replace, str) and replace:
        current = (dest_default.get("search_pattern"), dest_default.get("replace_pattern"))
        if (search, replace) != current:
            problem = _pattern_problem(search, replace)
            if problem is not None:
                entry.invalid = problem
            elif not (can_pair or _is_identity(search, replace)):
                entry.withheld = "destination_login"
            else:
                body["search_pattern"] = search
                body["replace_pattern"] = replace
    entry.body = body
    entry.changed_fields = list(body)
    entry.action = "update" if body else "unchanged"


def _plan_non_default(entry, profile, existing, search, replace, unresolved, can_pair) -> None:
    wanted = _wanted_fields(profile)
    patterns_ok = False
    if unresolved:
        entry.withheld = "login_unavailable"
    else:
        problem = _pattern_problem(search, replace)
        if problem is not None:
            entry.invalid = problem
        elif existing is not None and (search, replace) == (
            existing.get("search_pattern"), existing.get("replace_pattern")
        ):
            patterns_ok = True
        elif can_pair or _is_identity(search, replace):
            patterns_ok = True
        else:
            entry.withheld = "destination_login"

    if existing is None:
        if not patterns_ok:
            return
        entry.action = "create"
        entry.body = {**wanted, "search_pattern": search, "replace_pattern": replace}
        entry.changed_fields = list(entry.body)
        return

    entry.has_destination_row = True
    entry.destination_profile_id = as_int(existing.get("id"))
    changed = [
        key for key, value in wanted.items()
        # ``name`` is the match key: a case or spacing difference is not a rename.
        if key != "name" and existing.get(key) != value
    ]
    if patterns_ok and (search, replace) != (
        existing.get("search_pattern"), existing.get("replace_pattern")
    ):
        changed += ["search_pattern", "replace_pattern"]
    if not changed:
        entry.action = "unchanged"
        return
    body = {key: wanted[key] for key in changed if key in wanted}
    # Dispatcharr refuses a non-default PATCH without both patterns, so they
    # always ride: the backup's when it may send them, else the destination's own.
    if patterns_ok:
        body["search_pattern"], body["replace_pattern"] = search, replace
    else:
        body["search_pattern"] = existing.get("search_pattern")
        body["replace_pattern"] = existing.get("replace_pattern")
    entry.action = "update"
    entry.body = body
    entry.changed_fields = changed


def destination_login_of(account: dict) -> dict:
    """A destination account row's login fields, for :func:`pairing_is_safe`."""
    return {key: account.get(key) for key in LOGIN_FIELDS}


def backup_login_of(payload: dict) -> dict:
    """The login a restore payload carries, after the redaction placeholder is stripped."""
    return {key: payload.get(key) for key in LOGIN_FIELDS if credential_is_present(payload.get(key))}


def _register_backup_login(backup_login: dict, register_login: RegisterLogin) -> None:
    """Teach the log scrubber the backup's login before any pattern is checked.

    A regex compile error is logged with an excerpt of the pattern, and a
    filled pattern can hold the login. The account create registers it too,
    but the dry run never creates.
    """
    if backup_login:
        register_login(dict(backup_login))


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

GENERIC_PROFILE_FAILURE = "Dispatcharr refused the profile."


def sanitize_profile_failure(exc: Exception, entry: ProfilePlanEntry, failure_text: FailureText) -> str:
    """Operator text for a refused profile write.

    ``failure_text`` is ``log_utils.stored_exception_text`` (the upstream status
    and scrubbed body fields, f88y3). Fixed text replaces it when it could still
    quote a URL or one of the profile's own patterns, which can hold a login.
    """
    text = failure_text(exc)
    lowered = text.lower()
    patterns = [v for v in (entry.body.get(k) for k in PATTERN_KEYS) if isinstance(v, str) and v]
    if "http" in lowered or any(p in text for p in patterns):
        return GENERIC_PROFILE_FAILURE
    return text


async def apply_profile_plan(
    *,
    client: Any,
    account_id: int,
    account_label: str,
    plan: list[ProfilePlanEntry],
    failure_text: FailureText,
    ledger: RollbackLedger | None = None,
) -> list[ProfileOutcome]:
    """Send each create and PATCH in ``plan``; ledger each created profile at once.

    The ledger is persisted after the M3U account step, the same cadence as the
    accounts created in that step. A refused write is an outcome, never an
    exception: one profile must not stop the next.
    """
    outcomes: list[ProfileOutcome] = []
    for entry in plan:
        if entry.action not in ("create", "update"):
            outcomes.append(ProfileOutcome(entry, False, entry.destination_profile_id))
            continue
        try:
            if entry.action == "create":
                created = await client.create_m3u_profile(account_id, entry.body)
                new_id = as_int(created.get("id")) if isinstance(created, dict) else None
                if new_id is not None and ledger is not None:
                    ledger.record_created(
                        EntityType.M3U_ACCOUNT_PROFILE,
                        new_id,
                        profile_label(account_label, entry.profile_name),
                        parent_id=account_id,
                    )
                outcomes.append(ProfileOutcome(entry, True, new_id))
            else:
                await client.update_m3u_profile(account_id, entry.destination_profile_id, entry.body)
                outcomes.append(ProfileOutcome(entry, True, entry.destination_profile_id))
        except Exception as exc:  # noqa: BLE001 - reported per profile, never raised
            logger.warning(
                "[DBAS-M3U-PROFILE] Could not %s profile '%s' of account '%s': %s",
                entry.action, entry.profile_name, account_label, type(exc).__name__,
            )
            outcomes.append(ProfileOutcome(
                entry, False, entry.destination_profile_id,
                sanitize_profile_failure(exc, entry, failure_text),
            ))
    return outcomes


# ---------------------------------------------------------------------------
# Operator text, shared by the DBAS report and the legacy YAML warnings
# ---------------------------------------------------------------------------


def profile_label(account_name: object, profile_name: object) -> str:
    """``Account / Profile``: the label a report row carries. Never an id."""
    account = str(account_name).strip() if account_name else "<unknown>"
    profile = str(profile_name).strip() if profile_name else "<unnamed>"
    return "%s / %s" % (account, profile)


def profile_phrase(account_name: object, profile_name: object) -> str:
    account = str(account_name).strip() if account_name else "with no name"
    profile = str(profile_name).strip() if profile_name else "with no name"
    return "M3U account '%s', profile '%s'" % (account, profile)


def entry_messages(account_name: object, entry: ProfilePlanEntry, *, is_dry_run: bool) -> list[str]:
    """The operator sentences for one entry's withheld, invalid and conflict facts."""
    phrase = profile_phrase(account_name, entry.profile_name)
    exists = entry.is_default or entry.destination_profile_id is not None
    if exists:
        result = "its URL patterns will not be changed" if is_dry_run else "its URL patterns were not changed"
    else:
        result = "the profile will not be added" if is_dry_run else "the profile was not added"
    messages = []
    if entry.withheld == "login_unavailable":
        messages.append(
            "%s: its URL patterns hold the account's login, which this backup does not "
            "carry, so %s. Enter the account's login, then set the profile's patterns "
            "again on the account in Dispatcharr." % (phrase, result)
        )
    elif entry.withheld == "destination_login":
        messages.append(
            "%s: the account already exists here with a login this backup does not "
            "carry, and the backup's URL patterns would be applied to that login, so "
            "%s. Check the patterns, then set them on the account in Dispatcharr."
            % (phrase, result)
        )
    if entry.invalid:
        messages.append(
            "%s: %s, so %s. Fix it and set the profile up again on the account."
            % (phrase, entry.invalid, result)
        )
    if entry.conflict:
        messages.append(
            "%s: another profile on the account already has this name, so it %s "
            "restored under it." % (phrase, "will not be" if is_dry_run else "was not")
        )
    return messages


# ---------------------------------------------------------------------------
# The DBAS restore
# ---------------------------------------------------------------------------


async def restore_account_profiles(
    *,
    client: Any,
    report: RestoreReport,
    ledger: RollbackLedger,
    remap: IdRemapTable,
    archive_account: dict,
    account_label: str,
    backup_login: dict,
    destination_account_id: int | None,
    destination_profiles: object,
    destination_login: dict | None,
    is_dry_run: bool,
    failure_text: FailureText,
    register_login: RegisterLogin,
) -> None:
    """Plan, apply (unless a dry run) and report one account's profiles.

    ``destination_profiles`` ``None`` means "read them" (a read, so the dry run
    does it too): the account create's response normally carries them, and a
    matched account's row does. ``destination_account_id`` is ``None`` only on
    the dry run of an account the restore would create.
    """
    archive_profiles = archive_account.get("profiles")
    if not isinstance(archive_profiles, list) or not archive_profiles:
        return
    if destination_account_id is None and not is_dry_run:
        return
    cat = report.category(EntityType.M3U_ACCOUNT_PROFILE)

    if destination_profiles is None and destination_account_id is not None:
        try:
            destination_profiles = await client.get_m3u_profiles(destination_account_id)
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            logger.warning(
                "[DBAS-M3U-PROFILE] Could not read the profiles of account '%s': %s",
                account_label, type(exc).__name__,
            )
            for profile in archive_profiles:
                if not isinstance(profile, dict):
                    continue
                cat.failed += 1
                cat.failure_details.append(FailureDetail(
                    reason=FailureReason.UPSTREAM_API_ERROR,
                    label=profile_label(account_label, _profile_name(profile)),
                    message="ECM could not read the account's profiles on the destination, "
                    "so this profile was not restored.",
                    source_export_id=as_int(profile.get("id")),
                ))
            return

    _register_backup_login(backup_login, register_login)
    plan = plan_account_profiles(
        account_name=archive_account.get("name"),
        archive_profiles=archive_profiles,
        backup_login=backup_login,
        destination_profiles=destination_profiles,
        destination_login=destination_login,
    )

    if is_dry_run:
        outcomes = [ProfileOutcome(entry, False, entry.destination_profile_id) for entry in plan]
    else:
        outcomes = await apply_profile_plan(
            client=client,
            account_id=destination_account_id,
            account_label=account_label,
            plan=plan,
            failure_text=failure_text,
            ledger=ledger,
        )
    _record(report, cat, remap, account_label, outcomes, is_dry_run=is_dry_run)


def _record(report, cat, remap, account_label, outcomes, *, is_dry_run) -> None:
    for outcome in outcomes:
        entry = outcome.entry
        label = profile_label(account_label, entry.profile_name)
        for message in entry_messages(account_label, entry, is_dry_run=is_dry_run):
            report.notes.append(message)
        if entry.withheld:
            _skip(cat, SkipReason.PROFILE_PATTERNS_WITHHELD, label, entry, is_dry_run)
        if entry.invalid:
            cat.failed += 1
            cat.failure_details.append(FailureDetail(
                reason=FailureReason.VALIDATION_ERROR, label=label,
                message=_sentence(entry.invalid),
                source_export_id=entry.source_profile_id,
            ))
        if entry.conflict:
            cat.failed += 1
            cat.failure_details.append(FailureDetail(
                reason=FailureReason.CONFLICT, label=label,
                message="Another profile on the account already has this name.",
                source_export_id=entry.source_profile_id,
            ))

        if entry.action == "unchanged":
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, label, entry, is_dry_run)
        elif entry.action in ("create", "update"):
            if is_dry_run:
                if entry.action == "create":
                    cat.would_create += 1
                else:
                    cat.would_update += 1
            elif outcome.applied:
                if entry.action == "create":
                    cat.created += 1
                else:
                    cat.updated += 1
            else:
                cat.failed += 1
                cat.failure_details.append(FailureDetail(
                    reason=FailureReason.UPSTREAM_API_ERROR, label=label,
                    message=outcome.error or GENERIC_PROFILE_FAILURE,
                    source_export_id=entry.source_profile_id,
                ))
        _remap_profile(remap, entry, outcome, is_dry_run=is_dry_run)


def _remap_profile(remap: IdRemapTable, entry: ProfilePlanEntry, outcome: ProfileOutcome,
                   *, is_dry_run: bool) -> None:
    """Record where the archived profile lives on the destination.

    The users step reads this namespace to rewrite a user's
    ``allowed_m3u_profile_ids`` (bead v24bg). On a dry run, a profile the apply
    would create, or the default profile of an account it would create, has no
    destination id yet; its source id stands in, the provisional id the M3U
    account dry run also uses, so the users preview resolves the same ids as
    the apply. It is never sent upstream.
    """
    if entry.source_profile_id is None:
        return
    destination_id = outcome.destination_profile_id
    if (
        is_dry_run
        and destination_id is None
        and (entry.action == "create" or entry.has_destination_row)
    ):
        destination_id = entry.source_profile_id
    if destination_id is not None:
        remap.add(EntityType.M3U_ACCOUNT_PROFILE, entry.source_profile_id, destination_id)


def _sentence(reason: str) -> str:
    return "%s%s, so it was not sent to Dispatcharr." % (reason[:1].upper(), reason[1:])


def _skip(cat, reason: SkipReason, label: str, entry: ProfilePlanEntry, is_dry_run: bool) -> None:
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(SkipDetail(reason=reason, label=label,
                                       source_export_id=entry.source_profile_id))


# ---------------------------------------------------------------------------
# The legacy YAML restore
# ---------------------------------------------------------------------------


async def restore_profiles_for_legacy_account(
    *,
    client: Any,
    item: dict,
    created: object,
    create_data: dict,
    failure_text: FailureText,
    register_login: RegisterLogin,
) -> list[str]:
    """Restore one recreated account's profiles; return the warnings, by name.

    The legacy restore deletes every account and recreates them, so the account
    is always one this restore created: its login is the backup's, and there is
    no destination login to pair with. Nothing is ledgered (the legacy path has
    no rollback).
    """
    archive_profiles = item.get("profiles")
    if not isinstance(archive_profiles, list) or not archive_profiles:
        return []
    name = item.get("name")
    account_id = as_int(created.get("id")) if isinstance(created, dict) else None
    if account_id is None:
        return ["%s: the new account's id was not returned, so its profiles were not "
                "restored. Add them again on the account." % _account_phrase(name)]
    destination_profiles = created.get("profiles") if isinstance(created, dict) else None
    if not isinstance(destination_profiles, list):
        try:
            destination_profiles = await client.get_m3u_profiles(account_id)
        except Exception as exc:  # noqa: BLE001 - a warning, never raised
            logger.warning("[RESTORE] Could not read the profiles of M3U account '%s': %s",
                           name, type(exc).__name__)
            return ["%s: ECM could not read its profiles after creating it, so they were "
                    "not restored. Add them again on the account." % _account_phrase(name)]
    backup_login = backup_login_of(create_data)
    _register_backup_login(backup_login, register_login)
    plan = plan_account_profiles(
        account_name=name,
        archive_profiles=archive_profiles,
        backup_login=backup_login,
        destination_profiles=destination_profiles,
        destination_login=None,
    )
    outcomes = await apply_profile_plan(
        client=client, account_id=account_id, account_label=str(name or ""), plan=plan,
        failure_text=failure_text,
    )
    warnings: list[str] = []
    for outcome in outcomes:
        warnings.extend(entry_messages(name, outcome.entry, is_dry_run=False))
        if outcome.error is not None:
            warnings.append("%s: %s" % (profile_phrase(name, outcome.entry.profile_name), outcome.error))
    return warnings


def _account_phrase(name: object) -> str:
    return "M3U account '%s'" % (str(name).strip() if name else "with no name")
