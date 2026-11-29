"""``journal_residue``: the accounting every journal call site now shares.

Bead ``enhancedchannelmanager-ftidn``. Pure-logic layer; the call sites are
exercised by ``test_ftidn_task_journal_residue.py``,
``test_ftidn_background_journal_residue.py`` and
``test_ftidn_router_journal_residue.py``.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import journal_residue as jr


@pytest.mark.parametrize(
    ("result", "expected"),
    [(None, False), (False, False), (True, True), (object(), True), (MagicMock(), True)],
)
def test_written_reads_both_return_contracts(result, expected):
    # log_entry returns None on failure; log_entries returns False.
    assert jr.written(result) is expected


def test_note_counts_by_kind_on_the_open_run_and_logs_identifiers(caplog):
    residue, token = jr.open_run()
    try:
        with caplog.at_level(logging.ERROR):
            assert jr.note(None, kind=jr.LIFECYCLE, context="task t start", log_tag="T") is False
            assert jr.note(False, kind=jr.MUTATION, context="smart_sort channel 3", log_tag="T") is False
            assert jr.note(object(), kind=jr.MUTATION, context="ok", log_tag="T") is True
    finally:
        jr.close_run(token)
    assert (residue.lifecycle, residue.mutation, residue.total) == (1, 1, 2)
    assert residue.mutation_contexts == ["smart_sort channel 3"]
    assert [r.getMessage() for r in caplog.records] == [
        "[T] Journal row not written (lifecycle): task t start",
        "[T] Journal row not written (mutation): smart_sort channel 3",
    ]
    assert jr.active_run() is None


def test_note_without_a_run_only_logs():
    assert jr.active_run() is None
    assert jr.note(None, kind=jr.MUTATION, context="x", log_tag="T") is False


def test_respond_sets_the_count_on_an_object_and_leaves_shape_alone():
    body = {"id": 1}
    assert jr.respond(body, [None, object()], context="c", log_tag="T") == {
        "id": 1, "journalRowsUnwritten": 1,
    }
    assert jr.respond({}, [], context="c", log_tag="T") == {"journalRowsUnwritten": 0}


def test_respond_logs_when_the_response_cannot_carry_it(caplog):
    with caplog.at_level(logging.ERROR):
        assert jr.respond([1, 2], [None], context="list endpoint", log_tag="T") == [1, 2]
    assert any("cannot be told" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("written_", "kind", "expected_kind"),
    [(True, "success", "success"), (False, "success", "warning"), (False, "error", "error")],
)
def test_amend_alert(written_, kind, expected_kind):
    out_kind, message = jr.amend_alert(written_, kind, "Refreshed")
    assert out_kind == expected_kind
    assert ("could not be written" in message) is (not written_)
    assert message.startswith("Refreshed")


def test_amend_alert_by_states_the_batch_count_once():
    kind, message = jr.amend_alert_by(4, "success", "Done")
    assert kind == "warning"
    assert message.count("Journal row(s)") == 1
    assert "4 Journal row(s)" in message
    assert jr.amend_alert_by(0, "success", "Done") == ("success", "Done")


@pytest.mark.asyncio
async def test_alert_unwritten_raises_one_alert_for_a_batch_and_none_inside_a_run():
    notify = AsyncMock()
    with patch("services.notification_service.create_notification_internal", notify):
        assert await jr.alert_unwritten(7, context="c", log_tag="T", source="s") is True
        assert await jr.alert_unwritten(0, context="c", log_tag="T", source="s") is False
        _residue, token = jr.open_run()
        try:
            assert await jr.alert_unwritten(3, context="c", log_tag="T", source="s") is False
        finally:
            jr.close_run(token)
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["notification_type"] == "warning"
    assert notify.await_args.kwargs["message"].startswith("7 Journal row(s)")


def test_there_is_no_per_row_alerting_helper():
    """Review B1: a helper that alerts per row is how a 200-channel probe
    raised 200 alerts. Its removal is the guard."""
    assert not hasattr(jr, "note_mutation")


@pytest.mark.asyncio
async def test_a_failing_alert_is_logged_not_raised(caplog):
    notify = AsyncMock(side_effect=RuntimeError("store down"))
    with patch("services.notification_service.create_notification_internal", notify), \
         caplog.at_level(logging.ERROR):
        assert await jr.alert_unwritten(1, context="c", log_tag="T", source="s") is False
    assert any("Could not raise" in r.getMessage() for r in caplog.records)
