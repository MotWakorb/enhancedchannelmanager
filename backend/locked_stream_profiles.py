"""Locked stream profiles that earlier ECM restores may have left (bead enhancedchannelmanager-owwh7).

Before beads iu79c and shx57, the DBAS restore and sync, the legacy YAML
restore and ``POST /api/stream-profiles`` forwarded a profile's ``locked`` flag
to Dispatcharr. Dispatcharr refuses to edit or delete a locked stream profile
(v0.35.1 ``core/signals.py`` ``prevent_deletion_if_locked``,
``core/api_views.py`` ``LockedProfileViewSet.destroy``), so a row created that
way can never be removed through Dispatcharr's UI or API. ECM no longer sends
the flag; this module finds the rows already there so the operator can be told.

A profile is suspect when it is locked and is not one of Dispatcharr's built-in
profiles. ECM cannot narrow that to "created by an ECM restore": the restore
ledger is deleted when a restore succeeds and the restore report carries
counts, not names, so nothing durable records which profiles a restore made.
The report says so.

This is a leaf module (no app imports) so any router or task can use it
without adding an import-cycle edge.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

# Dispatcharr's own migrations seed exactly these stream profiles locked:
# 0006 ffmpeg and streamlink, 0007 Proxy and Redirect, 0019 VLC; 0030 renames
# ffmpeg and streamlink to FFmpeg and Streamlink. Dispatcharr looks them up by
# name case-insensitively (``StreamProfile.get_locked``), so the set is
# casefolded and matched the same way.
BUILTIN_STREAM_PROFILE_NAMES = frozenset({"ffmpeg", "streamlink", "proxy", "redirect", "vlc"})

REASON_NOT_BUILT_IN = "not_built_in"
REASON_DUPLICATE_BUILT_IN_NAME = "duplicate_built_in_name"

# What the detection rests on. Named in the API response so a consumer can tell
# a ledger-backed attribution (which does not exist today) from this fallback.
BASIS_LOCKED_NOT_BUILT_IN = "locked_not_built_in"

GUIDE_SECTION_TITLE = "A stream profile is locked and cannot be deleted"
GUIDE_REF = (
    "docs/user_guide/backup-restore/troubleshoot-restore.md"
    "#a-stream-profile-is-locked-and-cannot-be-deleted"
)


def _is_locked(profile: dict) -> bool:
    # Only an explicit boolean counts, as for the locked M3U account.
    return profile.get("locked") is True


def _name_key(name: Any) -> str:
    return str(name or "").strip().casefold()


def _id_order(profile: dict) -> tuple[int, Any]:
    pid = profile.get("id")
    return (0, pid) if isinstance(pid, int) and not isinstance(pid, bool) else (1, 0)


def suspect_locked_stream_profiles(profiles: Optional[Iterable[Any]]) -> list[dict]:
    """The locked stream profiles that are not Dispatcharr built-ins.

    A locked profile whose name is not a built-in name is suspect. Where more
    than one locked profile carries the same built-in name, the lowest id is
    the seeded built-in and every later one is suspect: the legacy YAML restore
    matched existing profiles by exact name, so a backup's locked ``ffmpeg``
    could land beside a destination's ``FFmpeg``.

    Args:
        profiles: The list ``GET /api/core/streamprofiles/`` returns. Non-dict
            entries are ignored.

    Returns:
        ``{"id", "name", "reason"}`` dicts ordered by id, where ``reason`` is
        :data:`REASON_NOT_BUILT_IN` or :data:`REASON_DUPLICATE_BUILT_IN_NAME`.
    """
    locked = [p for p in profiles or [] if isinstance(p, dict) and _is_locked(p)]
    locked.sort(key=_id_order)

    seen_built_in: set[str] = set()
    suspects: list[dict] = []
    for profile in locked:
        key = _name_key(profile.get("name"))
        if key not in BUILTIN_STREAM_PROFILE_NAMES:
            reason = REASON_NOT_BUILT_IN
        elif key in seen_built_in:
            reason = REASON_DUPLICATE_BUILT_IN_NAME
        else:
            seen_built_in.add(key)
            continue
        suspects.append({"id": profile.get("id"), "name": profile.get("name"), "reason": reason})
    return suspects


def _describe(suspect: dict) -> str:
    text = "'%s' (id %s" % (suspect["name"], suspect["id"])
    if suspect["reason"] == REASON_DUPLICATE_BUILT_IN_NAME:
        text += ", a second locked profile with a built-in profile's name"
    return text + ")"


def locked_stream_profile_report(profiles: Optional[Iterable[Any]]) -> dict:
    """The operator-facing report on suspect locked stream profiles.

    Args:
        profiles: The list ``GET /api/core/streamprofiles/`` returns.

    Returns:
        A dict with ``profiles`` (from :func:`suspect_locked_stream_profiles`),
        ``basis`` (:data:`BASIS_LOCKED_NOT_BUILT_IN`), ``guide`` (the user-guide
        section with the manual fix) and ``message`` (one paragraph naming
        every suspect profile, or ``None`` when there are none).
    """
    suspects = suspect_locked_stream_profiles(profiles)
    message = None
    if suspects:
        count = len(suspects)
        noun = "profile that is" if count == 1 else "profiles that are"
        message = (
            "Dispatcharr has %d locked stream %s not one of its built-in profiles: %s. "
            "ECM restores from before 0.18.2 build 0284 could create profiles like these, "
            "and Dispatcharr refuses to edit or delete a locked profile, so they cannot be "
            "removed from Dispatcharr's UI or from ECM. ECM keeps no lasting record of "
            "which profiles a restore created, so these are listed because they are locked "
            "and not built in. Removing one needs a manual change in Dispatcharr: see "
            "\"%s\" on the Troubleshoot a Restore page of the user guide."
            % (count, noun, "; ".join(_describe(s) for s in suspects), GUIDE_SECTION_TITLE)
        )
    return {
        "profiles": suspects,
        "basis": BASIS_LOCKED_NOT_BUILT_IN,
        "guide": GUIDE_REF,
        "message": message,
    }
