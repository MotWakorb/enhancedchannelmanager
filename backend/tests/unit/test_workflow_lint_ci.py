"""CI lints every workflow change with pinned actionlint and shellcheck.

Bead enhancedchannelmanager-wf6dq.25: no CI job linted .github/workflows, so a
workflow defect surfaced only when that workflow ran. The Workflow Lint
workflow runs actionlint, with shellcheck on every ``run:`` script, whenever a
workflow or a local action changes. Both tools are release archives whose
SHA-256 is checked before extraction, so the lint cannot drift with the
runner image's shellcheck, and actionlint never silently skips shellcheck
because none is on PATH.

Run: python -m pytest --no-cov tests/unit/test_workflow_lint_ci.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/workflow-lint.yml"
SHA256 = re.compile(r"[0-9a-f]{64}")


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # YAML 1.1 reads a bare `on:` key as the boolean True.
    return workflow.get(True) or workflow.get("on") or {}


def _job(workflow: dict) -> dict:
    assert list(workflow["jobs"]) == ["actionlint"]
    return workflow["jobs"]["actionlint"]


def _step(workflow: dict, step_id: str) -> dict:
    found = [s for s in _job(workflow)["steps"] if s.get("id") == step_id]
    assert len(found) == 1, step_id
    return found[0]


def test_lint_runs_for_every_workflow_or_local_action_change(workflow):
    triggers = _triggers(workflow)
    for event in ("pull_request", "push"):
        assert triggers[event]["branches"] == ["main", "dev"]
        assert set(triggers[event]["paths"]) == {
            ".github/workflows/**",
            ".github/actions/**",
        }
    assert "workflow_dispatch" in triggers


def test_lint_job_runs_unconditionally_with_read_only_token(workflow):
    """Not a required context: the path filter, not an ``if:``, scopes it.

    An ``if:`` or ``continue-on-error`` would also enter the closed workflow
    control manifest that test_classify_changed_paths pins.
    """
    assert workflow["permissions"] == {"contents": "read"}
    job = _job(workflow)
    assert "if" not in job and "continue-on-error" not in job
    for step in job["steps"]:
        assert "if" not in step and "continue-on-error" not in step
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout["with"]["persist-credentials"] is False


def test_both_tools_are_hash_checked_release_archives(workflow):
    install = _step(workflow, "install")
    env = install["env"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", env["ACTIONLINT_VERSION"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", env["SHELLCHECK_VERSION"])
    assert SHA256.fullmatch(env["ACTIONLINT_SHA256"])
    assert SHA256.fullmatch(env["SHELLCHECK_SHA256"])
    script = install["run"]
    assert script.startswith("set -euo pipefail\n")
    lines = script.splitlines()
    for archive, digest in [
        ("actionlint.tar.gz", "ACTIONLINT_SHA256"),
        ("shellcheck.tar.xz", "SHELLCHECK_SHA256"),
    ]:
        download = next(i for i, l in enumerate(lines) if f'-o "$tools/{archive}"' in l)
        check = next(
            i
            for i, l in enumerate(lines)
            if f"${{{digest}}}" in l and archive in l and "sha256sum -c" in l
        )
        extract = next(
            i for i, l in enumerate(lines) if "tar " in l and f"$tools/{archive}" in l
        )
        assert download < check < extract, archive
    assert "github.com/rhysd/actionlint/releases/download/" in script
    assert "github.com/koalaman/shellcheck/releases/download/" in script


def test_actionlint_runs_with_the_pinned_shellcheck(workflow):
    """Without ``-shellcheck`` actionlint uses PATH's shellcheck, or none."""
    run = _step(workflow, "actionlint")["run"]
    assert '"$RUNNER_TEMP/workflow-lint/actionlint"' in run
    assert '-shellcheck "$RUNNER_TEMP/workflow-lint/shellcheck"' in run
    assert "-ignore" not in run
    assert "|| true" not in run
