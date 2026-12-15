"""Behaviour of the exact-SHA authorization wait in ``publish-images.yml``.

The step "Require current, successful Tests and Build runs" used to poll a
fixed 60 x 30 s. Dev Builds take a median of 59 minutes and up to 76, so the
budget expired before Build did and publication needed a manual rerun
(bead enhancedchannelmanager-xw7xh). The wait now ends when every required
run reaches a terminal state, under a 120-minute ceiling.

These tests run the step's real shell, extracted from the workflow, against a
fake ``gh`` that serves a scripted sequence of API states, and a fake clock
that ``sleep`` advances. Nothing touches the network or really sleeps. Each
fail-closed case asserts a refusal and the absence of any step output, so a
regression that publishes (or merely waits out the ceiling) fails it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
# Overridable so a mutated copy of the workflow can be run against these tests.
PUBLISH = Path(
    os.environ.get(
        "PUBLISH_IMAGES_WORKFLOW", ROOT / ".github" / "workflows" / "publish-images.yml"
    )
)

SHA = "a" * 40
OTHER_SHA = "b" * 40
BUILD = "Build and Push Docker Image"
BUILD_RUN_ID = 900
REPOSITORY = "owner/repo"
CLOCK_START = 1_000_000
POLL_SECONDS = 30
CEILING_SECONDS = 120 * 60
# The longest dev Build observed when the wait was resized (bead xw7xh).
OBSERVED_MAX_BUILD_SECONDS = 76 * 60

# A stand-in for `gh` that returns what the REST API returns (raw response
# bodies, one per page) and applies `--paginate` and `--jq` the way gh does:
# without --paginate only the first page; --jq runs on each page separately,
# printing raw strings. The filter runs in the real `jq` binary, so dropping
# `--jq '.workflow_runs'` or the downstream slurp changes what the step sees.
FAKE_GH = """#!{python}
import json, os, pathlib, subprocess, sys

state = pathlib.Path(os.environ["FAKE_GH_STATE"])
scenario = json.loads((state / "scenario.json").read_text())
polls = scenario["polls"]
failures = scenario.get("failures", {{}})
counter = state / "polls"
served = int(counter.read_text()) if counter.exists() else 0
args = sys.argv[1:]
with (state / "calls.log").open("a") as log:
    log.write(json.dumps(args) + "\\n")


def poll(index):
    return polls[min(index, len(polls) - 1)]


def maybe_fail(kind):
    calls_file = state / (kind + ".calls")
    calls = int(calls_file.read_text()) if calls_file.exists() else 0
    calls_file.write_text(str(calls + 1))
    planned = failures.get(kind, [])
    if planned == "all" or calls in planned:
        print("gh: HTTP 502: Bad Gateway (https://api.github.com/)", file=sys.stderr)
        sys.exit(1)


def emit(bodies):
    if "--paginate" not in args:
        bodies = bodies[:1]
    jq_filter = args[args.index("--jq") + 1] if "--jq" in args else None
    for body in bodies:
        text = json.dumps(body)
        if jq_filter is None:
            print(text)
            continue
        result = subprocess.run(
            ["jq", "-r", jq_filter], input=text, capture_output=True, text=True
        )
        if result.returncode:
            sys.stderr.write(result.stderr)
            sys.exit(1)
        sys.stdout.write(result.stdout)


if args[:1] == ["api"] and any("/git/ref/heads/" in a for a in args):
    maybe_fail("ref")
    sha = poll(served)["branch_sha"]
    emit([{{"ref": "refs/heads/x", "object": {{"sha": sha, "type": "commit"}}}}])
elif args[:1] == ["api"] and any("actions/runs?head_sha=" in a for a in args):
    maybe_fail("runs")
    current = poll(served)
    counter.write_text(str(served + 1))
    if current.get("empty"):
        sys.exit(0)
    pages = current.get("pages") or [current["runs"]]
    total = sum(len(page) for page in pages if isinstance(page, list))
    emit([{{"total_count": total, "workflow_runs": page}} for page in pages])
elif args[:2] == ["run", "download"]:
    current = poll(served - 1)
    attestation = current.get("attestation")
    if attestation is None or str(current.get("artifact_run", args[2])) != args[2]:
        sys.exit(1)
    directory = pathlib.Path(args[args.index("--dir") + 1])
    directory.mkdir(parents=True)
    (directory / "candidate-attestation.json").write_text(json.dumps(attestation))
else:
    print("fake gh: unexpected call " + json.dumps(args), file=sys.stderr)
    sys.exit(2)
"""

FAKE_DATE = """#!/usr/bin/env bash
test "$1" = "+%s" || exit 2
cat "$FAKE_CLOCK"
"""

FAKE_SLEEP = """#!/usr/bin/env bash
now=$(cat "$FAKE_CLOCK")
echo $((now + $1)) > "$FAKE_CLOCK"
"""


def _authorize_script() -> str:
    workflow = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["authorize"]["steps"]
    (step,) = [step for step in steps if step.get("id") == "authorize"]
    return step["run"]


def _run(name, status="completed", conclusion="success", **overrides):
    value = {
        "id": BUILD_RUN_ID if name == BUILD else 800,
        "name": name,
        "head_sha": SHA,
        "head_branch": "dev",
        "event": "push",
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "run_number": 7,
        "run_attempt": 1,
        "head_repository": {"full_name": REPOSITORY},
    }
    value.update(overrides)
    return value


def _attestation(**overrides):
    value = {
        "sha": SHA,
        "build_run_id": BUILD_RUN_ID,
        "dependency_change": False,
        "digests": {
            name: "sha256:" + character * 64
            for name, character in (
                ("ecm_amd64", "1"),
                ("ecm_arm64", "2"),
                ("mcp_amd64", "3"),
                ("mcp_arm64", "4"),
            )
        },
    }
    value.update(overrides)
    return value


def _poll(*runs, branch_sha=SHA, attestation=None):
    return {"branch_sha": branch_sha, "runs": list(runs), "attestation": attestation}


def _build_poll(status="completed", conclusion="success", *, branch="dev", **extra):
    attestation = extra.pop("attestation", _attestation())
    runs = [_run(BUILD, status, conclusion, head_branch=branch)]
    runs.extend(extra.pop("runs", []))
    return _poll(*runs, attestation=attestation, **extra)


class Result:
    def __init__(self, process, outputs, elapsed, polls, calls):
        self.process = process
        self.outputs = outputs
        self.elapsed = elapsed
        self.polls = polls
        self.calls = calls
        self.log = process.stdout + process.stderr

    def count(self, fragment: str) -> int:
        return sum(1 for call in self.calls if any(fragment in a for a in call))


def _authorize(tmp_path, polls, *, branch="dev", trigger=None, failures=None) -> Result:
    """Run the authorize step. ``trigger`` set means the main workflow_run path.

    ``failures`` maps "ref" or "runs" to the 0-based call numbers that fail
    with an HTTP 502, or to "all".
    """
    bin_dir = tmp_path / "bin"
    state = tmp_path / "state"
    temp = tmp_path / "runner-temp"
    for directory in (bin_dir, state, temp):
        directory.mkdir()
    for name, body in (
        ("gh", FAKE_GH.format(python=sys.executable)),
        ("date", FAKE_DATE),
        ("sleep", FAKE_SLEEP),
    ):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    (bin_dir / "python").symlink_to(sys.executable)
    (state / "scenario.json").write_text(
        json.dumps({"polls": polls, "failures": failures or {}}), encoding="utf-8"
    )
    clock = state / "clock"
    clock.write_text(str(CLOCK_START), encoding="utf-8")
    script = tmp_path / "authorize.sh"
    script.write_text(_authorize_script(), encoding="utf-8")
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_GH_STATE": str(state),
        "FAKE_CLOCK": str(clock),
        "GH_TOKEN": "fake-token",
        "REPO": REPOSITORY,
        "SHA": SHA,
        "BRANCH": branch,
        "TESTS_ATTESTED": "false" if trigger else "true",
        # toJSON(github.event.workflow_run) is `null` on the workflow_call path.
        "TRIGGER": json.dumps(trigger),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(temp),
    }
    process = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    outputs = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
        if line
    )
    served_file = state / "polls"
    served = int(served_file.read_text()) if served_file.exists() else 0
    elapsed = int(clock.read_text()) - CLOCK_START
    calls_log = state / "calls.log"
    calls = (
        [json.loads(line) for line in calls_log.read_text().splitlines()]
        if calls_log.exists()
        else []
    )
    return Result(process, outputs, elapsed, served, calls)


def _assert_published(result: Result, branch="dev"):
    assert result.process.returncode == 0, result.log
    assert result.outputs["publishable"] == "true"
    assert result.outputs["sha"] == SHA
    assert result.outputs["branch"] == branch
    assert result.outputs["build_run_id"] == str(BUILD_RUN_ID)
    assert result.outputs["ecm_amd64"] == "sha256:" + "1" * 64
    assert result.outputs["mcp_arm64"] == "sha256:" + "4" * 64


def _assert_refused(result: Result, message: str):
    assert result.process.returncode != 0, result.log
    assert message in result.log, result.log
    assert result.outputs == {}, "a refused candidate must not emit outputs"


def _slow_build(seconds: int, **finished):
    """Build in progress for ``seconds``, then the ``finished`` state."""
    waiting = [_build_poll("in_progress") for _ in range(seconds // POLL_SECONDS)]
    return waiting + [_build_poll(**finished)]


# ─── The wait outlasts real Builds ─────────────────────────────────────────


def test_dev_publication_waits_for_a_build_slower_than_any_observed(tmp_path):
    """The old 30-minute budget refused here; the terminal-state wait publishes."""
    slower = OBSERVED_MAX_BUILD_SECONDS + 10 * 60
    result = _authorize(tmp_path, _slow_build(slower))
    _assert_published(result)
    assert result.elapsed >= slower > 30 * 60
    assert "Waiting for terminal runs: Build and Push Docker Image run 900 is in_progress" in result.log


def test_wait_ends_on_the_first_poll_that_sees_a_green_build(tmp_path):
    result = _authorize(tmp_path, _slow_build(5 * 60))
    _assert_published(result)
    assert result.polls == 11
    assert result.elapsed == 10 * POLL_SECONDS


def test_main_workflow_run_from_tests_waits_for_build(tmp_path):
    tests = _run("Tests", head_branch="main")
    polls = [
        _build_poll("in_progress", branch="main", runs=[tests]) for _ in range(150)
    ] + [_build_poll(branch="main", runs=[tests])]
    result = _authorize(tmp_path, polls, branch="main", trigger=tests)
    _assert_published(result, branch="main")
    assert result.elapsed == 150 * POLL_SECONDS


def test_main_workflow_run_from_build_waits_for_tests(tmp_path):
    build = _run(BUILD, head_branch="main")
    running_tests = _run("Tests", "in_progress", head_branch="main")
    polls = [_build_poll(branch="main", runs=[running_tests]) for _ in range(20)] + [
        _build_poll(branch="main", runs=[_run("Tests", head_branch="main")])
    ]
    result = _authorize(tmp_path, polls, branch="main", trigger=build)
    _assert_published(result, branch="main")
    assert "Tests run 800 is in_progress" in result.log


# ─── Fail-closed: terminal non-success refuses at once ─────────────────────


@pytest.mark.parametrize(
    "conclusion",
    [
        "failure",
        "cancelled",
        "timed_out",
        "startup_failure",
        "action_required",
        "neutral",
        "skipped",
        "stale",
        None,
    ],
)
def test_unsuccessful_build_refuses_without_waiting_out_the_ceiling(
    tmp_path, conclusion
):
    # The attestation artifact exists: an early-uploaded artifact must not
    # let a Build that later failed publish.
    result = _authorize(tmp_path, _slow_build(3 * POLL_SECONDS, conclusion=conclusion))
    rendered = "null" if conclusion is None else conclusion
    _assert_refused(result, f"latest Build and Push Docker Image run 900 concluded {rendered}")
    assert result.polls == 4
    assert result.elapsed == 3 * POLL_SECONDS


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_unsuccessful_tests_on_main_refuse(tmp_path, conclusion):
    build = _run(BUILD, head_branch="main")
    tests = _run("Tests", conclusion=conclusion, head_branch="main")
    result = _authorize(
        tmp_path, [_build_poll(branch="main", runs=[tests])], branch="main", trigger=build
    )
    _assert_refused(result, f"latest Tests run 800 concluded {conclusion}")
    assert result.polls == 1


def test_latest_build_rerun_controls_the_outcome(tmp_path):
    """An older green Build run cannot carry a newer failed rerun."""
    older_green = _run(BUILD, id=899, run_number=6)
    newer_failed = _run(BUILD, conclusion="failure")
    result = _authorize(
        tmp_path, [_poll(older_green, newer_failed, attestation=_attestation())]
    )
    _assert_refused(result, "run 900 concluded failure")
    assert result.polls == 1


# ─── Fail-closed: no terminal decision within bounds ───────────────────────


def test_build_that_never_finishes_refuses_at_the_ceiling(tmp_path):
    result = _authorize(tmp_path, [_build_poll("in_progress")])
    _assert_refused(
        result, "did not become green within 120 minutes: Build and Push Docker Image run 900 is in_progress"
    )
    assert CEILING_SECONDS <= result.elapsed < CEILING_SECONDS + POLL_SECONDS


@pytest.mark.parametrize("status", ["queued", "waiting", "requested", "pending"])
def test_every_non_completed_status_is_waited_on_not_trusted(tmp_path, status):
    """Neither published early nor refused: the wait outlasts every such poll."""
    polls = [_build_poll(status) for _ in range(4)] + [_build_poll()]
    result = _authorize(tmp_path, polls)
    _assert_published(result)
    assert f"Build and Push Docker Image run 900 is {status}" in result.log
    assert result.polls == 5
    assert result.elapsed == 4 * POLL_SECONDS


def test_missing_build_run_refuses_after_a_short_grace(tmp_path):
    result = _authorize(tmp_path, [_poll(attestation=_attestation())])
    _assert_refused(result, "no Build run exists for it")
    assert result.polls == 10
    assert result.elapsed < 10 * POLL_SECONDS


# ─── Fail-closed: completed, green runs with the wrong evidence ────────────


@pytest.mark.parametrize(
    "poll",
    [
        pytest.param(
            _poll(_run(BUILD, head_sha=OTHER_SHA), attestation=_attestation()),
            id="build-for-another-revision",
        ),
        pytest.param(
            _build_poll(attestation=_attestation(sha=OTHER_SHA)),
            id="attestation-for-another-revision",
        ),
        pytest.param(
            _build_poll(attestation=_attestation(build_run_id=BUILD_RUN_ID + 1)),
            id="attestation-for-another-build",
        ),
        pytest.param(
            _build_poll(attestation={**_attestation(), "digests": {}}),
            id="attestation-missing-digests",
        ),
        pytest.param(_build_poll(attestation=None), id="attestation-artifact-missing"),
    ],
)
def test_green_runs_with_wrong_evidence_refuse(tmp_path, poll):
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "evidence was denied 3 times")
    assert result.polls == 3


def test_ineligible_runs_never_download_the_artifact(tmp_path):
    """The policy check runs first: an untrusted artifact never reaches disk."""
    poll = _poll(_run(BUILD, head_sha=OTHER_SHA), attestation=_attestation())
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "evidence was denied 3 times")
    assert result.count("download") == 0
    assert not any((tmp_path / "runner-temp").iterdir())


# ─── Only this repository's push runs on the branch count ──────────────────


@pytest.mark.parametrize(
    "shadow",
    [
        pytest.param(
            {"event": "pull_request", "conclusion": "action_required"},
            id="newer-pull-request-build-awaiting-approval",
        ),
        pytest.param(
            {"event": "pull_request", "status": "in_progress"}, id="newer-pull-request-build-running"
        ),
        pytest.param(
            {"head_repository": {"full_name": "fork/repo"}, "conclusion": "failure"},
            id="newer-build-from-another-repository",
        ),
        pytest.param(
            {"head_branch": "feature/x", "conclusion": "failure"}, id="newer-build-on-another-branch"
        ),
    ],
)
def test_non_matching_newer_build_does_not_shadow_the_push_build(tmp_path, shadow):
    status = shadow.pop("status", "completed")
    newer = _run(BUILD, status, id=901, run_number=8, **shadow)
    result = _authorize(tmp_path, [_build_poll(runs=[newer])])
    _assert_published(result)
    assert result.polls == 1


@pytest.mark.parametrize(
    "only",
    [
        {"event": "pull_request"},
        {"head_repository": {"full_name": "fork/repo"}},
        {"head_repository": None},
        {"head_branch": "feature/x"},
    ],
)
def test_no_matching_push_build_still_refuses(tmp_path, only):
    poll = _poll(_run(BUILD, **only), attestation=_attestation())
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "no Build run exists for it")
    assert result.count("download") == 0


def test_dev_path_ignores_the_calling_tests_run_still_in_progress(tmp_path):
    """On dev the real Tests run is listed and in progress: it is the caller."""
    caller = _run("Tests", "in_progress")
    result = _authorize(tmp_path, [_build_poll(runs=[caller])])
    _assert_published(result)
    assert result.polls == 1


# ─── The API as gh really returns it ───────────────────────────────────────


def test_newer_failed_build_on_a_later_page_refuses(tmp_path):
    green = _run(BUILD)
    newer_failed = _run(BUILD, conclusion="failure", id=901, run_number=8)
    poll = _poll(attestation=_attestation())
    poll["pages"] = [[green, _run("Tests", "in_progress")], [newer_failed]]
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "latest Build and Push Docker Image run 901 concluded failure")
    assert result.polls == 1


def test_runs_spread_across_pages_publish(tmp_path):
    poll = _poll(attestation=_attestation())
    poll["pages"] = [[_run("Tests", "in_progress")], [], [_run(BUILD)]]
    result = _authorize(tmp_path, [poll])
    _assert_published(result)


def test_empty_runs_output_refuses(tmp_path):
    poll = _build_poll()
    poll["empty"] = True
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "no Build run exists for it")


def test_malformed_runs_payload_refuses(tmp_path):
    poll = _build_poll()
    poll["runs"] = "garbage"
    result = _authorize(tmp_path, [poll])
    _assert_refused(result, "")
    assert result.polls == 1


# ─── Transient API errors are retried; persistent ones refuse ──────────────


@pytest.mark.parametrize("kind", ["ref", "runs"])
def test_a_transient_api_error_is_retried(tmp_path, kind):
    # Call 0 of "ref" is the pre-loop check; call 1 is the first poll's.
    # Two failures then success: within the 3 tries of one read.
    planned = {"ref": [1, 2], "runs": [0, 1]}[kind]
    result = _authorize(tmp_path, [_build_poll()], failures={kind: planned})
    _assert_published(result)
    assert "retrying" in result.log


@pytest.mark.parametrize("kind", ["ref", "runs"])
def test_a_persistent_api_error_refuses(tmp_path, kind):
    result = _authorize(tmp_path, [_build_poll()], failures={kind: "all"})
    _assert_refused(result, "failed 3 times")
    assert result.count("/git/ref/heads/" if kind == "ref" else "actions/runs") == 3
    assert result.count("download") == 0


# ─── The candidate is superseded: skip, never publish, never fail ──────────
# Two merges landing close together make the older candidate stale. That is
# not a failure (enhancedchannelmanager-wf6dq.32): the step ends green with a
# notice and `publishable=false`, emits no publication outputs, and the
# publish jobs are gated on `publishable == 'true'`.


def _assert_skipped_stale(result: Result):
    assert result.process.returncode == 0, result.log
    assert f"::notice title=Publication skipped: stale candidate::Candidate {SHA} is stale; refs/heads/dev is {OTHER_SHA}" in result.log
    assert "::error::" not in result.log
    assert result.outputs == {"publishable": "false"}, "a stale candidate emits nothing to publish"
    assert result.count("download") == 0


def test_candidate_superseded_while_waiting_skips(tmp_path):
    polls = [_build_poll("in_progress") for _ in range(5)]
    polls.append(_build_poll(branch_sha=OTHER_SHA))
    result = _authorize(tmp_path, polls)
    _assert_skipped_stale(result)
    assert "Candidate became stale while awaiting verification" in result.log
    assert result.polls == 5


def test_stale_candidate_skips_before_polling(tmp_path):
    result = _authorize(tmp_path, [_build_poll(branch_sha=OTHER_SHA)])
    _assert_skipped_stale(result)
    assert result.polls == 0


def test_stale_main_candidate_skips_too(tmp_path):
    trigger = _run("Tests", head_branch="main")
    result = _authorize(
        tmp_path, [_build_poll(branch_sha=OTHER_SHA)], branch="main", trigger=trigger
    )
    assert result.process.returncode == 0, result.log
    assert result.outputs == {"publishable": "false"}


def test_publish_jobs_run_only_on_a_publishable_authorization():
    jobs = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))["jobs"]
    assert (
        jobs["authorize"]["outputs"]["publishable"]
        == "${{ steps.authorize.outputs.publishable }}"
    )
    for job in ("publish-amd64", "publish-arm64", "publish-manifests"):
        assert "authorize" in str(jobs[job]["needs"])
        # No status function, so GitHub's implicit success() also applies:
        # a failed authorization still stops publication.
        assert jobs[job]["if"] == "needs.authorize.outputs.publishable == 'true'", job
    script = _authorize_script()
    # Exactly one place sets publishable=true: after every check passed.
    assert script.count('echo "publishable=true"') == 1
    assert script.index('echo "publishable=true"') > script.index("done")
    # The skip is reserved for staleness: the helper is called only where the
    # branch ref differs from the candidate.
    calls = [line.strip() for line in script.splitlines() if "skip_stale \"" in line]
    assert calls == ['skip_stale "$branch_sha"'] * 2


# ─── Static bounds ─────────────────────────────────────────────────────────


def test_ceiling_is_well_above_observed_builds_and_below_the_job_timeout():
    workflow = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    script = _authorize_script()
    ceiling = re.findall(r"^ceiling_minutes=(\d+)$", script, re.MULTILINE)
    assert ceiling == ["120"]
    assert int(ceiling[0]) * 60 >= OBSERVED_MAX_BUILD_SECONDS + 30 * 60
    # A job timeout at or below the ceiling would cut the wait short and
    # report a bare timeout instead of the ceiling's named refusal.
    assert workflow["jobs"]["authorize"]["timeout-minutes"] > int(ceiling[0])
    # The fixed poll count is gone: it, not Build, was ending the wait.
    assert "seq 1 60" not in script
    assert 'test "$attempt" = 60' not in script
