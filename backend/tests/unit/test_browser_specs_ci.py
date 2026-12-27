"""The backend-free Playwright browser-spec job (bead enhancedchannelmanager-wf6dq.31).

Before this job no workflow ran any Playwright spec, so browser regressions
merged unseen: two in release 0220, and a desktop-visual-repairs case that
was red for about 190 releases. ``Playwright Browser Specs (no backend)`` in
``.github/workflows/test.yml`` runs the specs that need no live ECM.

What is pinned here, all read from the real files:

* the job exists, is gated on the classifier's ``code_paths_changed`` AND
  ``browser_specs_affected`` verdicts, so the docs-only lane and a
  backend-only change never run the specs, and a dead ``detect`` still does;
* it is NOT a required context: its name is not, and does not shadow, any
  required check, no other job emits it, and nothing a required check or
  publication depends on ``needs`` it;
* every action it uses is pinned to a full commit SHA, the job and the
  browser install carry timeouts, the browser cache is written only by dev
  pushes, and the Playwright report is uploaded when it fails;
* the spec lists it runs are the measured backend-free set, and none of the
  specs that need a running app is in them.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
TEST_WORKFLOW = WORKFLOW_DIR / "test.yml"
CLASSIFIER = REPO_ROOT / "scripts" / "classify_changed_paths.py"
ROOT_PACKAGE = REPO_ROOT / "package.json"

JOB_ID = "browser-specs"
JOB_NAME = "Playwright Browser Specs (no backend)"

# The contexts branch protection requires on `dev` (four) and `main` (those
# plus Release Cut Gate), as `gh api .../branches/<b>/protection` reports them.
REQUIRED_CONTEXTS = (
    "Backend Tests",
    "Frontend Tests",
    "CodeQL Analysis (python)",
    "CodeQL Analysis (javascript-typescript)",
    "Release Cut Gate",
)

AFFECTED = (
    "needs.detect.outputs.code_paths_changed != 'false' "
    "&& needs.detect.outputs.browser_specs_affected != 'false'"
)
NOT_AFFECTED = (
    "needs.detect.outputs.code_paths_changed == 'false' "
    "|| needs.detect.outputs.browser_specs_affected == 'false'"
)

# The measured backend-free set (see docs/testing.md, "Backend-free browser
# specs in CI"). Each was run with no process listening on :8000 or :6100.
VERIFICATION_SPECS = {
    "verification-helpers.spec.ts",
    "task-notification-lifecycle.spec.ts",
    "verification-browser.spec.ts",
    "task-notifications.spec.ts",
    "restore-run-correlation.spec.ts",
    "sync-target-preview-edit.spec.ts",
    "post-create-profiles.spec.ts",
    "sync-reporting.spec.ts",
    # Backend-free since its appPage fixture was overridden to open the
    # deterministic no-auth shell (enhancedchannelmanager-ejh3k); 70 tests, two
    # full green runs.
    "operator-shell.spec.ts",
}
ISOLATED_SPECS = {
    "desktop-visual-repairs.spec.ts",
    "edit-mode-checkbox-bounds.spec.ts",
    # Joined once its 288px announcer defect was fixed (bead
    # enhancedchannelmanager-3bxzn); it stubs only the auth posture and lets
    # every data request fail, the mode it was written for.
    "sr-only-hidden.spec.ts",
}
VISUAL_SPECS = {
    "heatmap.spec.ts",
    # Joined once their stale pins were refreshed and the profile-conflict
    # dialog's bare text took the body type role (bead
    # enhancedchannelmanager-rfi5g). Both build and preview the modal harness
    # themselves, with every API call answered by its stub.
    "modal-typography-inventory.spec.ts",
    "modal-responsive-contract.spec.ts",
}

# Specs that need a running app or a Python fixture backend. None may be in
# the job's lists.
NEEDS_A_RUNNING_APP = {
    "export.spec.ts",
    "dummy-epg.spec.ts",
    "settings-nav-groups.spec.ts",
    "channel-name-mappings.spec.ts",
    "event-sync-cleanup.spec.ts",
    "m3u-change-exclusions.spec.ts",
    "m3u-digest-include-patterns.spec.ts",
}


def _workflow() -> dict:
    return yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))


def _job() -> dict:
    jobs = _workflow()["jobs"]
    assert JOB_ID in jobs, f"test.yml has no `{JOB_ID}` job"
    return jobs[JOB_ID]


def _steps() -> list[dict]:
    return _job()["steps"]


def _step(step_id: str) -> dict:
    found = [step for step in _steps() if step.get("id") == step_id]
    assert len(found) == 1, step_id
    return found[0]


def _scripts() -> dict[str, str]:
    return json.loads(ROOT_PACKAGE.read_text(encoding="utf-8"))["scripts"]


def _all_workflow_jobs():
    for path in sorted((*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml"))):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (workflow.get("jobs") or {}).items():
            yield path.name, job_id, job or {}


# --- A tiny evaluator for the job's gate ------------------------------------

_OUTPUT_COMPARISON = re.compile(
    r"needs\.detect\.outputs\.(?P<key>\w+)\s*(?P<op>==|!=)\s*'(?P<value>[^']*)'"
)


def _evaluate(expression: str, outputs: dict[str, str]) -> bool:
    """Evaluate a gate the way Actions would for the given `detect` outputs.

    Only `needs.detect.outputs.X ==/!= 'v'`, `!cancelled()`, `&&`, `||` and
    parentheses are accepted; anything else fails, so a rewrite into an
    unfamiliar shape has to update this evaluator rather than pass unexamined.
    A missing output evaluates as the empty string, as it does in Actions.
    """
    body = expression.strip()
    if body.startswith("${{") and body.endswith("}}"):
        body = body[3:-2]

    def comparison(match: re.Match) -> str:
        actual = outputs.get(match["key"], "")
        equal = actual == match["value"]
        return " True " if (equal if match["op"] == "==" else not equal) else " False "

    body = _OUTPUT_COMPARISON.sub(comparison, body)
    body = body.replace("!cancelled()", " True ")
    body = body.replace("&&", " and ").replace("||", " or ")
    leftover = re.sub(r"\b(True|False|and|or)\b|[()\s]", "", body)
    assert leftover == "", f"unrecognised gate syntax: {leftover!r} in {expression!r}"
    return bool(eval(body, {"__builtins__": {}}, {}))  # noqa: S307 - vetted above


def _classifier_outputs(paths: list[str]) -> dict[str, str]:
    result = subprocess.run(
        [sys.executable, str(CLASSIFIER)],
        input=json.dumps(paths),
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def test_evaluator_can_fail():
    assert _evaluate(AFFECTED, {"code_paths_changed": "true", "browser_specs_affected": "false"}) is False
    assert _evaluate(AFFECTED, {"code_paths_changed": "true", "browser_specs_affected": "true"}) is True
    with pytest.raises(AssertionError):
        _evaluate("github.event_name == 'push'", {})


# --- The job exists and is path-gated ----------------------------------------


def test_job_exists_with_its_name():
    assert _job()["name"] == JOB_NAME


def test_job_needs_only_detect_and_always_runs():
    """Always-run, step-gated, like Docs Link Check: a job-level skip renders
    as a pass in the checks rollup, so it must never read as green-by-skip."""
    job = _job()
    assert job["needs"] == ["detect"]
    assert job["if"] == "${{ !cancelled() }}"


def test_every_step_is_gated_on_the_browser_verdicts():
    """The no-op runs on the negative verdict, every other step on the positive
    one, directly or through a step that itself requires it."""
    steps = _steps()
    assert steps[0]["if"] == NOT_AFFECTED
    gated_ids = set()
    for step in steps[1:]:
        condition = step["if"]
        direct = AFFECTED in condition
        via = re.findall(r"steps\.([\w-]+)\.outcome == 'success'", condition)
        assert direct or (via and all(v in gated_ids for v in via)), step["name"]
        if step.get("id"):
            gated_ids.add(step["id"])


@pytest.mark.parametrize(
    ("paths", "runs"),
    [
        (["frontend/src/App.tsx"], True),
        (["e2e/desktop-visual-repairs.spec.ts", "CHANGELOG.md"], True),
        (["playwright.verification.config.ts"], True),
        (["package-lock.json"], True),
        (["backend/main.py", "frontend/src/App.tsx"], True),
        # The docs-only lane never runs the browser specs.
        (["docs/testing.md", "CHANGELOG.md"], False),
        (["docs/user_guide/index.md"], False),
        # Neither does a backend-only or inert change.
        (["backend/main.py"], False),
        (["mcp-server/server.py", "scripts/check_publish.py"], False),
        ([".beads/issues.jsonl"], False),
    ],
)
def test_gate_follows_the_classifier(paths, runs):
    outputs = _classifier_outputs(paths)
    assert _evaluate(AFFECTED, outputs) is runs, (paths, outputs)
    assert _evaluate(NOT_AFFECTED, outputs) is (not runs), (paths, outputs)


def test_gate_fails_open_when_detect_dies():
    """A dead `detect` leaves every output empty: the specs still run."""
    assert _evaluate(AFFECTED, {}) is True
    assert _evaluate(NOT_AFFECTED, {}) is False


# --- Not required, and cannot shadow a required context ----------------------


def test_name_is_not_and_does_not_shadow_a_required_context():
    folded = JOB_NAME.casefold()
    for context in REQUIRED_CONTEXTS:
        assert folded != context.casefold()
        assert not folded.startswith(context.casefold())
        assert not context.casefold().startswith(folded)
    # Matrix expansion appends ` (<value>)` to a job name; this job has none.
    assert "strategy" not in _job()


def test_exactly_one_job_emits_the_name():
    emitters = [
        f"{name}:{job_id}"
        for name, job_id, job in _all_workflow_jobs()
        if job.get("name", job_id) == JOB_NAME
    ]
    assert emitters == [f"test.yml:{JOB_ID}"]


def test_no_required_check_or_publication_depends_on_it():
    """Only the advisory transient-rerun requester may wait on it."""
    for name, job_id, job in _all_workflow_jobs():
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else needs
        if JOB_ID in needs and name == "test.yml":
            assert job_id == "request-transient-rerun", job_id
    publish = _workflow()["jobs"]["publish-verified-dev-images"]
    assert JOB_ID not in publish["needs"]


def test_classifier_workflow_contract_still_names_only_the_old_required_jobs():
    """The required-context contract test keeps its three job names; this job
    is not added to it."""
    from tests.unit.test_classify_changed_paths import TestWorkflowContract

    assert JOB_NAME not in TestWorkflowContract.REQUIRED_CONTEXTS


# --- Pinned, bounded, cached, reported ---------------------------------------


def test_every_action_is_pinned_to_a_full_sha():
    uses = [step["uses"] for step in _steps() if "uses" in step]
    assert uses, "the job uses no actions"
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), reference


def test_job_runs_on_a_runner_the_pinned_playwright_supports():
    """`ubuntu-latest` moved to Ubuntu 26.04, which Playwright 1.59.1 refuses
    ("Playwright does not support chromium on ubuntu26.04-x64"; the first run
    of this job on PR #1239 died in the install step). Pin a supported image
    until the root lockfile's Playwright supports the newer one."""
    lock = json.loads((REPO_ROOT / "package-lock.json").read_text(encoding="utf-8"))
    version = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert _job()["runs-on"] == "ubuntu-24.04", version


def test_job_and_browser_install_are_time_bounded():
    assert 0 < _job()["timeout-minutes"] <= 45
    install = _step("browsers")
    assert "playwright install --with-deps chromium" in install["run"]
    assert 0 < install["timeout-minutes"] <= 15
    # Measured in a node:22 container: verification ~80s, isolated ~410s
    # (desktop-visual-repairs is 236 serial tests), visual ~5s.
    for step_id in ("verification", "isolated", "visual"):
        assert 0 < _step(step_id)["timeout-minutes"] <= 20


def test_browser_cache_is_keyed_on_the_pinned_version_and_written_only_by_dev_pushes():
    restore = _step("browser-cache")
    assert restore["uses"].startswith("actions/cache/restore@")
    key = restore["with"]["key"]
    assert "steps.playwright.outputs.version" in key
    assert restore["with"]["path"] == "~/.cache/ms-playwright"
    saves = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/cache/save@")]
    assert len(saves) == 1
    save = saves[0]
    assert save["with"]["key"] == key
    assert "github.event_name == 'push' && github.ref == 'refs/heads/dev'" in save["if"]
    assert "steps.browser-cache.outputs.cache-hit != 'true'" in save["if"]
    assert not any(str(s.get("uses", "")).startswith("actions/cache@") for s in _steps())


def test_report_is_uploaded_on_failure():
    uploads = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["if"].startswith("failure() && ")
    assert "playwright-report/" in upload["with"]["path"]
    for step_id in ("verification", "isolated", "visual"):
        env = _step(step_id)["env"]
        assert env["PLAYWRIGHT_HTML_OUTPUT_DIR"].startswith("playwright-report/")
        assert "html" in _step(step_id)["run"]


def test_one_failing_config_does_not_hide_the_others():
    for step_id in ("verification", "isolated", "visual"):
        assert "!cancelled()" in _step(step_id)["if"], step_id


# --- The specs it runs --------------------------------------------------------


def _spec_files(script: str) -> set[str]:
    return set(re.findall(r"([\w.-]+\.spec\.ts)", script))


def test_steps_run_the_named_scripts():
    assert "npm run test:e2e:verification " in _step("verification")["run"]
    assert "npm run test:e2e:backend-free " in _step("isolated")["run"]
    assert "npm run test:visual:backend-free " in _step("visual")["run"]


def test_verification_config_runs_the_measured_set():
    config = (REPO_ROOT / "playwright.verification.config.ts").read_text(encoding="utf-8")
    match = re.search(r"testMatch:\s*\[([^\]]*)\]", config)
    assert match
    assert set(re.findall(r"'([\w.-]+\.spec\.ts)'", match.group(1))) == VERIFICATION_SPECS
    assert _scripts()["test:e2e:verification"] == (
        "playwright test --config=playwright.verification.config.ts"
    )


def test_isolated_script_runs_the_measured_set_on_an_exact_build():
    script = _scripts()["test:e2e:backend-free"]
    assert script.startswith("E2E_START_SERVER=true E2E_EXACT_BUILD=true playwright test ")
    assert "--config" not in script
    assert _spec_files(script) == ISOLATED_SPECS


def test_visual_script_runs_the_measured_set():
    script = _scripts()["test:visual:backend-free"]
    assert "--config=playwright.visual.config.ts" in script
    assert _spec_files(script) == VISUAL_SPECS


def test_every_listed_spec_exists():
    for name in VERIFICATION_SPECS | ISOLATED_SPECS:
        assert (REPO_ROOT / "e2e" / name).is_file(), name
    for name in VISUAL_SPECS:
        assert (REPO_ROOT / "e2e" / "visual" / name).is_file(), name


def test_no_spec_that_needs_a_running_app_is_listed():
    listed = VERIFICATION_SPECS | ISOLATED_SPECS | VISUAL_SPECS
    assert not (listed & NEEDS_A_RUNNING_APP)
