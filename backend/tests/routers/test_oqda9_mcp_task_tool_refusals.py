"""bead enhancedchannelmanager-oqda9: the MCP task tools say which tasks the
server refuses them.

THE PROBLEM
-----------

Bead 8mijk made the backend refuse the MCP sidecar every task whose direct
routes it may not call (``auth.mcp_capabilities.MCP_TASK_ROUTES``), besides the
privileged tasks ``routers.tasks`` refuses by id. The ``run_task`` and
``create_task_schedule`` tool descriptions did not say so, so an agent learned
which tasks were off limits only from a 403.

THE RULE
--------

Each of those two tools, and since bead jzy5y ``cancel_task`` and
``delete_task_schedule``, lists, after ``Refused for MCP:``, exactly the
registered tasks the server refuses the sidecar, and names every privileged
task-id prefix (the per-target sync tasks) as refused too. The expected list is
computed here from the server's own tables (``mcp_task_refusal_detail`` and
``is_privileged_task_id``) and never written out, so allowing a task back on
the server fails this test until the tool stops advertising it as refused.

HOW THIS IS TESTED
------------------

The tool docstrings, which FastMCP sends as the tool descriptions, are read
from the MCP server's source with ``ast`` (the MCP image ships none of the
backend, so the tool cannot import the table).
"""

import ast
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES, mcp_task_refusal_detail


MCP_TOOLS_TASKS = Path(__file__).resolve().parents[3] / "mcp-server" / "tools" / "tasks.py"
# run_task and create_task_schedule since oqda9; cancel_task and
# delete_task_schedule since jzy5y. The server refuses all four routes the same
# way (``routers.tasks._reject_mcp_task``).
TOOLS = ("run_task", "cancel_task", "create_task_schedule", "delete_task_schedule")
REFUSED_LIST_RE = re.compile(r"Refused for MCP:(.*?)\.\n", re.S)


def _registered_task_ids() -> set[str]:
    """Every registered task id. Per-target sync tasks an earlier test
    registered are gone by now (``_isolate_task_registry``, bead 097r7)."""
    import tasks  # noqa: F401 - registers every task class
    from task_registry import get_registry

    return set(get_registry().list_task_ids())


def _server_refused_task_ids() -> set[str]:
    """Every registered task the server refuses the MCP sidecar, from its own tables."""
    from routers.tasks import is_privileged_task_id

    return {
        task_id
        for task_id in _registered_task_ids()
        if is_privileged_task_id(task_id) or mcp_task_refusal_detail(task_id) is not None
    }


def _docstring(tool: str) -> str:
    tree = ast.parse(MCP_TOOLS_TASKS.read_text())
    docstrings = [
        ast.get_docstring(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == tool
    ]
    assert len(docstrings) == 1, tool
    return docstrings[0]


def _advertised_refused(tool: str) -> set[str]:
    docstring = _docstring(tool)
    match = REFUSED_LIST_RE.search(docstring)
    assert match is not None, docstring
    return {name.strip() for name in match.group(1).split(",")}


class TestTheTaskToolsAdvertiseTheServersRefusals:

    @pytest.mark.parametrize("tool", TOOLS)
    def test_the_tool_lists_exactly_the_tasks_the_server_refuses(self, tool):
        assert _advertised_refused(tool) == _server_refused_task_ids()

    @pytest.mark.parametrize("tool", TOOLS)
    def test_the_tool_names_each_privileged_task_family(self, tool):
        from routers.tasks import PRIVILEGED_TASK_ID_PREFIXES

        docstring = _docstring(tool)
        for prefix in PRIVILEGED_TASK_ID_PREFIXES:
            assert f"{prefix}<" in docstring, prefix

    @pytest.mark.parametrize("tool", TOOLS)
    def test_the_tool_says_which_tasks_run_with_stored_config_only(self, tool):
        """Bead spdn1: the sidecar may pass these tasks no parameters."""
        from auth.mcp_capabilities import MCP_STORED_CONFIG_TASKS

        docstring = _docstring(tool)
        assert "stored configuration" in docstring
        for task_id in MCP_STORED_CONFIG_TASKS:
            assert task_id in docstring, task_id

    def test_the_refused_list_is_not_empty(self):
        """Instrument check: the computation sees the six 8mijk refusals and the
        privileged tasks, so an empty or broken registry cannot pass vacuously."""
        refused = _server_refused_task_ids()
        assert {"auto_creation", "m3u_digest", "cleanup", "dbas_backup"} <= refused
        assert "m3u_refresh" not in refused


class TestTheExpectationFollowsTheServerTable:
    """The guard derives its list from the server, so a task the server allows
    back drops out of the expected list (and the tool must drop it too)."""

    def test_allowing_a_route_back_removes_its_task_from_the_expected_list(self):
        from auth.mcp_capabilities import MCP_TASK_PARAMETERS

        assert "m3u_digest" in _server_refused_task_ids()
        widened = MCP_ALLOWED_ROUTES | {("POST", "/api/m3u/digest/test")}
        # Allowing a task back also takes a parameter decision (bead spdn1).
        decided = {**MCP_TASK_PARAMETERS, "m3u_digest": frozenset()}
        with (
            patch("auth.mcp_capabilities.MCP_ALLOWED_ROUTES", widened),
            patch("auth.mcp_capabilities.MCP_TASK_PARAMETERS", decided),
        ):
            refused = _server_refused_task_ids()
        assert "m3u_digest" not in refused
        assert refused != _advertised_refused("run_task")
