"""Journal-driven surgical un-merge for fuzzy merges (jnzst Q4).

The surgical un-merge removes ONLY the stream IDs a run added (from the journal
before/after lists) and preserves streams a concurrent edit added afterward —
unlike the snapshot restore, which clobbers concurrent edits. Falls back to the
snapshot restore when journal data is missing.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from channel_pipeline_engine import ChannelPipelineEngine


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _route_rollback_queries(mock_session, mock_execution):
    """Route the uc51o.5 ChannelPipelineSnapshot-existence probe to None so these
    LEGACY (no-snapshot) rollback tests stay on the entity-rollback /
    surgical-unmerge path.

    NOTE: "snapshot restore" in these test names refers to the legacy
    ``_rollback_modified_entity`` modified-entity fallback, NOT the ADR-010
    ChannelPipelineSnapshot table. ``rollback_execution`` now first probes the
    ChannelPipelineSnapshot table; a flat ``mock_session.query.return_value``
    returns the same chain for every query, which would make that probe see the
    execution mock and divert to the FULL restore. These runs have no
    ChannelPipelineSnapshot, so route that probe to None.
    """
    from models import ChannelPipelineSnapshot

    exec_chain = MagicMock()
    exec_chain.filter.return_value.first.return_value = mock_execution
    none_chain = MagicMock()
    none_chain.filter.return_value.first.return_value = None

    def _is_snapshot_arg(a):
        return a is ChannelPipelineSnapshot or getattr(a, "class_", None) is ChannelPipelineSnapshot

    def _query(*args, **kwargs):
        if any(_is_snapshot_arg(a) for a in args):
            return none_chain
        return exec_chain

    mock_session.query.side_effect = _query


class TestAddedStreamIds:
    def test_after_minus_before(self):
        added = ChannelPipelineEngine._added_stream_ids(
            {"stream_ids": [10]}, {"stream_ids": [10, 11]}
        )
        assert added == [11]

    def test_empty_when_malformed(self):
        assert ChannelPipelineEngine._added_stream_ids(None, None) == []
        assert ChannelPipelineEngine._added_stream_ids({}, {}) == []

    # Bead wbqlf follow-up (confirmation review): prepare/commit runs journal
    # one row per attached stream, after = {"stream_id": n}
    # (services/pipeline_write_plan.journal_entries_for_plan).
    def test_single_stream_shape(self):
        assert ChannelPipelineEngine._added_stream_ids(
            {"stream_ids": [10]}, {"stream_id": 11}
        ) == [11]

    def test_single_stream_already_present_adds_nothing(self):
        assert ChannelPipelineEngine._added_stream_ids(
            {"stream_ids": [10, 11]}, {"stream_id": 11}
        ) == []

    def test_single_stream_shape_rejects_non_int(self):
        assert ChannelPipelineEngine._added_stream_ids({"stream_ids": []}, {"stream_id": "11"}) == []
        assert ChannelPipelineEngine._added_stream_ids({"stream_ids": []}, {"stream_id": True}) == []


class TestSurgicalUnmerge:
    def setup_method(self):
        self.client = MagicMock()
        self.client.delete_channel = AsyncMock()
        self.client.delete_channel_group = AsyncMock()
        self.client.update_channel = AsyncMock()
        self.engine = ChannelPipelineEngine(self.client)

    @patch("channel_pipeline_engine.journal.get_entries")
    @patch("channel_pipeline_engine.get_session")
    def test_removes_only_added_streams_and_preserves_later_add(
        self, mock_get_session, mock_get_entries
    ):
        """Pre-run channel had [10]; the run merged 11. AFTER the merge an
        operator added 12 concurrently. Rollback must remove ONLY 11 and keep
        both 10 (original) and 12 (concurrent edit)."""
        mock_session = MagicMock()
        mock_get_session.return_value = mock_session

        mock_execution = MagicMock()
        mock_execution.status = "completed"
        mock_execution.mode = "execute"
        mock_execution.get_created_entities.return_value = []
        # Snapshot-restore would clobber 12 back to [10]; surgical must not.
        mock_execution.get_modified_entities.return_value = [
            {"type": "channel", "id": 3, "name": "WBAY",
             "previous": {"streams": [10]}},
        ]
        _route_rollback_queries(mock_session, mock_execution)

        # Journal records the merge: before [10], after [10, 11].
        mock_get_entries.return_value = {
            "results": [
                {"entity_id": 3, "action_type": "merge_stream",
                 "before_value": {"stream_ids": [10]},
                 "after_value": {"stream_ids": [10, 11],
                                 "match": {"score": 0.95}}},
            ],
        }
        # CURRENT live state includes the concurrently-added 12.
        self.client.get_channel = AsyncMock(
            return_value={"id": 3, "streams": [10, 11, 12]}
        )

        result = _run(self.engine.rollback_execution(7))

        assert result["success"] is True
        # Removed ONLY 11; kept 10 (original) and 12 (concurrent edit).
        self.client.update_channel.assert_called_once_with(3, {"streams": [10, 12]})
        assert mock_execution.status == "rolled_back"

    @patch("channel_pipeline_engine.journal.get_entries")
    @patch("channel_pipeline_engine.get_session")
    def test_falls_back_to_snapshot_when_no_journal_entries(
        self, mock_get_session, mock_get_entries
    ):
        """No merge journal entries for the batch → snapshot restore runs."""
        mock_session = MagicMock()
        mock_get_session.return_value = mock_session

        mock_execution = MagicMock()
        mock_execution.status = "completed"
        mock_execution.mode = "execute"
        mock_execution.get_created_entities.return_value = []
        mock_execution.get_modified_entities.return_value = [
            {"type": "channel", "id": 3, "name": "ESPN",
             "previous": {"streams": [10]}},
        ]
        _route_rollback_queries(mock_session, mock_execution)

        mock_get_entries.return_value = {"results": []}  # no journal entries

        result = _run(self.engine.rollback_execution(8))

        assert result["success"] is True
        # Snapshot restore path: full pre-run list restored.
        self.client.update_channel.assert_called_once_with(3, {"streams": [10]})

    @patch("channel_pipeline_engine.journal.get_entries")
    @patch("channel_pipeline_engine.get_session")
    def test_surgical_skips_snapshot_restore(
        self, mock_get_session, mock_get_entries
    ):
        """When journal entries exist, the snapshot restore is SKIPPED — only
        the surgical update runs (one update_channel call, not two)."""
        mock_session = MagicMock()
        mock_get_session.return_value = mock_session

        mock_execution = MagicMock()
        mock_execution.status = "completed"
        mock_execution.mode = "execute"
        mock_execution.get_created_entities.return_value = []
        mock_execution.get_modified_entities.return_value = [
            {"type": "channel", "id": 3, "name": "WBAY",
             "previous": {"streams": [10]}},
        ]
        _route_rollback_queries(mock_session, mock_execution)
        mock_get_entries.return_value = {
            "results": [
                {"entity_id": 3, "action_type": "merge_stream",
                 "before_value": {"stream_ids": [10]},
                 "after_value": {"stream_ids": [10, 11]}},
            ],
        }
        self.client.get_channel = AsyncMock(return_value={"id": 3, "streams": [10, 11]})

        _run(self.engine.rollback_execution(9))

        # Exactly one update (the surgical one) — snapshot restore did not run.
        self.client.update_channel.assert_called_once_with(3, {"streams": [10]})


def _planned_merge_rows(execution_id, channel_id, before_streams, after_streams):
    """merge_stream rows exactly as a prepare/commit run journals them."""
    from services.pipeline_write_plan import (
        PipelineWritePlan, PlannedWrite, journal_entries_for_plan,
    )

    plan = PipelineWritePlan(
        writes=[PlannedWrite("update_channel", [channel_id, {"streams": after_streams}], {})],
        channel_preconditions={str(channel_id): {
            "id": channel_id, "name": f"ch-{channel_id}", "streams": before_streams,
        }},
    )
    return [
        row for row in journal_entries_for_plan(plan, {}, execution_id)
        if row["action_type"] == "merge_stream"
    ]


class TestPlannedRunUnmerge:
    """Confirmation review on bead wbqlf (pre-existing): a prepare/commit run
    journals each attach as after = {"stream_id": n}. The unmerge read only
    after["stream_ids"], removed nothing, and still marked the run
    rolled_back."""

    def setup_method(self):
        self.client = MagicMock()
        self.client.delete_channel = AsyncMock()
        self.client.update_channel = AsyncMock()
        self.engine = ChannelPipelineEngine(self.client)

    def _rollback(self, mock_get_session, mock_get_entries, modified, rows):
        mock_session = MagicMock()
        mock_get_session.return_value = mock_session
        mock_execution = MagicMock()
        mock_execution.status = "completed"
        mock_execution.mode = "execute"
        mock_execution.get_created_entities.return_value = []
        mock_execution.get_modified_entities.return_value = modified
        mock_execution.get_event_sync_summary.return_value = []
        _route_rollback_queries(mock_session, mock_execution)
        mock_get_entries.return_value = {"results": rows, "count": len(rows)}
        return _run(self.engine.rollback_execution(7))

    @patch("channel_pipeline_engine.journal.get_entries")
    @patch("channel_pipeline_engine.get_session")
    def test_rollback_removes_both_streams_a_planned_run_merged(
        self, mock_get_session, mock_get_entries,
    ):
        rows = _planned_merge_rows(7, 3, [10], [10, 11, 12])
        assert [r["after_value"] for r in rows] == [{"stream_id": 11}, {"stream_id": 12}]
        self.client.get_channel = AsyncMock(return_value={"id": 3, "streams": [10, 11, 12]})

        result = self._rollback(mock_get_session, mock_get_entries, [
            {"type": "channel", "id": 3, "name": "ch-3", "previous": {"streams": [10]}},
        ], rows)

        assert result["success"] is True
        self.client.update_channel.assert_awaited_once_with(3, {"streams": [10]})
        assert result["entities_restored"] == 1

    @patch("channel_pipeline_engine.journal.get_entries")
    @patch("channel_pipeline_engine.get_session")
    def test_a_mixed_run_undoes_list_shape_and_single_shape_rows(
        self, mock_get_session, mock_get_entries,
    ):
        rows = _planned_merge_rows(7, 3, [10], [10, 11]) + [{
            "entity_id": 4, "action_type": "merge_stream",
            "before_value": {"stream_ids": [20]},
            "after_value": {"stream_ids": [20, 21], "match": {"score": 0.95}},
        }]
        live = {3: [10, 11, 13], 4: [20, 21]}
        self.client.get_channel = AsyncMock(side_effect=lambda cid: {"id": cid, "streams": live[cid]})

        result = self._rollback(mock_get_session, mock_get_entries, [
            {"type": "channel", "id": 3, "previous": {"streams": [10]}},
            {"type": "channel", "id": 4, "previous": {"streams": [20]}},
        ], rows)

        writes = sorted(c.args for c in self.client.update_channel.await_args_list)
        # 13 arrived after the run and is kept.
        assert writes == [(3, {"streams": [10, 13]}), (4, {"streams": [20]})]
        assert result["entities_restored"] == 2
