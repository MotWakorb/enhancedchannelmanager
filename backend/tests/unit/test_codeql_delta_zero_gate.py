"""The CodeQL delta-zero gate reads a full analysis of the current commit.

Bead enhancedchannelmanager-j14yr. PRs #1227 and #1278 passed the gate while
their post-merge dev scans raised critical/high alerts. The PR analyses were
diff-informed: codeql-action restricted the queries to the PR's changed lines
and dropped every other result before upload (PR python result counts of 0-3
against about 800 on dev). Two policies are pinned here:

* ``.github/workflows/build.yml``: the ``codeql-analysis`` job turns
  diff-informed analysis off for every language and asserts at run time that
  it stayed off, and the gate runs on pull requests and on dev pushes.
* ``scripts/codeql_delta_zero.py``: every branch that cannot prove a clean
  analysis of THIS commit fails closed.

The analyses fixture is a recorded response of this repository's API for
``refs/pull/1312/merge`` (trimmed to its documented fields). Alert objects are
built here with the field paths of real alerts from this repository's
``refs/heads/dev``, read on 2026-12-30; no real alert's location is copied.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "codeql_delta_zero.py"
BUILD = ROOT / ".github" / "workflows" / "build.yml"
WORKFLOWS = ROOT / ".github" / "workflows"
FIXTURES = ROOT / "backend" / "tests" / "fixtures" / "codeql_delta_zero"

# The codeql-action commit whose source was read to find the switch:
# src/feature-flags.ts maps Feature.DiffInformedQueries to
# CODEQL_ACTION_DIFF_INFORMED_QUERIES, and getOfflineValue returns false for
# the value "false" before consulting the GitHub API. A pin bump must re-read
# that file and then update this constant.
AUDITED_CODEQL_ACTION_SHA = "ff2f1c621b7f889edc0d3c761ac2e6a3f8cdb0dd"
DIFF_INFORMED_SWITCH = "CODEQL_ACTION_DIFF_INFORMED_QUERIES"

REPO = "example-owner/example-repo"
SHA = "1004ec9e0233fd5587d155d9573ec356b639a9ab"  # PR #1312's last merge commit
OLDER_SHA = "534d4403a3241febc73a965675cce80ea42d2aca"  # its previous one
NEW_SHA = "a" * 40


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("codeql_delta_zero", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["codeql_delta_zero"] = module
    spec.loader.exec_module(module)
    return module


def _workflow() -> dict:
    return yaml.safe_load(BUILD.read_text(encoding="utf-8"))


def _codeql_job() -> dict:
    return _workflow()["jobs"]["codeql-analysis"]


def _step_index(steps: list[dict], predicate) -> int:
    matches = [index for index, step in enumerate(steps) if predicate(step)]
    assert len(matches) == 1, f"expected exactly one matching step, found {matches}"
    return matches[0]


def _recorded_analyses() -> list[dict]:
    return json.loads((FIXTURES / "analyses_pr1312_merge_ref.json").read_text(encoding="utf-8"))


def _alert(number, *, sha=SHA, category="/language:python", state="open", severity=None):
    return {
        "number": number,
        "state": state,
        "created_at": "2026-12-30T09:27:30Z",
        "rule": {"id": "py/example-rule", "security_severity_level": severity, "severity": "error"},
        "most_recent_instance": {
            "ref": "refs/pull/1312/merge",
            "commit_sha": sha,
            "category": category,
            "state": state,
            "location": {"path": "backend/example.py", "start_line": 1, "end_line": 1},
        },
    }


def _analysis(sha, results, *, category="/language:python", created="2026-12-30T09:26:53Z", error=""):
    return {
        "id": 1,
        "commit_sha": sha,
        "category": category,
        "created_at": created,
        "results_count": results,
        "error": error,
    }


class FakeApi:
    """Answers the two endpoints the gate reads from canned sequences.

    Each argument is a list of successive responses; the last one repeats.
    """

    def __init__(self, analyses, alerts=None):
        self.analyses = list(analyses)
        self.alerts = list(alerts) if alerts is not None else [[]]
        self.calls: list[str] = []

    @staticmethod
    def _next(seq):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def __call__(self, path, paginate):
        self.calls.append(path)
        if "/code-scanning/analyses" in path:
            value = self._next(self.analyses)
        elif "/code-scanning/alerts" in path:
            assert paginate, "alerts must be read with --paginate"
            assert "state=" not in path, "a state filter hides dismissed alerts that did pin"
            value = self._next(self.alerts)
        else:
            raise AssertionError(path)
        if isinstance(value, Exception):
            raise value
        return value


def _run(gate, api, *, mode="pr", sha=SHA, language="python", ref="refs/pull/1312/merge"):
    lines: list[str] = []
    sleeps: list[float] = []
    ctx = gate.Context(repository=REPO, language=language, expected_sha=sha, ref=ref, mode=mode)
    code = gate.evaluate(ctx, fetch=api, sleep=sleeps.append, out=lines.append)
    return code, "\n".join(lines), sleeps


# ─── Workflow policy ──────────────────────────────────────────────────────


class TestDiffInformedAnalysisStaysOff:
    def test_codeql_job_turns_the_switch_off_for_every_language(self):
        job = _codeql_job()
        env = job.get("env") or {}
        assert env.get(DIFF_INFORMED_SWITCH) == "false", (
            f"codeql-analysis must set {DIFF_INFORMED_SWITCH}: 'false' at job level so "
            "init and analyze both run a full analysis on pull requests. Without it "
            "PR alerts outside changed lines are dropped and the delta-zero gate passes."
        )
        languages = job["strategy"]["matrix"]["language"]
        assert set(languages) == {"python", "javascript-typescript"}

    def test_nothing_overrides_the_switch(self):
        workflow = _workflow()
        assert DIFF_INFORMED_SWITCH not in (workflow.get("env") or {})
        for index, step in enumerate(_codeql_job()["steps"]):
            assert DIFF_INFORMED_SWITCH not in (step.get("env") or {}), (
                f"step {index} overrides {DIFF_INFORMED_SWITCH}"
            )

    def test_every_codeql_init_in_the_repository_runs_with_the_switch_off(self):
        found = []
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            jobs = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("jobs") or {}
            for job_id, job in jobs.items():
                for step in (job or {}).get("steps") or []:
                    if str(step.get("uses", "")).startswith("github/codeql-action/init@"):
                        found.append((path.name, job_id))
                        assert (job.get("env") or {}).get(DIFF_INFORMED_SWITCH) == "false", (
                            f"{path.name}:{job_id} runs CodeQL init with diff-informed analysis on"
                        )
        assert found == [("build.yml", "codeql-analysis")]

    def test_codeql_action_pin_is_the_audited_commit(self):
        uses = [
            step["uses"]
            for step in _codeql_job()["steps"]
            if str(step.get("uses", "")).startswith("github/codeql-action/")
        ]
        assert len(uses) == 3
        for value in uses:
            assert value.split("@", 1)[1].split()[0] == AUDITED_CODEQL_ACTION_SHA, (
                f"{value}: the codeql-action pin moved. Read src/feature-flags.ts at the "
                f"new commit, confirm {DIFF_INFORMED_SWITCH}=false still disables "
                "diff-informed analysis, then update AUDITED_CODEQL_ACTION_SHA."
            )


class TestRuntimeAssertion:
    def _step(self):
        steps = _codeql_job()["steps"]
        index = _step_index(steps, lambda s: s.get("name") == "Assert the analysis was not diff-informed")
        analyze = _step_index(steps, lambda s: s.get("id") == "analyze")
        gate = _step_index(steps, lambda s: s.get("id") == "delta_zero")
        assert analyze < index < gate, "the assertion must sit between analyze and the gate"
        step = steps[index]
        assert not step.get("continue-on-error")
        assert step["if"] == "needs.detect.outputs.code_paths_changed != 'false'"
        return step

    def _run(self, tmp_path, *, with_file):
        if with_file:
            (tmp_path / "pr-diff-range.json").write_text("[]", encoding="utf-8")
        env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path)}
        return subprocess.run(
            ["bash", "-c", self._step()["run"]], env=env, capture_output=True, text=True, check=False
        )

    def test_fails_when_the_diff_range_file_exists(self, tmp_path):
        result = self._run(tmp_path, with_file=True)
        assert result.returncode == 1
        assert "::error::" in result.stdout and "diff-informed" in result.stdout

    def test_passes_when_it_does_not(self, tmp_path):
        result = self._run(tmp_path, with_file=False)
        assert result.returncode == 0, result.stdout + result.stderr


class TestGateStepWiring:
    def _step(self):
        steps = _codeql_job()["steps"]
        return steps[_step_index(steps, lambda s: s.get("id") == "delta_zero")]

    def test_runs_the_script_and_is_not_softened(self):
        step = self._step()
        assert step["run"].strip() == "python3 scripts/codeql_delta_zero.py"
        assert not step.get("continue-on-error")

    def test_pins_to_this_runs_commit(self):
        assert self._step()["env"]["EXPECTED_SHA"] == "${{ github.sha }}"

    def test_runs_on_pull_requests_and_dev_pushes(self):
        condition = self._step()["if"]
        assert "github.event_name == 'pull_request'" in condition
        assert "github.event_name == 'push' && github.ref == 'refs/heads/dev'" in condition
        env = self._step()["env"]
        assert "refs/pull/{0}/merge" in env["REF"]
        assert env["GATE_MODE"] == "${{ github.event_name == 'pull_request' && 'pr' || 'post-merge' }}"


# ─── Gate script behaviour ────────────────────────────────────────────────


class TestAnalysisPin:
    def test_recorded_response_finds_the_current_commits_analysis(self, gate):
        api = FakeApi([_recorded_analyses()], [[_alert(1, severity="note")]])
        code, out, _ = _run(gate, api)
        assert code == 0, out
        assert "results=1" in out

    def test_recorded_clean_language_passes_on_zero_results(self, gate):
        api = FakeApi([_recorded_analyses()])
        code, out, _ = _run(gate, api, language="javascript-typescript")
        assert code == 0
        assert "reports 0 results" in out
        assert not any("/alerts" in call for call in api.calls)

    def test_an_analysis_of_another_commit_is_never_accepted(self, gate):
        # The recorded ref holds analyses of two older merge commits; neither
        # may stand in for the commit this run analysed.
        api = FakeApi([_recorded_analyses()])
        code, out, sleeps = _run(gate, api, sha=NEW_SHA)
        assert code == 1
        assert "::error::No CodeQL analysis of commit" in out
        assert sleeps == list(gate.ANALYSIS_WAITS)

    def test_no_analysis_yet_then_found(self, gate):
        api = FakeApi([gate.NotFound("HTTP 404"), [], [_analysis(SHA, 0)]])
        code, _, sleeps = _run(gate, api)
        assert code == 0
        assert sleeps == [10, 20]

    def test_no_analysis_ever_fails_closed(self, gate):
        api = FakeApi([gate.NotFound("HTTP 404")])
        code, _, _ = _run(gate, api)
        assert code == 1

    def test_other_languages_analysis_of_this_commit_is_not_accepted(self, gate):
        api = FakeApi([[_analysis(SHA, 0, category="/language:javascript-typescript")]])
        code, _, _ = _run(gate, api)
        assert code == 1

    def test_analysis_reporting_an_error_fails(self, gate):
        api = FakeApi([[_analysis(SHA, 0, error="SARIF processing failed")]])
        code, out, _ = _run(gate, api)
        assert code == 1
        assert "reports an error" in out

    @pytest.mark.parametrize("value", [None, "5", -1, True])
    def test_unreadable_results_count_is_an_api_error(self, gate, value):
        api = FakeApi([[_analysis(SHA, value)]])
        with pytest.raises(gate.ApiError):
            _run(gate, api)

    def test_api_error_on_analyses_is_raised_not_read_as_empty(self, gate):
        api = FakeApi([gate.ApiError("HTTP 502")])
        with pytest.raises(gate.ApiError):
            _run(gate, api)


class TestAlertPinning:
    def test_results_that_never_pin_fail_closed(self, gate):
        stale = [_alert(1, sha=OLDER_SHA, severity="critical")]
        api = FakeApi([[_analysis(SHA, 3)]], [stale])
        code, out, sleeps = _run(gate, api)
        assert code == 1
        assert "none of them pinned" in out
        assert sleeps == list(gate.ALERT_WAITS)

    def test_other_languages_alerts_on_the_same_commit_do_not_count_as_pinned(self, gate):
        # Both matrix legs analyse the same merge commit.
        js = [_alert(1, category="/language:javascript-typescript")]
        api = FakeApi([[_analysis(SHA, 1)]], [js])
        code, _, _ = _run(gate, api)
        assert code == 1

    def test_dismissed_alerts_count_as_pinned(self, gate):
        alerts = [_alert(1, state="dismissed", severity="critical"), _alert(2, severity="medium")]
        api = FakeApi([[_analysis(SHA, 2)]], [alerts])
        code, out, _ = _run(gate, api)
        assert code == 0, out

    def test_waits_for_alerts_to_catch_up(self, gate):
        api = FakeApi([[_analysis(SHA, 1)]], [[], [], [_alert(1, severity="high")]])
        code, out, sleeps = _run(gate, api)
        assert code == 1
        assert sleeps == [10, 20]
        assert "1 open HIGH/CRITICAL" in out

    def test_partial_pinning_warns_and_decides_on_what_pinned(self, gate):
        api = FakeApi([[_analysis(SHA, 3)]], [[_alert(1, severity="low")]])
        code, out, _ = _run(gate, api)
        assert code == 0
        assert "::warning::1 alerts pinned for 3 results" in out

    def test_api_error_on_alerts_is_raised(self, gate):
        api = FakeApi([[_analysis(SHA, 1)]], [gate.ApiError("HTTP 500")])
        with pytest.raises(gate.ApiError):
            _run(gate, api)


class TestSeverityDecision:
    @pytest.mark.parametrize("severity", ["high", "critical"])
    def test_open_high_or_critical_fails(self, gate, severity):
        api = FakeApi([[_analysis(SHA, 2)]], [[_alert(7, severity=severity), _alert(8)]])
        code, out, _ = _run(gate, api)
        assert code == 1
        assert f"alert #7 [{severity}]" in out
        assert "#8" not in out

    @pytest.mark.parametrize("state", ["dismissed", "fixed"])
    def test_closed_high_does_not_fail(self, gate, state):
        api = FakeApi([[_analysis(SHA, 1)]], [[_alert(7, state=state, severity="critical")]])
        code, _, _ = _run(gate, api)
        assert code == 0

    def test_post_merge_open_critical_fails_with_dev_guidance(self, gate):
        api = FakeApi([[_analysis(SHA, 1)]], [[_alert(9, severity="critical")]])
        code, out, _ = _run(gate, api, mode="post-merge", ref="refs/heads/dev")
        assert code == 1
        assert "dev after this merge" in out
        assert "When the post-merge check fires" in out


class TestPostMergeSupersession:
    def test_newer_dev_analysis_hands_over_the_decision(self, gate):
        ours = _analysis(SHA, 1)
        newer = _analysis(NEW_SHA, 1, created="2026-12-30T10:00:00Z")
        api = FakeApi([[ours, newer]], [[_alert(1, sha=NEW_SHA, severity="critical")]])
        code, out, _ = _run(gate, api, mode="post-merge", ref="refs/heads/dev")
        assert code == 0
        assert "::notice::dev has moved on" in out

    def test_without_a_newer_analysis_unpinned_results_fail(self, gate):
        api = FakeApi([[_analysis(SHA, 1)]], [[_alert(1, sha=OLDER_SHA)]])
        code, _, _ = _run(gate, api, mode="post-merge", ref="refs/heads/dev")
        assert code == 1

    def test_pull_requests_never_hand_over(self, gate):
        ours = _analysis(SHA, 1)
        newer = _analysis(NEW_SHA, 1, created="2026-12-30T10:00:00Z")
        api = FakeApi([[ours, newer]], [[]])
        code, _, _ = _run(gate, api, mode="pr")
        assert code == 1


class TestPagination:
    def test_pages_are_concatenated(self, gate):
        assert gate.decode_pages('[{"a":1}]\n[{"a":2}][]', "p") == [{"a": 1}, {"a": 2}]

    @pytest.mark.parametrize("text", ["", "   ", "[{", '[1]{"a":1}'])
    def test_malformed_output_is_an_api_error(self, gate, text):
        with pytest.raises(gate.ApiError):
            gate.decode_pages(text, "p")


# ─── The real entry point, with a stand-in `gh` on PATH ───────────────────


def _fake_gh(tmp_path: Path, body: str) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": REPO,
        "LANGUAGE": "python",
        "EXPECTED_SHA": SHA,
        "REF": "refs/pull/1312/merge",
        "GATE_MODE": "pr",
    }


def _main(env):
    return subprocess.run(
        [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False, timeout=60
    )


class TestEntryPoint:
    def test_gh_failure_fails_closed(self, tmp_path):
        env = _fake_gh(tmp_path, 'echo "gh: Server Error (HTTP 502)" >&2\nexit 1\n')
        result = _main(env)
        assert result.returncode == 1
        assert "::error::GitHub API error, failing closed" in result.stdout

    def test_non_json_fails_closed(self, tmp_path):
        env = _fake_gh(tmp_path, 'echo "<html>rate limited</html>"\n')
        result = _main(env)
        assert result.returncode == 1
        assert "failing closed" in result.stdout

    def test_clean_analysis_of_this_commit_passes(self, tmp_path):
        payload = json.dumps([_analysis(SHA, 0)])
        env = _fake_gh(tmp_path, f"cat <<'JSON'\n{payload}\nJSON\n")
        result = _main(env)
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize(
        "name,value",
        [("EXPECTED_SHA", ""), ("EXPECTED_SHA", "abc123"), ("GATE_MODE", "push"), ("REF", "")],
    )
    def test_bad_environment_fails_closed(self, tmp_path, name, value):
        env = _fake_gh(tmp_path, "exit 0\n")
        env[name] = value
        result = _main(env)
        assert result.returncode == 1
        assert "Failing closed" in result.stdout
