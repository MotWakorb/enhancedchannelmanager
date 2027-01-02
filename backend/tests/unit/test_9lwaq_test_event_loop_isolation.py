"""Every test starts with a usable current event loop (enhancedchannelmanager-9lwaq).

Hundreds of sync tests drive coroutines with
``asyncio.get_event_loop().run_until_complete(...)``. That relies on the main
thread having a current loop. ``asyncio.run()`` ends by calling
``set_event_loop(None)``, which marks the slot as deliberately empty, so from
then on ``get_event_loop()`` raises "There is no current event loop" and every
later test of that kind fails. Which tests failed therefore depended on the
order the files ran in.

``tests/conftest.py`` now gives each test a fresh current loop and puts an
ambient loop back afterwards. Proving that takes two tests in a fixed order:
one breaks the loop slot, the next checks the break did not carry over. Those
pairs live in ``_loop_isolation_ordered_pairs.py``. They used to sit here and
rely on file order, but xdist's load scheduling can put the two halves of a
pair on different workers, where test_2 fails or proves nothing
(enhancedchannelmanager-abvvq). So each test below runs one pair in a child
pytest process: serial, in file order, loading the real conftest. The result
is the same under any scheduling of this file.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2]
_PAIRS = Path(__file__).with_name("_loop_isolation_ordered_pairs.py")

# Each class in the pairs module, and the tests it must run, in order.
_PAIR_CLASSES = {
    "TestAsyncioRunDoesNotLeak": [
        "test_1_asyncio_run_clears_the_current_loop",
        "test_2_next_test_still_has_a_current_loop",
    ],
    "TestClosedLoopDoesNotLeak": [
        "test_1_close_the_current_loop",
        "test_2_next_test_gets_an_open_loop",
    ],
    "TestLoopIsFreshPerTest": [
        "test_1_record_loop",
        "test_2_loop_differs_and_previous_is_closed",
    ],
    "TestLeakedTaskIsCancelled": [
        "test_1_leave_a_pending_task",
        "test_2_task_did_not_run_here",
    ],
    "TestHigherScopeFixtureHasALoop": [
        "test_1_asyncio_run_clears_the_current_loop",
        "test_2_class_fixture_ran_on_a_loop",
    ],
}


def _run_pair(class_name: str, tmp_path: Path) -> tuple[subprocess.CompletedProcess, list]:
    """Run one class of the pairs module in a child pytest, serially.

    ``-p no:xdist`` keeps both tests in the one process and ``-p no:randomly``
    keeps file order should pytest-randomly ever be installed. Returns the
    process and the (name, outcome) of each test case, in the order it ran.
    """
    report = tmp_path / "pair.xml"
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            f"{_PAIRS}::{class_name}",
            "-p", "no:xdist", "-p", "no:randomly", "-p", "no:cacheprovider",
            "--no-cov", "-q", "--tb=short", f"--junitxml={report}",
        ],
        cwd=_BACKEND,
        capture_output=True,
        text=True,
        timeout=300,
    )
    cases = []
    if report.exists():
        for case in ET.parse(report).getroot().iter("testcase"):
            outcome = "passed"
            for child in case:
                if child.tag in ("failure", "error", "skipped"):
                    outcome = child.tag
            cases.append((case.get("name"), outcome))
    return proc, cases


def test_pairs_module_classes_match_this_list():
    """A pair added to the module without an entry here would never run."""
    import ast

    tree = ast.parse(_PAIRS.read_text(encoding="utf-8"))
    found = {
        node.name: [
            item.name for item in node.body
            if isinstance(item, ast.FunctionDef) and item.name.startswith("test_")
        ]
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test")
    }
    assert found == _PAIR_CLASSES


@pytest.mark.parametrize("class_name", list(_PAIR_CLASSES))
def test_ordered_pair_passes_in_one_process(class_name, tmp_path):
    proc, cases = _run_pair(class_name, tmp_path)
    output = proc.stdout[-4000:] + proc.stderr[-2000:]
    expected = [(name, "passed") for name in _PAIR_CLASSES[class_name]]
    assert cases == expected, output
    assert proc.returncode == 0, output


async def test_async_test_still_runs_on_pytest_asyncio_loop():
    """pytest-asyncio's own loop, not the fixture's, runs async tests."""
    async def _answer() -> int:
        return 42

    assert await _answer() == 42
    assert asyncio.get_running_loop() is asyncio.get_event_loop()
