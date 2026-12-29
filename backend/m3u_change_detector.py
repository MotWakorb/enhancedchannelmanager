"""
M3U Change Detection Service.

Compares current M3U state with previous snapshots to detect changes.
"""
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict

from sqlalchemy.orm import Session

from models import M3UAccountBaseline, M3USnapshot, M3UChangeLog

logger = logging.getLogger(__name__)

# Outcomes of the identity check after a Dispatcharr URL change (bead rcp3k).
_IDENTITY_SAME = "same"
_IDENTITY_DIFFERENT = "different"
_IDENTITY_UNCONFIRMED = "unconfirmed"


@dataclass
class GroupChange:
    """Represents a change in a group."""
    group_name: str
    change_type: str  # 'added', 'removed'
    stream_count: int = 0
    enabled: bool = False  # Whether the group is enabled in the M3U


@dataclass
class StreamChange:
    """Represents stream changes within a group."""
    group_name: str
    change_type: str  # 'streams_added', 'streams_removed'
    stream_names: List[str] = field(default_factory=list)
    count: int = 0
    enabled: bool = False  # Whether the group is enabled in the M3U


@dataclass
class M3UChangeSet:
    """
    Complete set of changes detected between two M3U states.
    """
    m3u_account_id: int
    previous_snapshot_id: Optional[int]
    current_snapshot_id: Optional[int]
    change_time: datetime = field(default_factory=datetime.utcnow)

    # Group-level changes
    groups_added: List[GroupChange] = field(default_factory=list)
    groups_removed: List[GroupChange] = field(default_factory=list)

    # Stream-level changes per group
    streams_added: List[StreamChange] = field(default_factory=list)
    streams_removed: List[StreamChange] = field(default_factory=list)

    # Summary stats
    total_streams_before: int = 0
    total_streams_after: int = 0

    # True when the account had no snapshot but ECM had captured it before:
    # the listing was stored as the new baseline and nothing was logged as
    # added (bead eq3sx).
    baseline_reestablished: bool = False

    # True when the baseline was re-established because, after a Dispatcharr
    # URL change, ECM could not confirm by name that this is the account it
    # captured before (bead rcp3k). Implies ``baseline_reestablished``.
    identity_unconfirmed: bool = False

    @property
    def has_changes(self) -> bool:
        """Check if any changes were detected."""
        return bool(
            self.groups_added or
            self.groups_removed or
            self.streams_added or
            self.streams_removed
        )

    @property
    def total_changes(self) -> int:
        """Count total number of change records."""
        return (
            len(self.groups_added) +
            len(self.groups_removed) +
            len(self.streams_added) +
            len(self.streams_removed)
        )

    @property
    def stream_count_delta(self) -> int:
        """Net change in stream count."""
        return self.total_streams_after - self.total_streams_before

    def to_dict(self) -> dict:
        """Convert to dictionary for API responses."""
        return {
            "m3u_account_id": self.m3u_account_id,
            "previous_snapshot_id": self.previous_snapshot_id,
            "current_snapshot_id": self.current_snapshot_id,
            "change_time": self.change_time.isoformat() + "Z",
            "has_changes": self.has_changes,
            "total_changes": self.total_changes,
            "groups_added": [{"group_name": g.group_name, "stream_count": g.stream_count} for g in self.groups_added],
            "groups_removed": [{"group_name": g.group_name, "stream_count": g.stream_count} for g in self.groups_removed],
            "streams_added": [{"group_name": s.group_name, "count": s.count, "stream_names": s.stream_names[:10]} for s in self.streams_added],
            "streams_removed": [{"group_name": s.group_name, "count": s.count, "stream_names": s.stream_names[:10]} for s in self.streams_removed],
            "total_streams_before": self.total_streams_before,
            "total_streams_after": self.total_streams_after,
            "stream_count_delta": self.stream_count_delta,
        }


class M3UChangeDetector:
    """
    Service for detecting changes between M3U playlist states.
    """

    def __init__(self, db: Session):
        self.db = db

    def create_snapshot(
        self,
        m3u_account_id: int,
        groups_data: List[Dict],
        total_streams: int,
        dispatcharr_updated_at: Optional[str] = None,
        stream_names_by_group: Optional[Dict[str, List[str]]] = None,
        *,
        commit: bool = True,
        account_name: Optional[str] = None,
    ) -> M3USnapshot:
        """
        Create a new M3U snapshot from current state.

        Also records, in the same transaction, that ECM holds a baseline for
        the account (``m3u_account_baselines``, bead eq3sx).

        Args:
            m3u_account_id: The M3U account ID from Dispatcharr
            groups_data: List of dicts with 'name' and 'stream_count' for each group
            total_streams: Total number of streams in the playlist
            dispatcharr_updated_at: Dispatcharr's updated_at timestamp (for change monitoring)
            stream_names_by_group: Optional dict mapping group names to stream name lists
                                   (stored in snapshot to enable removed stream tracking)
            commit: False flushes instead, leaving the caller to commit the
                snapshot together with its change log (bead hjtln.18).
            account_name: The account's current name, kept on the baseline
                row. None or empty keeps the name already recorded.

        Returns:
            The created M3USnapshot
        """
        # Enrich groups_data with stream names if available
        enriched_groups = []
        groups_with_names = 0
        for group in groups_data:
            group_copy = dict(group)
            group_name = group.get("name")
            # enhancedchannelmanager-05h8w: persist the authoritative
            # ``is_stale`` flag (from /api/m3u/accounts/ channel_groups[])
            # into the snapshot's groups_data JSON blob. Defaulted to
            # False so legacy current_groups dicts that predate the field
            # still serialize cleanly. Old persisted snapshots that lack
            # the key are handled at read time (callers default to False).
            group_copy["is_stale"] = group.get("is_stale", False)
            if stream_names_by_group and group_name in stream_names_by_group:
                group_copy["stream_names"] = stream_names_by_group[group_name]
                groups_with_names += 1
            enriched_groups.append(group_copy)

        logger.info("[M3U-CHANGE] Creating snapshot: %s groups, %s with stream_names", len(groups_data), groups_with_names)

        snapshot = M3USnapshot(
            m3u_account_id=m3u_account_id,
            snapshot_time=datetime.utcnow(),
            total_streams=total_streams,
            dispatcharr_updated_at=dispatcharr_updated_at,
        )
        snapshot.set_groups_data({"groups": enriched_groups})

        self.db.add(snapshot)
        self._record_baseline(m3u_account_id, account_name, snapshot.snapshot_time)
        if commit:
            self.db.commit()
            self.db.refresh(snapshot)
        else:
            self.db.flush()  # assigns snapshot.id for the change set

        logger.info(
            "[M3U-CHANGE] Created snapshot %s for account %s: %s groups, %s streams",
            snapshot.id, m3u_account_id, len(groups_data), total_streams
        )

        return snapshot

    def _record_baseline(
        self, m3u_account_id: int, account_name: Optional[str], captured_at: datetime,
    ) -> None:
        """Add or refresh the account's ``m3u_account_baselines`` row. The
        first capture's time is kept; a non-empty name replaces the old one."""
        marker = self.db.get(M3UAccountBaseline, m3u_account_id)
        if marker is None:
            self.db.add(M3UAccountBaseline(
                m3u_account_id=m3u_account_id,
                first_captured_at=captured_at,
                account_name=account_name or None,
            ))
        elif account_name:
            marker.account_name = account_name

    def baseline_was_stored(self, m3u_account_id: int) -> bool:
        """Whether ECM has stored a change baseline for this account before.

        True when the account has a ``m3u_account_baselines`` row, or any
        change-log row: every change row was written together with a snapshot
        of the account, and change rows outlive their snapshot (the foreign
        key is ON DELETE SET NULL).
        """
        if self.db.get(M3UAccountBaseline, m3u_account_id) is not None:
            return True
        return self.db.query(
            self.db.query(M3UChangeLog.id)
            .filter(M3UChangeLog.m3u_account_id == m3u_account_id)
            .exists()
        ).scalar()

    def _check_identity_after_server_change(
        self, m3u_account_id: int, account_name: Optional[str],
    ) -> Optional[str]:
        """Settle a pending Dispatcharr URL change for this account (bead rcp3k).

        Returns None when no change is pending. Otherwise compares
        Dispatcharr's account name with the one recorded at the last capture:

        - equal: ``_IDENTITY_SAME``; the flag is cleared and the listing is
          diffed as usual;
        - both present and different: ``_IDENTITY_DIFFERENT``; this id now
          names another account, so the old account's snapshots, change rows
          and marker are removed and the listing is a new provider's;
        - either missing: ``_IDENTITY_UNCONFIRMED``; the flag is cleared and
          the caller stores the listing quietly, keeping the old rows.

        A rename in Dispatcharr between the last capture and the URL change
        reads as a different account. Nothing is committed here.
        """
        marker = self.db.get(M3UAccountBaseline, m3u_account_id)
        if marker is None or marker.server_changed_at is None:
            return None
        recorded = marker.account_name
        if not (recorded and recorded.strip() and account_name and account_name.strip()):
            marker.server_changed_at = None
            return _IDENTITY_UNCONFIRMED
        if recorded == account_name:
            marker.server_changed_at = None
            return _IDENTITY_SAME
        changes = self.db.query(M3UChangeLog).filter(
            M3UChangeLog.m3u_account_id == m3u_account_id,
        ).delete(synchronize_session=False)
        snapshots = self.db.query(M3USnapshot).filter(
            M3USnapshot.m3u_account_id == m3u_account_id,
        ).delete(synchronize_session=False)
        self.db.delete(marker)
        self.db.flush()
        logger.warning(
            "[M3U-CHANGE] Account %s is now named %r, not %r as before the "
            "Dispatcharr URL changed; treating it as a new provider and removing "
            "the old account's %s snapshots and %s change-log rows",
            m3u_account_id, account_name, recorded, snapshots, changes,
        )
        return _IDENTITY_DIFFERENT

    def get_latest_snapshot(self, m3u_account_id: int) -> Optional[M3USnapshot]:
        """Get the most recent snapshot for an M3U account."""
        return (
            self.db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == m3u_account_id)
            .order_by(M3USnapshot.snapshot_time.desc())
            .first()
        )

    def get_previous_snapshot(self, m3u_account_id: int, before_snapshot_id: int) -> Optional[M3USnapshot]:
        """Get the snapshot before a given snapshot ID."""
        return (
            self.db.query(M3USnapshot)
            .filter(
                M3USnapshot.m3u_account_id == m3u_account_id,
                M3USnapshot.id < before_snapshot_id,
            )
            .order_by(M3USnapshot.snapshot_time.desc())
            .first()
        )

    def detect_changes(
        self,
        m3u_account_id: int,
        current_groups: List[Dict],
        current_total_streams: int,
        stream_names_by_group: Optional[Dict[str, List[str]]] = None,
        dispatcharr_updated_at: Optional[str] = None,
        *,
        commit: bool = True,
        account_name: Optional[str] = None,
    ) -> M3UChangeSet:
        """
        Detect changes between current M3U state and previous snapshot.

        With no previous snapshot, a provider ECM has never captured has its
        whole listing recorded as added. One ECM had captured before (see
        :meth:`baseline_was_stored`) lost its baseline: the listing is stored
        as the new baseline, nothing is recorded as added, and the change set
        says ``baseline_reestablished`` (bead eq3sx).

        The first capture after a Dispatcharr URL change checks the account
        by name first (:meth:`_check_identity_after_server_change`, bead
        rcp3k): the same account is diffed as usual, a different one is a new
        provider, and an unconfirmed one is stored quietly like a lost
        baseline, with ``identity_unconfirmed`` set.

        Args:
            m3u_account_id: The M3U account ID
            current_groups: List of dicts with 'name' and 'stream_count'
            current_total_streams: Total streams in current state
            stream_names_by_group: Optional dict mapping group names to stream name lists
                                   (enables detailed stream-level change detection)
            dispatcharr_updated_at: Dispatcharr's updated_at timestamp (for change monitoring)
            commit: passed to :meth:`create_snapshot`.
            account_name: passed to :meth:`create_snapshot`.

        Returns:
            M3UChangeSet with all detected changes
        """
        # Before anything is read: a different account's rows are removed here.
        identity = self._check_identity_after_server_change(m3u_account_id, account_name)

        # Get previous snapshot
        previous_snapshot = self.get_latest_snapshot(m3u_account_id)
        # Read before create_snapshot, which records the baseline marker.
        baseline_lost = previous_snapshot is None and self.baseline_was_stored(m3u_account_id)
        identity_unconfirmed = identity == _IDENTITY_UNCONFIRMED
        if identity_unconfirmed and previous_snapshot is not None:
            # Do not diff against a snapshot that may be another account's.
            baseline_lost = True

        # Create new snapshot for current state (include stream names for future removal tracking)
        current_snapshot = self.create_snapshot(
            m3u_account_id=m3u_account_id,
            groups_data=current_groups,
            total_streams=current_total_streams,
            dispatcharr_updated_at=dispatcharr_updated_at,
            stream_names_by_group=stream_names_by_group,
            commit=commit,
            account_name=account_name,
        )

        change_set = M3UChangeSet(
            m3u_account_id=m3u_account_id,
            previous_snapshot_id=previous_snapshot.id if previous_snapshot else None,
            current_snapshot_id=current_snapshot.id,
            total_streams_after=current_total_streams,
        )

        if baseline_lost:
            change_set.baseline_reestablished = True
            change_set.identity_unconfirmed = identity_unconfirmed
            if identity_unconfirmed:
                logger.warning(
                    "[M3U-CHANGE] Account %s (%s): the Dispatcharr URL changed and "
                    "the account name could not confirm it is the account captured "
                    "before; stored %s groups and %s streams as the new baseline "
                    "without recording them as added",
                    m3u_account_id, account_name or "unnamed", len(current_groups),
                    current_total_streams,
                )
                return change_set
            logger.warning(
                "[M3U-CHANGE] Account %s (%s) had no previous snapshot although ECM "
                "captured it before; stored %s groups and %s streams as the new "
                "baseline without recording them as added",
                m3u_account_id, account_name or "unnamed", len(current_groups),
                current_total_streams,
            )
            return change_set

        if not previous_snapshot:
            # First snapshot - record all groups as "added" to establish baseline
            # Also record streams for groups that have them
            logger.info("[M3U-CHANGE] First snapshot for account %s, recording initial state as added", m3u_account_id)
            for group in current_groups:
                stream_count = group.get("stream_count", 0)
                enabled = group.get("enabled", False)
                group_name = group["name"]
                change_set.groups_added.append(GroupChange(
                    group_name=group_name,
                    change_type="added",
                    stream_count=stream_count,
                    enabled=enabled,
                ))
                # Also record streams as "streams_added" so they appear in summaries
                # Include stream names if available (up to 50 per group)
                if stream_count > 0:
                    stream_names = []
                    if stream_names_by_group and group_name in stream_names_by_group:
                        stream_names = stream_names_by_group[group_name]
                    change_set.streams_added.append(StreamChange(
                        group_name=group_name,
                        change_type="streams_added",
                        stream_names=stream_names,
                        count=stream_count,
                        enabled=enabled,
                    ))
            return change_set

        change_set.total_streams_before = previous_snapshot.total_streams

        # Build lookup maps
        prev_data = previous_snapshot.get_groups_data()
        prev_groups = {g["name"]: g for g in prev_data.get("groups", [])}
        curr_groups = {g["name"]: g for g in current_groups}

        # Debug: count how many previous groups have stream_names
        prev_groups_with_names = sum(1 for g in prev_groups.values() if g.get("stream_names"))
        curr_groups_with_names = len(stream_names_by_group) if stream_names_by_group else 0
        logger.info("[M3U-CHANGE] Previous snapshot %s: %s groups, %s with stream_names", previous_snapshot.id, len(prev_groups), prev_groups_with_names)
        logger.info("[M3U-CHANGE] Current state: %s groups, %s with stream_names in lookup", len(curr_groups), curr_groups_with_names)

        prev_group_names = set(prev_groups.keys())
        curr_group_names = set(curr_groups.keys())

        # Detect added groups
        for group_name in curr_group_names - prev_group_names:
            group = curr_groups[group_name]
            change_set.groups_added.append(GroupChange(
                group_name=group_name,
                change_type="added",
                stream_count=group.get("stream_count", 0),
                enabled=group.get("enabled", False),
            ))

        # Detect removed groups
        for group_name in prev_group_names - curr_group_names:
            group = prev_groups[group_name]
            change_set.groups_removed.append(GroupChange(
                group_name=group_name,
                change_type="removed",
                stream_count=group.get("stream_count", 0),
                enabled=group.get("enabled", False),
            ))

        # enhancedchannelmanager-wawwh: local (not module-level) import of the
        # real per-group name-capture cap so the pure-rename guard below
        # never drifts from the value the snapshot writer actually applies.
        # Deliberately NOT imported at module scope: tasks.m3u_refresh
        # defines M3URefreshTask decorated with @register_task, which runs
        # get_registry().register(...) as an import-time side effect --
        # pulling in task_scheduler/dispatcharr_client and the task registry
        # just for a constant, for every caller of this lean module
        # (including unit tests that import M3UChangeDetector directly).
        # Same rationale services/event_sync_staleness.py documents for
        # mirroring this constant instead of importing it; here we import
        # the real one lazily rather than mirror it, since the call is
        # already deep inside a method (no top-level cost) and a mirrored
        # copy would reintroduce the "duplicated literal" problem instead.
        from tasks.m3u_refresh import MAX_STREAM_NAMES as _stream_name_cap

        # Detect stream count changes in existing groups
        for group_name in prev_group_names & curr_group_names:
            prev_count = prev_groups[group_name].get("stream_count", 0)
            curr_count = curr_groups[group_name].get("stream_count", 0)
            curr_enabled = curr_groups[group_name].get("enabled", False)

            # Get stream names from previous and current snapshots for comparison.
            # Raw lists are kept alongside the sets: the count-changed branches
            # below only ever need set membership, but the count-stable pure-
            # rename branch (enhancedchannelmanager-wawwh review round 2) needs
            # the duplicate-preserving lists for multiset (Counter) diffing --
            # a set collapses ["Event A", "Event A"] to one entry and would hide
            # a duplicate-name replacement.
            prev_stream_names_list = prev_groups[group_name].get("stream_names", []) or []
            curr_stream_names_list = (
                stream_names_by_group.get(group_name, []) if stream_names_by_group else []
            ) or []
            prev_stream_names = set(prev_stream_names_list)
            curr_stream_names = set(curr_stream_names_list)

            # Debug log for groups with stream count changes
            if curr_count != prev_count:
                logger.info("[M3U-CHANGE] Group '%s': prev_count=%s, curr_count=%s, "
                           "prev_names_count=%s, curr_names_count=%s",
                           group_name, prev_count, curr_count, len(prev_stream_names), len(curr_stream_names))

            if curr_count > prev_count:
                diff = curr_count - prev_count
                # Find actually added streams (in current but not in previous)
                if prev_stream_names and curr_stream_names:
                    added_streams = list(curr_stream_names - prev_stream_names)
                elif curr_stream_names:
                    # No previous stream names, show all current
                    added_streams = list(curr_stream_names)
                else:
                    added_streams = []

                logger.info("[M3U-CHANGE] Group '%s': Recording %s streams added, %s names captured", group_name, diff, len(added_streams))
                change_set.streams_added.append(StreamChange(
                    group_name=group_name,
                    change_type="streams_added",
                    stream_names=added_streams,
                    count=diff,
                    enabled=curr_enabled,
                ))
            elif curr_count < prev_count:
                diff = prev_count - curr_count
                # Find actually removed streams (in previous but not in current)
                if prev_stream_names and curr_stream_names:
                    removed_streams = list(prev_stream_names - curr_stream_names)
                elif prev_stream_names:
                    # No current stream names available, but we have previous - show what was there
                    # This can happen if the group was disabled
                    removed_streams = list(prev_stream_names)
                else:
                    removed_streams = []

                logger.info("[M3U-CHANGE] Group '%s': Recording %s streams removed, %s names captured", group_name, diff, len(removed_streams))
                change_set.streams_removed.append(StreamChange(
                    group_name=group_name,
                    change_type="streams_removed",
                    stream_names=removed_streams,
                    count=diff,
                    enabled=curr_enabled,
                ))
            elif (
                prev_stream_names
                and curr_stream_names
                and prev_count < _stream_name_cap
                and curr_count < _stream_name_cap
            ):
                # enhancedchannelmanager-wawwh: stream COUNT is unchanged but
                # membership differs -- a pure rename (old name out, new name
                # in, e.g. a PPV slot provider swapping "Event A" for "Event
                # B" in place). The count-equality gate above only ever
                # compared counts, so this case previously recorded nothing.
                # prev_stream_names/curr_stream_names are already built
                # above for every common group each refresh (not just
                # count-changed ones), so this reuses sets that are already
                # in memory -- no additional fetch, and the set-difference
                # itself is bounded by the capture cap per side, same cost
                # class as the added/removed branches above.
                #
                # The count < cap check (not just "both sets non-empty") is
                # load-bearing, not cosmetic: get_streams_grouped() caps each
                # group's captured name list at MAX_STREAM_NAMES, and
                # Dispatcharr's stream listing carries no explicit ordering
                # param (DRF unordered-queryset gotcha) -- a >=cap group can
                # get a different truncated *window* of names between two
                # refreshes with byte-identical real membership, which would
                # fabricate a phantom rename (prev/curr sets both non-empty,
                # both size-500, but drawn from different pages). Requiring
                # BOTH snapshots' TRUE totals (stream_count, not the
                # truncated list length) to be below the cap guarantees each
                # captured list is the group's COMPLETE membership, not a
                # window of it, so the set diff is a real diff. A group at or
                # above the cap stays silent here -- matching the codebase's
                # existing philosophy for this exact cap (see
                # services/event_sync_staleness.py: "the cap can cause missed
                # detections, never false staleness").
                #
                # enhancedchannelmanager-wawwh review round 2: use multiset
                # (Counter) semantics, not set semantics, here. The captured
                # per-group name lists preserve duplicates (m3u_refresh.py
                # appends names as-is), but a plain set() collapses repeats --
                # ["Event A", "Event A"] -> ["Event A", "Event B"] would diff
                # as "added Event B" with no removal, hiding the fact that one
                # of the two "Event A" occurrences was actually replaced. The
                # sub-cap guard above already guarantees both lists are
                # COMPLETE captures (never a truncated window), so Counter
                # subtraction is a sound multiset diff: added = curr - prev,
                # removed = prev - curr, each keeping only positive counts.
                added_counter = Counter(curr_stream_names_list) - Counter(prev_stream_names_list)
                removed_counter = Counter(prev_stream_names_list) - Counter(curr_stream_names_list)
                added_streams = list(added_counter.elements())
                removed_streams = list(removed_counter.elements())

                if added_streams or removed_streams:
                    logger.info(
                        "[M3U-CHANGE] Group '%s': count stable at %s but names changed "
                        "(pure rename) -- %s added, %s removed",
                        group_name, curr_count, len(added_streams), len(removed_streams)
                    )
                    if added_streams:
                        change_set.streams_added.append(StreamChange(
                            group_name=group_name,
                            change_type="streams_added",
                            stream_names=added_streams,
                            count=len(added_streams),
                            enabled=curr_enabled,
                        ))
                    if removed_streams:
                        change_set.streams_removed.append(StreamChange(
                            group_name=group_name,
                            change_type="streams_removed",
                            stream_names=removed_streams,
                            count=len(removed_streams),
                            enabled=curr_enabled,
                        ))

        if change_set.has_changes:
            logger.info(
                "[M3U-CHANGE] Detected changes for account %s: "
                "+%s groups, -%s groups, +%s streams, -%s streams",
                m3u_account_id, len(change_set.groups_added), len(change_set.groups_removed),
                sum(s.count for s in change_set.streams_added),
                sum(s.count for s in change_set.streams_removed)
            )
        else:
            logger.debug("[M3U-CHANGE] No changes detected for account %s", m3u_account_id)

        return change_set

    def persist_changes(self, change_set: M3UChangeSet, *, commit: bool = True) -> List[M3UChangeLog]:
        """
        Persist detected changes to the database.

        Args:
            change_set: The detected changes to persist
            commit: False flushes instead, leaving the caller to commit.

        Returns:
            List of created M3UChangeLog entries
        """
        if not change_set.has_changes:
            return []

        logs = []

        # Persist group additions
        for group in change_set.groups_added:
            log = M3UChangeLog(
                m3u_account_id=change_set.m3u_account_id,
                change_time=change_set.change_time,
                change_type="group_added",
                group_name=group.group_name,
                count=group.stream_count,
                enabled=group.enabled,
                snapshot_id=change_set.current_snapshot_id,
            )
            self.db.add(log)
            logs.append(log)

        # Persist group removals
        for group in change_set.groups_removed:
            log = M3UChangeLog(
                m3u_account_id=change_set.m3u_account_id,
                change_time=change_set.change_time,
                change_type="group_removed",
                group_name=group.group_name,
                count=group.stream_count,
                enabled=group.enabled,
                snapshot_id=change_set.current_snapshot_id,
            )
            self.db.add(log)
            logs.append(log)

        # Persist stream additions
        for stream_change in change_set.streams_added:
            log = M3UChangeLog(
                m3u_account_id=change_set.m3u_account_id,
                change_time=change_set.change_time,
                change_type="streams_added",
                group_name=stream_change.group_name,
                count=stream_change.count,
                enabled=stream_change.enabled,
                snapshot_id=change_set.current_snapshot_id,
            )
            log.set_stream_names(stream_change.stream_names)
            self.db.add(log)
            logs.append(log)

        # Persist stream removals
        for stream_change in change_set.streams_removed:
            log = M3UChangeLog(
                m3u_account_id=change_set.m3u_account_id,
                change_time=change_set.change_time,
                change_type="streams_removed",
                group_name=stream_change.group_name,
                count=stream_change.count,
                enabled=stream_change.enabled,
                snapshot_id=change_set.current_snapshot_id,
            )
            log.set_stream_names(stream_change.stream_names)
            self.db.add(log)
            logs.append(log)

        if commit:
            self.db.commit()
        else:
            self.db.flush()

        logger.info("[M3U-CHANGE] Persisted %s change log entries for account %s", len(logs), change_set.m3u_account_id)

        return logs

    def get_changes_since(
        self,
        since: datetime,
        m3u_account_id: Optional[int] = None,
        *,
        apply_view_exclusions: bool = False,
    ) -> List[M3UChangeLog]:
        """
        Get all change logs since a given time.

        Args:
            since: Get changes after this time
            m3u_account_id: Optional filter by M3U account

        Returns:
            List of M3UChangeLog entries
        """
        query = self.db.query(M3UChangeLog).filter(M3UChangeLog.change_time >= since)
        if apply_view_exclusions:
            from m3u_change_exclusions import visible_changes
            query = visible_changes(query)

        if m3u_account_id is not None:
            query = query.filter(M3UChangeLog.m3u_account_id == m3u_account_id)

        return query.order_by(M3UChangeLog.change_time.desc()).all()

    def get_change_summary(
        self,
        since: datetime,
        m3u_account_id: Optional[int] = None,
        *,
        apply_view_exclusions: bool = False,
    ) -> Dict:
        """
        Get aggregated summary of changes since a given time.

        Args:
            since: Get changes after this time
            m3u_account_id: Optional filter by M3U account

        Returns:
            Summary dict with counts by type
        """
        changes = (
            self.get_changes_since(since, m3u_account_id, apply_view_exclusions=True)
            if apply_view_exclusions else self.get_changes_since(since, m3u_account_id)
        )

        summary = {
            "total_changes": len(changes),
            "groups_added": 0,
            "groups_removed": 0,
            "streams_added": 0,
            "streams_removed": 0,
            "accounts_affected": set(),
            "since": since.isoformat() + "Z",
        }

        for change in changes:
            summary["accounts_affected"].add(change.m3u_account_id)
            if change.change_type == "group_added":
                summary["groups_added"] += 1
            elif change.change_type == "group_removed":
                summary["groups_removed"] += 1
            elif change.change_type == "streams_added":
                summary["streams_added"] += change.count
            elif change.change_type == "streams_removed":
                summary["streams_removed"] += change.count

        summary["accounts_affected"] = list(summary["accounts_affected"])

        return summary
