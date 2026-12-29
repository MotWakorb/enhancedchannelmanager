"""A Dispatcharr URL change keeps each M3U account's change history when the
account is the same one (bead enhancedchannelmanager-rcp3k).

Saving a new Dispatcharr URL used to delete every M3U snapshot, change-log row
and baseline marker, so each provider's next refresh logged its whole listing
as added. Most URL changes reach the same server (IP to hostname, a new port
or proxy), and Dispatcharr exposes no instance id to prove it.

Now the rows are kept and each baseline marker is flagged. On the account's
next capture the detector compares Dispatcharr's account name with the name
it recorded:

- same name: the same account; the listing is diffed against its snapshot;
- different name: a different account under a reused id; its old snapshots
  and change rows are removed and its listing is logged as a new provider's;
- a name missing on either side: unconfirmed; the listing is stored quietly
  as the new baseline and the old rows are kept.
"""
from datetime import datetime, timedelta

from m3u_change_detector import M3UChangeDetector
from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot, mark_dispatcharr_server_changed

GROUPS = [
    {"name": "Sports", "stream_count": 3, "enabled": True},
    {"name": "Movies", "stream_count": 2, "enabled": False},
]
NAMES = {"Sports": ["S1", "S2", "S3"]}
GROWN = GROUPS + [{"name": "News", "stream_count": 1, "enabled": True}]


def _detect(session, account_id=7, groups=GROUPS, total=5, name="Alpha TV"):
    change_set = M3UChangeDetector(session).detect_changes(
        m3u_account_id=account_id,
        current_groups=groups,
        current_total_streams=total,
        stream_names_by_group=NAMES,
        account_name=name,
    )
    M3UChangeDetector(session).persist_changes(change_set)
    return change_set


def _captured(session, account_id=7, name="Alpha TV"):
    """An account captured on the old server: snapshot, change rows, marker."""
    _detect(session, account_id=account_id, name=name)
    session.commit()


def _change_rows(session, account_id=7) -> int:
    return session.query(M3UChangeLog).filter(
        M3UChangeLog.m3u_account_id == account_id,
    ).count()


def _server_changed(session):
    flagged = mark_dispatcharr_server_changed(session)
    session.commit()
    return flagged


class TestMarkServerChanged:
    def test_keeps_snapshots_change_rows_and_markers_and_flags_markers(self, test_session):
        _captured(test_session)
        rows_before = _change_rows(test_session)

        assert _server_changed(test_session) == 1

        assert test_session.query(M3USnapshot).count() == 1
        assert _change_rows(test_session) == rows_before > 0
        marker = test_session.get(M3UAccountBaseline, 7)
        assert marker.server_changed_at is not None
        assert marker.account_name == "Alpha TV"

    def test_an_account_with_a_snapshot_and_no_marker_gets_a_flagged_marker(self, test_session):
        test_session.add(M3USnapshot(
            m3u_account_id=9, snapshot_time=datetime.utcnow() - timedelta(days=3),
            total_streams=1,
        ))
        test_session.commit()

        assert _server_changed(test_session) == 1

        marker = test_session.get(M3UAccountBaseline, 9)
        assert marker.server_changed_at is not None
        assert marker.account_name is None

    def test_nothing_captured_flags_nothing(self, test_session):
        assert _server_changed(test_session) == 0
        assert test_session.query(M3UAccountBaseline).count() == 0


class TestSameAccount:
    def test_the_listing_is_diffed_against_the_kept_snapshot(self, test_session):
        _captured(test_session)
        rows_before = _change_rows(test_session)
        _server_changed(test_session)

        change_set = _detect(test_session, groups=GROWN, total=6)

        assert [g.group_name for g in change_set.groups_added] == ["News"]
        assert change_set.groups_removed == []
        assert change_set.baseline_reestablished is False
        new_rows = test_session.query(M3UChangeLog).filter(
            M3UChangeLog.snapshot_id == change_set.current_snapshot_id,
        ).all()
        assert {r.group_name for r in new_rows} == {"News"}
        assert _change_rows(test_session) == rows_before + len(new_rows)

    def test_an_unchanged_listing_logs_nothing(self, test_session):
        _captured(test_session)
        _server_changed(test_session)

        change_set = _detect(test_session)

        assert change_set.has_changes is False
        assert change_set.baseline_reestablished is False

    def test_the_flag_is_cleared_and_first_captured_at_kept(self, test_session):
        _captured(test_session)
        first = test_session.get(M3UAccountBaseline, 7).first_captured_at
        _server_changed(test_session)

        _detect(test_session)
        test_session.commit()

        marker = test_session.get(M3UAccountBaseline, 7)
        assert marker.server_changed_at is None
        assert marker.first_captured_at == first

    def test_a_rename_after_the_check_is_an_ordinary_capture(self, test_session):
        _captured(test_session)
        _server_changed(test_session)
        _detect(test_session)
        test_session.commit()

        change_set = _detect(test_session, groups=GROWN, total=6, name="Alpha TV HD")

        assert [g.group_name for g in change_set.groups_added] == ["News"]
        assert test_session.query(M3USnapshot).count() == 3


class TestDifferentAccount:
    def test_old_rows_go_and_the_listing_is_logged_as_a_new_provider(self, test_session):
        _captured(test_session, name="Alpha TV")
        _captured(test_session, account_id=8, name="Other TV")
        _server_changed(test_session)

        change_set = _detect(test_session, name="Zeta Sports")
        test_session.commit()

        assert [g.group_name for g in change_set.groups_added] == ["Sports", "Movies"]
        assert change_set.previous_snapshot_id is None
        assert change_set.baseline_reestablished is False
        snapshots = test_session.query(M3USnapshot).filter(
            M3USnapshot.m3u_account_id == 7,
        ).all()
        assert [s.id for s in snapshots] == [change_set.current_snapshot_id]
        rows = test_session.query(M3UChangeLog).filter(
            M3UChangeLog.m3u_account_id == 7,
        ).all()
        assert {r.snapshot_id for r in rows} == {change_set.current_snapshot_id}
        # Account 8 has not been captured since the change: untouched.
        assert _change_rows(test_session, 8) > 0
        assert test_session.get(M3UAccountBaseline, 8).server_changed_at is not None

    def test_the_marker_restarts_with_the_new_name(self, test_session):
        _captured(test_session, name="Alpha TV")
        old_first = test_session.get(M3UAccountBaseline, 7).first_captured_at
        _server_changed(test_session)

        _detect(test_session, name="Zeta Sports")
        test_session.commit()

        marker = test_session.get(M3UAccountBaseline, 7)
        assert marker.account_name == "Zeta Sports"
        assert marker.server_changed_at is None
        assert marker.first_captured_at > old_first


class TestUnconfirmedAccount:
    def test_a_marker_without_a_name_stores_the_listing_quietly(self, test_session):
        _captured(test_session, name=None)
        rows_before = _change_rows(test_session)
        _server_changed(test_session)

        change_set = _detect(test_session, groups=GROWN, total=6, name="Alpha TV")
        test_session.commit()

        assert change_set.has_changes is False
        assert change_set.baseline_reestablished is True
        assert change_set.identity_unconfirmed is True
        assert _change_rows(test_session) == rows_before
        assert test_session.query(M3USnapshot).count() == 2
        assert test_session.get(M3UAccountBaseline, 7).server_changed_at is None

    def test_a_capture_without_a_name_stores_the_listing_quietly(self, test_session):
        _captured(test_session, name="Alpha TV")
        _server_changed(test_session)

        change_set = _detect(test_session, groups=GROWN, total=6, name=None)

        assert change_set.has_changes is False
        assert change_set.identity_unconfirmed is True

    def test_the_next_capture_diffs_against_the_quiet_baseline(self, test_session):
        _captured(test_session, name=None)
        _server_changed(test_session)
        quiet = _detect(test_session, name="Alpha TV")
        test_session.commit()

        change_set = _detect(test_session, groups=GROWN, total=6, name="Alpha TV")

        assert change_set.previous_snapshot_id == quiet.current_snapshot_id
        assert [g.group_name for g in change_set.groups_added] == ["News"]


class TestUnflaggedCapturesAreUnchanged:
    def test_a_rename_without_a_server_change_is_diffed(self, test_session):
        _captured(test_session, name="Alpha TV")

        change_set = _detect(test_session, groups=GROWN, total=6, name="Renamed TV")

        assert [g.group_name for g in change_set.groups_added] == ["News"]
        assert change_set.identity_unconfirmed is False
