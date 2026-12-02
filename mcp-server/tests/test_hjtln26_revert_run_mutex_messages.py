"""The revert/run mutex refusals are reported plainly
(bead enhancedchannelmanager-hjtln.26).

The backend refuses a rollback or snapshot restore while any pipeline run or
replay compensation is in flight, and refuses to start a run (the planned
commit included) while a rollback is in flight, each with HTTP 409. The tools
must say which one happened and that nothing changed, in wording distinct
from the hjtln.20 "already in progress" and hjtln.22 "still running" 409s.

The DETAIL strings are the backend's (channel_pipeline_engine
``_pipeline_run_in_flight_result``, ``_compensation_in_flight_result`` and
``ROLLBACK_BLOCKS_RUN_DETAIL``); backend test
tests/unit/test_hjtln26_pipeline_revert_run_mutex.py pins their key phrases.
"""
import pytest

from tests.test_hjtln20_rollback_in_progress import _call, _conflict

RUN_IN_FLIGHT = (
    "Refused: a pipeline run is in progress, so this rollback changed "
    "nothing. Try the rollback after the run finishes."
)
COMPENSATING = (
    "Refused: a planned run's replay compensation is still writing to "
    "Dispatcharr, so this rollback changed nothing. Try the rollback "
    "after it finishes."
)
ROLLBACK_IN_FLIGHT = (
    "Refused: a rollback is in progress, so this Channel Pipeline run was not "
    "started and nothing was changed. Try again after it finishes."
)

REVERT_TOOLS = [
    ("rollback_channel_pipeline", {"execution_id": 5}, "rollback"),
    ("restore_channel_pipeline_snapshot", {"execution_id": 5, "confirm": True},
     "restore-snapshot"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,path", REVERT_TOOLS)
async def test_a_revert_during_a_run_says_to_retry_after_it(tool, args, path):
    text = await _call(
        tool, args, _conflict(f"/api/channel-pipeline/executions/5/{path}", RUN_IN_FLIGHT),
    )
    assert "a pipeline run is in progress; try the rollback after it finishes" in text.lower()
    assert "changed nothing" in text
    assert "already in progress" not in text
    assert not text.startswith("Error")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,path", REVERT_TOOLS)
async def test_a_revert_during_compensation_says_so(tool, args, path):
    text = await _call(
        tool, args, _conflict(f"/api/channel-pipeline/executions/5/{path}", COMPENSATING),
    )
    assert "compensation" in text
    assert "try the rollback after it finishes" in text
    assert "changed nothing" in text
    assert not text.startswith("Error")


OTHER_REVERT = (
    "Refused: another rollback (execution 9) is in progress, so this "
    "rollback of execution 5 changed nothing. Try again after it finishes."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,path", REVERT_TOOLS)
async def test_a_revert_during_another_executions_revert_says_so(tool, args, path):
    text = await _call(
        tool, args, _conflict(f"/api/channel-pipeline/executions/5/{path}", OTHER_REVERT),
    )
    assert "another rollback (execution 9) is in progress; try again after it finishes" in (
        text.lower()
    )
    assert "changed nothing" in text
    assert "already in progress" not in text
    assert not text.startswith("Error")


@pytest.mark.asyncio
async def test_another_revert_result_dict_is_reported_too():
    text = await _call(
        "rollback_channel_pipeline", {"execution_id": 5},
        [{"success": False, "other_revert_in_progress": True,
          "revert_execution_id": 9, "error": OTHER_REVERT}],
    )
    assert "another rollback (execution 9) is in progress; try again after it finishes" in (
        text.lower()
    )
    assert "already in progress" not in text
    assert not text.startswith("Cannot roll back")


@pytest.mark.asyncio
async def test_a_refusal_result_dict_is_reported_too():
    text = await _call(
        "rollback_channel_pipeline", {"execution_id": 5},
        [{"success": False, "pipeline_run_in_progress": True, "error": RUN_IN_FLIGHT}],
    )
    assert "a pipeline run is in progress; try the rollback after it finishes" in text.lower()


@pytest.mark.asyncio
async def test_a_commit_during_a_rollback_says_to_try_again_after_it():
    text = await _call(
        "run_channel_pipeline", {"dry_run": False, "plan_id": "p", "plan_hash": "h"},
        _conflict("/api/channel-pipeline/run/commit", ROLLBACK_IN_FLIGHT),
    )
    assert "a rollback is in progress; try again after it finishes" in text.lower()
    assert "nothing was changed" in text
    assert not text.startswith("Error")


@pytest.mark.asyncio
async def test_the_older_409s_keep_their_own_wording():
    old = (
        "A rollback of execution 5 is already in progress. Nothing was changed; "
        "wait for it to finish, then check the execution's status before retrying."
    )
    text = await _call(
        "rollback_channel_pipeline", {"execution_id": 5},
        _conflict("/api/channel-pipeline/executions/5/rollback", old),
    )
    assert "already in progress" in text
    assert "pipeline run is in progress" not in text
