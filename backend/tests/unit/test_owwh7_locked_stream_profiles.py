"""Locked stream profiles left by earlier ECM restores (bead enhancedchannelmanager-owwh7).

Before beads iu79c and shx57, DBAS restore and sync, the legacy YAML restore
and ``POST /api/stream-profiles`` could create a Dispatcharr stream profile with
``locked: true``. Dispatcharr refuses to edit or delete a locked profile
(``core/signals.py`` ``prevent_deletion_if_locked`` and ``core/api_views.py``
``LockedProfileViewSet.destroy`` in v0.35.1), so such a row stays forever.

These tests pin the detection: a profile is suspect when it is locked and is not
one of Dispatcharr's built-in profiles. The profile rows below are shaped like
Dispatcharr v0.35.1's ``StreamProfileSerializer`` (``id``, ``name``,
``command``, ``parameters``, ``is_active``, ``user_agent``, ``locked``), and the
five built-ins are the rows its own migrations seed locked (``core/migrations``
0006 ffmpeg/streamlink, 0007 Proxy/Redirect, 0019 VLC, 0030 renaming ffmpeg and
streamlink to FFmpeg and Streamlink). They are derived from the upstream source,
not recorded from a live instance.
"""
from __future__ import annotations

import pytest

from locked_stream_profiles import (
    BUILTIN_STREAM_PROFILE_NAMES,
    locked_stream_profile_report,
    suspect_locked_stream_profiles,
)


def _profile(pid, name, *, locked, command="ffmpeg"):
    return {
        "id": pid,
        "name": name,
        "command": command,
        "parameters": "",
        "is_active": True,
        "user_agent": 1,
        "locked": locked,
    }


# A fresh Dispatcharr 0.35.1 install: the five seeded locked built-ins.
SEEDED_V0351 = [
    _profile(1, "FFmpeg", locked=True),
    _profile(2, "Streamlink", locked=True, command="streamlink"),
    _profile(3, "Proxy", locked=True, command=""),
    _profile(4, "Redirect", locked=True, command=""),
    _profile(5, "VLC", locked=True, command="cvlc"),
]


class TestBuiltInSet:
    def test_matches_dispatcharr_seeded_locked_profiles(self):
        assert BUILTIN_STREAM_PROFILE_NAMES == frozenset(
            {"ffmpeg", "streamlink", "proxy", "redirect", "vlc"}
        )

    def test_fresh_install_has_no_suspects(self):
        assert suspect_locked_stream_profiles(SEEDED_V0351) == []

    def test_pre_rename_lowercase_built_ins_are_not_suspect(self):
        # Before migration 0030 the two seeded names were lower case.
        profiles = [
            _profile(1, "ffmpeg", locked=True),
            _profile(2, "streamlink", locked=True, command="streamlink"),
        ]
        assert suspect_locked_stream_profiles(profiles) == []


class TestDetection:
    def test_locked_custom_profile_is_suspect(self):
        profiles = SEEDED_V0351 + [_profile(9, "Sports Transcode", locked=True)]
        assert suspect_locked_stream_profiles(profiles) == [
            {"id": 9, "name": "Sports Transcode", "reason": "not_built_in"}
        ]

    def test_unlocked_custom_profile_is_not_suspect(self):
        profiles = SEEDED_V0351 + [_profile(9, "Sports Transcode", locked=False)]
        assert suspect_locked_stream_profiles(profiles) == []

    @pytest.mark.parametrize("locked", ["true", 1, None])
    def test_only_boolean_true_counts_as_locked(self, locked):
        profiles = [_profile(9, "Sports Transcode", locked=locked)]
        assert suspect_locked_stream_profiles(profiles) == []

    def test_second_locked_profile_named_like_a_built_in_is_suspect(self):
        # The legacy YAML restore skipped by exact name, so a pre-0030 backup's
        # locked "ffmpeg" landed beside the destination's "FFmpeg". The lowest
        # id is the seeded built-in; the later one is the copy.
        profiles = SEEDED_V0351 + [_profile(12, "ffmpeg", locked=True)]
        assert suspect_locked_stream_profiles(profiles) == [
            {"id": 12, "name": "ffmpeg", "reason": "duplicate_built_in_name"}
        ]

    def test_lowest_id_is_kept_whatever_the_list_order(self):
        profiles = [_profile(12, "Proxy", locked=True, command=""), _profile(3, "Proxy", locked=True, command="")]
        assert suspect_locked_stream_profiles(profiles) == [
            {"id": 12, "name": "Proxy", "reason": "duplicate_built_in_name"}
        ]

    def test_unlocked_profile_named_like_a_built_in_does_not_displace_it(self):
        profiles = [_profile(1, "FFmpeg", locked=False), _profile(7, "FFmpeg", locked=True)]
        assert suspect_locked_stream_profiles(profiles) == []

    def test_non_dict_rows_and_missing_list_are_ignored(self):
        assert suspect_locked_stream_profiles(None) == []
        assert suspect_locked_stream_profiles(["x", 3, None]) == []

    def test_suspects_are_ordered_by_id(self):
        profiles = [_profile(20, "B", locked=True), _profile(8, "A", locked=True)]
        assert [p["id"] for p in suspect_locked_stream_profiles(profiles)] == [8, 20]


class TestReport:
    def test_clean_report_has_no_message(self):
        report = locked_stream_profile_report(SEEDED_V0351)
        assert report["profiles"] == []
        assert report["message"] is None

    def test_basis_says_ecm_has_no_creation_record(self):
        report = locked_stream_profile_report(SEEDED_V0351)
        assert report["basis"] == "locked_not_built_in"

    def test_message_names_each_profile_and_the_refusal(self):
        profiles = SEEDED_V0351 + [
            _profile(9, "Sports Transcode", locked=True),
            _profile(12, "ffmpeg", locked=True),
        ]
        report = locked_stream_profile_report(profiles)
        message = report["message"]
        assert "'Sports Transcode' (id 9)" in message
        assert "'ffmpeg' (id 12" in message
        assert "refuses to edit or delete a locked" in message
        # The fallback basis is stated, not hidden.
        assert "no lasting record" in message
        # The fix lives in the user guide, never as SQL in the message.
        assert "Troubleshoot a Restore" in message
        for sql_word in ("UPDATE", "SET locked", "core_streamprofile"):
            assert sql_word not in message
        assert report["guide"].endswith(
            "backup-restore/troubleshoot-restore.md#a-stream-profile-is-locked-and-cannot-be-deleted"
        )

    def test_message_counts_singular_and_plural(self):
        one = locked_stream_profile_report([_profile(9, "A", locked=True)])["message"]
        two = locked_stream_profile_report(
            [_profile(9, "A", locked=True), _profile(10, "B", locked=True)]
        )["message"]
        assert one.startswith("Dispatcharr has 1 locked stream profile that is not")
        assert two.startswith("Dispatcharr has 2 locked stream profiles that are not")
