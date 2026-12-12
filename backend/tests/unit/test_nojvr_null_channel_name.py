"""Channel Pipeline with a channel (or group) Dispatcharr returns without a name.

Dispatcharr can return a channel whose ``name`` is null or blank. The executor
and evaluator built their lookup indices with ``c["name"].lower()``, so one
such channel raised ``AttributeError`` while the run was being set up and
failed every rule (enhancedchannelmanager-nojvr). A channel with no usable name
matches no name lookup; text an operator reads describes it in words
(``operator_names``), never as ``None`` or by its ID number.
"""
import asyncio
from unittest.mock import MagicMock

from channel_pipeline_evaluator import ConditionEvaluator, StreamContext
from channel_pipeline_executor import ActionExecutor, ExecutionContext


def _channels():
    return [
        {"id": 1, "name": None, "channel_group_id": 10, "streams": [],
         "tvg_id": "nameless.tv", "auto_created": True},
        {"id": 2, "name": "   ", "channel_group_id": 10, "streams": [],
         "auto_created": True},
        {"id": 3, "name": "ESPN", "channel_group_id": 10, "streams": [],
         "auto_created": True},
        {"id": 4, "channel_group_id": 10, "streams": [], "auto_created": True},
    ]


def _groups():
    return [{"id": 10, "name": "Sports"}, {"id": 11, "name": None}]


def _normalization_engine():
    engine = MagicMock()
    engine.normalize.side_effect = lambda name: MagicMock(normalized=name.lower())
    engine.extract_core_name.side_effect = lambda name: name
    engine.extract_call_sign.side_effect = lambda name: None
    return engine


def _run(coro):
    # Not asyncio.run(): it closes and unsets the main-thread event loop,
    # which breaks later tests that call asyncio.get_event_loop().
    return asyncio.get_event_loop().run_until_complete(coro)


def _stream():
    return StreamContext(stream_id=99, stream_name="ESPN HD")


class TestExecutorWithNamelessChannel:
    def _executor(self, normalization_engine=None):
        return ActionExecutor(
            MagicMock(), existing_channels=_channels(),
            existing_groups=_groups(),
            normalization_engine=normalization_engine)

    def test_constructs_and_finds_named_channel(self):
        executor = self._executor()
        found = executor._find_channel_by_name("espn", block_manual=False)
        assert found is not None and found["id"] == 3

    def test_constructs_with_normalization_engine(self):
        executor = self._executor(_normalization_engine())
        found = executor._find_channel_by_name("ESPN", block_manual=False)
        assert found is not None and found["id"] == 3

    def test_nameless_channel_matches_no_name_lookup(self):
        executor = self._executor(_normalization_engine())
        for name in ("", "   ", "none", "None"):
            assert executor._find_channel_by_name(
                name, block_manual=False) is None

    def test_group_lookup_skips_nameless_group(self):
        executor = self._executor()
        assert executor._find_group_by_name("sports")["id"] == 10
        assert executor._find_group_by_name("none") is None

    def test_regex_lookup_skips_nameless_channel(self):
        executor = self._executor()
        found = executor._find_channel_by_regex("^ESP")
        assert found is not None and found["id"] == 3

    def test_epg_match_on_nameless_channel_does_not_crash(self):
        executor = self._executor()
        entries = [{"tvg_id": "other.tv", "name": "Other"},
                   {"tvg_id": "more.tv", "name": "More"}]
        assert executor._match_epg_data(_channels()[0], entries) is None

    def test_merge_into_nameless_channel_describes_it_in_words(self):
        executor = self._executor()
        channel = executor._find_channel_by_tvg_id("nameless.tv")
        assert channel["id"] == 1
        result = _run(executor._add_stream_to_channel(
            channel, _stream(), ExecutionContext(dry_run=True)))
        assert result.success
        assert "channel with no name" in result.description
        assert "None" not in result.description
        assert "1" not in result.description.replace("(stream 1)", "")

    def test_update_of_nameless_channel_describes_it_in_words(self):
        executor = self._executor()
        result = _run(executor._update_channel(
            _channels()[0], _stream(), ExecutionContext(dry_run=True), {}))
        assert result.description == "Would update channel with no name"


class TestEvaluatorWithNamelessChannel:
    def _evaluator(self, normalization_engine=None):
        return ConditionEvaluator(
            _channels(), _groups(), normalization_engine=normalization_engine)

    def test_constructs_and_finds_named_channel(self):
        evaluator = self._evaluator(_normalization_engine())
        result = evaluator._evaluate_channel_exists_name(
            "ESPN", "channel_exists_name")
        assert result.matched

    def test_nameless_channel_matches_no_name(self):
        evaluator = self._evaluator()
        for name in ("none", "   "):
            result = evaluator._evaluate_channel_exists_name(
                name, "channel_exists_name")
            assert not result.matched

    def test_regex_skips_nameless_channel(self):
        evaluator = self._evaluator()
        result = evaluator._evaluate_channel_exists_regex(
            "^ESP", False, "channel_exists_regex")
        assert result.matched
        assert "ESPN" in result.details


class TestJournalTextForNamelessChannel:
    def _executor(self):
        return ActionExecutor(
            MagicMock(), existing_channels=_channels(),
            existing_groups=_groups(), execution_id=7)

    def test_merge_journal_describes_nameless_channel_in_words(self):
        executor = self._executor()
        executor._journal_merge(1, None, 99, [], [99], stream_name="ESPN HD")
        entry = executor._journal_buffer[-1]
        assert entry["description"] == (
            "Merged stream 'ESPN HD' into channel with no name")

    def test_manual_adoption_journal_describes_nameless_channel_in_words(self):
        executor = self._executor()
        executor._journal_manual_channel_adoption(
            _channels()[0], _stream(), "merge_streams")
        entry = executor._journal_buffer[-1]
        assert "MANUAL channel with no name as merge target" in entry["description"]
        assert "None" not in entry["description"]
