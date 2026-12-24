"""A lost change baseline is re-established quietly; a new provider's first
listing is still logged as added (bead enhancedchannelmanager-eq3sx).

With no previous snapshot the detector used to log every group and stream as
added. That is right for a provider ECM has never captured, and wrong for one
whose baseline was lost (the pre-0.18.2-0253 cleanup deleted a provider's only
snapshot): its next change flooded M3U Changes and the digest.

``m3u_account_baselines`` is the durable evidence that ECM has stored a
baseline for an account. Retention never prunes it. An account with that row,
or with change-log rows, and no snapshot has lost its baseline.
"""
from datetime import datetime, timedelta

from m3u_change_detector import M3UChangeDetector
from models import M3UAccountBaseline, M3UChangeLog, M3USnapshot

GROUPS = [
    {"name": "Sports", "stream_count": 3, "enabled": True},
    {"name": "Movies", "stream_count": 2, "enabled": False},
]
NAMES = {"Sports": ["S1", "S2", "S3"]}


def _detect(session, account_id=7, groups=GROUPS, total=5, name="Alpha TV"):
    return M3UChangeDetector(session).detect_changes(
        m3u_account_id=account_id,
        current_groups=groups,
        current_total_streams=total,
        stream_names_by_group=NAMES,
        account_name=name,
    )


class TestBrandNewProvider:
    def test_first_listing_is_logged_as_added(self, test_session):
        change_set = _detect(test_session)

        assert [g.group_name for g in change_set.groups_added] == ["Sports", "Movies"]
        assert [s.group_name for s in change_set.streams_added] == ["Sports", "Movies"]
        assert change_set.baseline_reestablished is False

    def test_first_capture_records_the_baseline_marker_with_the_name(self, test_session):
        _detect(test_session)

        marker = test_session.get(M3UAccountBaseline, 7)
        assert marker.account_name == "Alpha TV"
        assert marker.first_captured_at is not None

    def test_another_accounts_marker_is_not_evidence(self, test_session):
        test_session.add(M3UAccountBaseline(
            m3u_account_id=8, first_captured_at=datetime.utcnow(), account_name="Other",
        ))
        test_session.commit()

        change_set = _detect(test_session, account_id=7)

        assert len(change_set.groups_added) == 2


class TestLostBaseline:
    def test_marker_without_snapshot_logs_nothing_as_added(self, test_session):
        test_session.add(M3UAccountBaseline(
            m3u_account_id=7,
            first_captured_at=datetime.utcnow() - timedelta(days=200),
            account_name="Alpha TV",
        ))
        test_session.commit()

        change_set = _detect(test_session)

        assert change_set.baseline_reestablished is True
        assert change_set.groups_added == []
        assert change_set.streams_added == []
        assert change_set.has_changes is False
        assert M3UChangeDetector(test_session).persist_changes(change_set) == []
        assert test_session.query(M3UChangeLog).count() == 0

    def test_change_rows_without_snapshot_or_marker_count_as_lost(self, test_session):
        """Change rows outlive a deleted snapshot (ON DELETE SET NULL)."""
        test_session.add(M3UChangeLog(
            m3u_account_id=7,
            change_time=datetime.utcnow() - timedelta(days=40),
            change_type="group_added",
            group_name="Sports",
            count=3,
        ))
        test_session.commit()

        change_set = _detect(test_session)

        assert change_set.baseline_reestablished is True
        assert change_set.groups_added == []

    def test_the_listing_is_stored_as_the_new_baseline(self, test_session):
        test_session.add(M3UAccountBaseline(
            m3u_account_id=7, first_captured_at=datetime.utcnow(), account_name="Alpha TV",
        ))
        test_session.commit()

        reestablished = _detect(test_session)
        grown = _detect(
            test_session,
            groups=GROUPS + [{"name": "News", "stream_count": 1, "enabled": True}],
            total=6,
        )

        snapshot = test_session.get(M3USnapshot, reestablished.current_snapshot_id)
        assert snapshot.m3u_account_id == 7
        assert grown.previous_snapshot_id == reestablished.current_snapshot_id
        assert [g.group_name for g in grown.groups_added] == ["News"]


class TestMarkerUpkeep:
    def test_later_capture_keeps_first_captured_at_and_updates_the_name(self, test_session):
        first_seen = datetime.utcnow() - timedelta(days=90)
        test_session.add(M3UAccountBaseline(
            m3u_account_id=7, first_captured_at=first_seen, account_name="Old Name",
        ))
        test_session.commit()

        _detect(test_session, name="New Name")

        marker = test_session.get(M3UAccountBaseline, 7)
        assert marker.first_captured_at == first_seen
        assert marker.account_name == "New Name"

    def test_capture_without_a_name_keeps_the_recorded_name(self, test_session):
        _detect(test_session, name="Alpha TV")
        _detect(test_session, name=None)

        assert test_session.get(M3UAccountBaseline, 7).account_name == "Alpha TV"

    def test_uncommitted_capture_leaves_the_marker_to_the_callers_commit(self, test_session):
        M3UChangeDetector(test_session).detect_changes(
            m3u_account_id=7, current_groups=GROUPS, current_total_streams=5,
            account_name="Alpha TV", commit=False,
        )
        test_session.rollback()

        assert test_session.get(M3UAccountBaseline, 7) is None
        assert test_session.query(M3USnapshot).count() == 0
