"""M3U digest include scoping (GH #1069, bead enhancedchannelmanager-w17a3).

The digest gains ``include_group_patterns`` / ``include_stream_patterns``.
With no include pattern set the digest behaves exactly as before. With any
include pattern set, a change is reported only when it matches an include
rule: its group matches a group include pattern, or (for streams added /
removed) some of its stream names match a stream include pattern, in which
case only the matching names are kept. Exclude patterns then apply on top,
so an exclusion always wins.

These tests drive the REAL production filters (``apply_include_filters``
then ``apply_exclude_filters``, the order ``M3UDigestTask`` runs them in).
"""
import logging
import time

from models import M3UChangeLog, M3UDigestSettings
from tests._safe_regex_spy import HANG_GUARD_SECONDS, recording_safe_regex


def _include(changes, groups, streams):
    from tasks.m3u_digest import apply_include_filters

    return apply_include_filters(changes, groups, streams)


def _scope(changes, include_groups=(), include_streams=(), exclude_groups=(), exclude_streams=()):
    from tasks.m3u_digest import apply_exclude_filters, apply_include_filters

    scoped = apply_include_filters(changes, list(include_groups), list(include_streams))
    return apply_exclude_filters(scoped, list(exclude_groups), list(exclude_streams))


def _change(session, change_type, group_name, names=None, count=None):
    row = M3UChangeLog(
        m3u_account_id=1,
        change_type=change_type,
        group_name=group_name,
        count=count or (len(names) if names else 1),
    )
    if names:
        row.set_stream_names(names)
    session.add(row)
    session.commit()
    return row


# ---------------------------------------------------------------------------
# Settings model
# ---------------------------------------------------------------------------

class TestIncludePatternSettings:
    def test_unset_include_patterns_read_as_empty_lists(self, test_session):
        settings = M3UDigestSettings(enabled=False, frequency="daily")
        test_session.add(settings)
        test_session.commit()

        assert settings.get_include_group_patterns() == []
        assert settings.get_include_stream_patterns() == []
        assert settings.to_dict()["include_group_patterns"] == []
        assert settings.to_dict()["include_stream_patterns"] == []

    def test_include_patterns_round_trip_through_the_row(self, test_session):
        settings = M3UDigestSettings(enabled=False, frequency="daily")
        settings.set_include_group_patterns([r"^Sports\b", "News"])
        settings.set_include_stream_patterns([r"ESPN\+"])
        test_session.add(settings)
        test_session.commit()

        fresh = test_session.get(M3UDigestSettings, settings.id)
        assert fresh.get_include_group_patterns() == [r"^Sports\b", "News"]
        assert fresh.get_include_stream_patterns() == [r"ESPN\+"]
        assert fresh.to_dict()["include_group_patterns"] == [r"^Sports\b", "News"]
        assert fresh.to_dict()["include_stream_patterns"] == [r"ESPN\+"]

    def test_clearing_include_patterns_stores_null(self, test_session):
        settings = M3UDigestSettings(enabled=False, frequency="daily")
        settings.set_include_group_patterns(["x"])
        settings.set_include_stream_patterns(["y"])
        settings.set_include_group_patterns([])
        settings.set_include_stream_patterns([])

        assert settings.include_group_patterns is None
        assert settings.include_stream_patterns is None

    def test_corrupt_stored_value_reads_as_empty(self, test_session):
        settings = M3UDigestSettings(enabled=False, frequency="daily")
        settings.include_group_patterns = "not json"
        settings.include_stream_patterns = "{broken"

        assert settings.get_include_group_patterns() == []
        assert settings.get_include_stream_patterns() == []


# ---------------------------------------------------------------------------
# Include semantics
# ---------------------------------------------------------------------------

class TestIncludeFilter:
    def test_no_include_patterns_returns_changes_unchanged(self, test_session):
        changes = [
            _change(test_session, "group_added", "Sports"),
            _change(test_session, "streams_added", "News", ["BBC One"]),
        ]
        assert _include(changes, [], []) is changes

    def test_group_include_keeps_only_matching_groups(self, test_session):
        sports = _change(test_session, "group_added", "Sports HD")
        news = _change(test_session, "group_removed", "News")
        stream_change = _change(test_session, "streams_added", "Sports Extra", ["A", "B"])

        result = _include([sports, news, stream_change], [r"^sports"], [])

        assert [c.group_name for c in result] == ["Sports HD", "Sports Extra"]
        # A group match keeps every stream name in that change.
        assert result[1].get_stream_names() == ["A", "B"]
        assert result[1].count == 2

    def test_group_include_is_case_insensitive(self, test_session):
        change = _change(test_session, "group_added", "SPORTS")
        assert len(_include([change], ["sports"], [])) == 1

    def test_change_without_a_group_is_out_of_group_scope(self, test_session):
        change = _change(test_session, "group_added", None)
        assert _include([change], [".*"], []) == []

    def test_stream_include_keeps_only_matching_stream_names(self, test_session):
        change = _change(test_session, "streams_added", "News", ["ESPN HD", "CNN", "ESPN 2"])

        [kept] = _include([change], [], ["espn"])

        assert kept.get_stream_names() == ["ESPN HD", "ESPN 2"]
        assert kept.count == 2
        assert kept.group_name == "News"

    def test_stream_include_drops_a_change_with_no_matching_names(self, test_session):
        change = _change(test_session, "streams_removed", "News", ["CNN", "BBC"])
        assert _include([change], [], ["ESPN"]) == []

    def test_stream_include_keeps_the_original_row_when_every_name_matches(self, test_session):
        change = _change(test_session, "streams_added", "News", ["ESPN HD", "ESPN 2"])
        [kept] = _include([change], [], ["ESPN"])
        assert kept is change

    def test_stream_only_include_drops_group_level_changes(self, test_session):
        """Group added/removed carry no stream names, so a stream rule never matches them."""
        group_change = _change(test_session, "group_added", "ESPN Plus")
        assert _include([group_change], [], ["ESPN"]) == []

    def test_group_and_stream_include_rules_are_a_union(self, test_session):
        in_group = _change(test_session, "streams_added", "Sports", ["Golf", "Tennis"])
        by_name = _change(test_session, "streams_added", "News", ["ESPN News", "CNN"])
        neither = _change(test_session, "streams_added", "Movies", ["Film"])
        group_level = _change(test_session, "group_removed", "Sports Archive")

        result = _include([in_group, by_name, neither, group_level], ["^Sports"], ["ESPN"])

        assert [(c.group_name, c.get_stream_names()) for c in result] == [
            ("Sports", ["Golf", "Tennis"]),
            ("News", ["ESPN News"]),
            ("Sports Archive", []),
        ]

    def test_input_list_is_not_mutated(self, test_session):
        changes = [
            _change(test_session, "group_added", "Sports"),
            _change(test_session, "group_added", "News"),
        ]
        _include(changes, ["Sports"], [])
        assert [c.group_name for c in changes] == ["Sports", "News"]

    def test_negative_lookahead_is_a_usable_include_pattern(self, test_session):
        """The issue reported lookahead as unusable; the regex engine accepts it."""
        keep = _change(test_session, "group_added", "Sports")
        drop = _change(test_session, "group_added", "Sports PPV")
        result = _include([keep, drop], [r"^Sports(?!.*PPV)"], [])
        assert [c.group_name for c in result] == ["Sports"]


# ---------------------------------------------------------------------------
# Precedence: include first, exclude wins
# ---------------------------------------------------------------------------

class TestIncludeThenExclude:
    def test_without_include_patterns_exclusions_behave_as_before(self, test_session):
        keep = _change(test_session, "group_added", "News")
        drop = _change(test_session, "group_added", "PPV Events")
        result = _scope([keep, drop], exclude_groups=["PPV"])
        assert [c.group_name for c in result] == ["News"]

    def test_group_exclusion_wins_over_group_inclusion(self, test_session):
        keep = _change(test_session, "group_added", "Sports HD")
        drop = _change(test_session, "group_added", "Sports PPV")
        result = _scope([keep, drop], include_groups=["^Sports"], exclude_groups=["PPV"])
        assert [c.group_name for c in result] == ["Sports HD"]

    def test_stream_exclusion_wins_over_stream_inclusion(self, test_session):
        change = _change(test_session, "streams_added", "News", ["ESPN HD", "ESPN PPV 1", "CNN"])

        [kept] = _scope([change], include_streams=["ESPN"], exclude_streams=["PPV"])

        assert kept.get_stream_names() == ["ESPN HD"]
        assert kept.count == 1

    def test_stream_exclusion_applies_inside_an_included_group(self, test_session):
        change = _change(test_session, "streams_added", "Sports", ["Golf", "PPV Fight"])
        [kept] = _scope([change], include_groups=["Sports"], exclude_streams=["PPV"])
        assert kept.get_stream_names() == ["Golf"]

    def test_change_whose_included_names_are_all_excluded_is_dropped(self, test_session):
        change = _change(test_session, "streams_added", "News", ["ESPN PPV", "CNN"])
        assert _scope([change], include_streams=["ESPN"], exclude_streams=["PPV"]) == []


# ---------------------------------------------------------------------------
# Safety bounds: same safe_regex contract as the exclude filter
# ---------------------------------------------------------------------------

class TestIncludeSafety:
    REAL_REDOS_PATTERN = r"(a|aa)+b"
    # Bead eskiw: the timeout firing is counted (tests/_safe_regex_spy.py)
    # rather than inferred from a 500 ms wall-clock budget, which a loaded
    # runner can exceed. The hang guard is catastrophic only.

    def test_redos_group_include_times_out_as_not_matched(self, test_session, caplog):
        evil = _change(test_session, "group_added", "a" * 30 + "!")
        sports = _change(test_session, "group_added", "Sports")

        with caplog.at_level(logging.WARNING, logger="safe_regex"), recording_safe_regex() as record:
            start = time.monotonic()
            result = _include([evil, sports], [self.REAL_REDOS_PATTERN, "Sports"], [])
            elapsed = time.monotonic() - start

        assert [c.group_name for c in result] == ["Sports"]
        assert record.timeouts, record
        assert elapsed < HANG_GUARD_SECONDS
        assert any("[SAFE_REGEX]" in rec.getMessage() for rec in caplog.records)

    def test_redos_stream_include_times_out_as_not_matched(self, test_session, caplog):
        change = _change(test_session, "streams_added", "News", ["a" * 30 + "!", "ESPN"])

        with caplog.at_level(logging.WARNING, logger="safe_regex"), recording_safe_regex() as record:
            start = time.monotonic()
            [kept] = _include([change], [], [self.REAL_REDOS_PATTERN, "ESPN"])
            elapsed = time.monotonic() - start

        assert kept.get_stream_names() == ["ESPN"]
        assert record.timeouts, record
        assert elapsed < HANG_GUARD_SECONDS

    def test_invalid_or_oversize_stored_pattern_matches_nothing_but_keeps_scope_on(self, test_session):
        """A stored pattern that no longer compiles matches nothing; it never widens the digest."""
        change = _change(test_session, "group_added", "Sports")
        assert _include([change], ["[unclosed", "a" * 501], []) == []

    def test_include_filter_compiles_and_searches_through_safe_regex(self, test_session, monkeypatch):
        import safe_regex

        calls = {"compile": 0, "search": 0}
        real_compile, real_search = safe_regex.compile, safe_regex.search

        def counting_compile(*args, **kwargs):
            calls["compile"] += 1
            return real_compile(*args, **kwargs)

        def counting_search(*args, **kwargs):
            calls["search"] += 1
            return real_search(*args, **kwargs)

        monkeypatch.setattr(safe_regex, "compile", counting_compile)
        monkeypatch.setattr(safe_regex, "search", counting_search)
        change = _change(test_session, "streams_added", "News", ["ESPN"])

        _include([change], ["Sports"], ["ESPN"])

        assert calls["compile"] == 2
        assert calls["search"] >= 2
