"""Evidence and authorization steps say why they refused.

The 0.18.2-0226 dev publish failed in Build's "Bind digests and per-SHA SCA
evidence" step. The step ran ``test "$FRONTEND_SCA" = success``, which exits 1
and prints nothing, so the log showed only the step's script body. That body
includes the text of a different, never-run error ("Missing dependency-change
verdict"), and the real cause, a failed frontend dependency scan, was misread.

Two layers hold the fix:

* **Behaviour.** The attest step's real shell, extracted from build.yml, runs
  with each scan conclusion and dependency verdict. Every refusal must print a
  ``::error::`` annotation naming the check and the value it saw.
* **Structure.** In every evidence, attestation, authorization and promotion
  step of build.yml and publish-images.yml, no precondition may exit without
  an ``::error::`` line: no bare ``test`` / ``[`` / ``[[`` statement (under
  ``set -e`` a false one ends the step silently), and every non-zero ``exit``
  or ``return`` follows an ``::error::`` echo in the same block.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
GUARDED_WORKFLOWS = ("build.yml", "publish-images.yml")

# A step is guarded when its own name or its job's name says it handles
# evidence, attestation, authorization or promotion. Matching by name, not a
# fixed list, means a new step of that kind is covered without editing this
# file.
GUARDED_NAME = re.compile(r"evidence|attest|authori[sz]|promot", re.IGNORECASE)

# Steps that must stay guarded. If one is renamed out of GUARDED_NAME's reach,
# test_known_steps_stay_guarded fails instead of the step silently dropping
# out of coverage.
REQUIRED_GUARDED = {
    ("build.yml", "attest-image-candidates", "Bind digests and per-SHA SCA evidence"),
    ("publish-images.yml", "authorize", "Require current, successful Tests and Build runs"),
    ("publish-images.yml", "publish-amd64", "Verify and promote exact candidates"),
    ("publish-images.yml", "publish-arm64", "Verify and promote exact candidates"),
}

BARE_TEST = re.compile(r"^(?:test|\[|\[\[)\s")
NONZERO_EXIT = re.compile(r"^(?:exit|return)\s+(?:[1-9]\d*|\"?\$\w+\"?)\s*(?:;.*)?$")
# A line that opens a block: the walk back from an exit stops here.
BLOCK_OPEN = re.compile(r"(?:\bthen|\belse|\bdo|\{)\s*$")


def _guarded_steps():
    for filename in GUARDED_WORKFLOWS:
        workflow = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        for job_id, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                if "run" not in step:
                    continue
                name = step.get("name", "")
                if GUARDED_NAME.search(name) or GUARDED_NAME.search(job.get("name", "")):
                    yield filename, job_id, name, step["run"]


def _statements(script: str) -> list[tuple[int, str]]:
    """Script lines that begin a shell statement, with their line numbers.

    A line after one ending in a backslash continues that statement, so it is
    not a statement of its own.
    """
    statements, continued = [], False
    for number, raw in enumerate(script.splitlines(), start=1):
        line = raw.strip()
        if line and not line.startswith("#") and not continued:
            statements.append((number, line))
        continued = raw.rstrip().endswith("\\")
    return statements


def silent_preconditions(script: str) -> list[str]:
    """Every way ``script`` can refuse without an ``::error::`` line.

    Returns one description per finding, or an empty list.
    """
    findings = []
    statements = _statements(script)
    for index, (number, line) in enumerate(statements):
        if BARE_TEST.match(line) and "::error::" not in line:
            findings.append(f"line {number}: bare check exits silently: {line}")
        if NONZERO_EXIT.match(line):
            announced = False
            for _, earlier in reversed(statements[:index]):
                if "::error::" in earlier:
                    announced = True
                    break
                if BLOCK_OPEN.search(earlier):
                    break
            if not announced:
                findings.append(f"line {number}: exits with no ::error:: before it: {line}")
    return findings


# ─── The detector itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "script",
    [
        'set -e\ntest "$X" = success\n',
        'set -e\n[ "$X" = success ]\n',
        'set -e\n[[ "$X" == success ]]\n',
        'if test "$X" != ok; then\n  echo "not ok"\n  exit 1\nfi\n',
        'check() {\n  echo "checking" >&2\n  return 1\n}\n',
        'if test "$X" != ok; then\n  exit "$code"\nfi\n',
        # An ::error:: in an earlier, closed block does not cover this one.
        'if a; then\n  echo "::error::a"\n  exit 1\nfi\nif b; then\n  exit 1\nfi\n',
    ],
    ids=["test", "bracket", "double-bracket", "exit", "return", "exit-variable", "other-block"],
)
def test_detector_flags_silent_refusals(script):
    assert silent_preconditions(script)


@pytest.mark.parametrize(
    "script",
    [
        'if test "$X" != ok; then\n  echo "::error::X is $X"\n  exit 1\nfi\n',
        'check() {\n  echo "::error::bad" >&2\n  return 1\n}\n',
        'test "$X" = ok || { echo "::error::X is $X"; exit 1; }\n',
        'echo "::notice::stale"\nexit 0\n',
        # A continuation line that happens to start with `[` is not a statement.
        'jq -n \\\n  [ "$X" ]\n',
        "# test this comment is ignored\n",
    ],
    ids=["exit", "return", "or-group", "exit-zero", "continuation", "comment"],
)
def test_detector_passes_announced_refusals(script):
    assert silent_preconditions(script) == []


# ─── The workflows ───────────────────────────────────────────────────────────


def test_known_steps_stay_guarded():
    guarded = {(filename, job, name) for filename, job, name, _ in _guarded_steps()}
    assert REQUIRED_GUARDED <= guarded, REQUIRED_GUARDED - guarded


@pytest.mark.parametrize(
    "filename,job,name,script",
    list(_guarded_steps()),
    ids=lambda value: value if isinstance(value, str) and "\n" not in value else "",
)
def test_every_guarded_refusal_names_its_cause(filename, job, name, script):
    assert silent_preconditions(script) == [], f"{filename} {job} / {name}"


# ─── The attest step's behaviour ─────────────────────────────────────────────

SHA = "a" * 40
DIGEST = "sha256:" + "d" * 64


def _attest_script() -> str:
    workflow = yaml.safe_load((WORKFLOWS / "build.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["attest-image-candidates"]["steps"]
    (step,) = [s for s in steps if s.get("name") == "Bind digests and per-SHA SCA evidence"]
    script = step["run"]
    script = script.replace("${{ github.sha }}", SHA)
    script = script.replace("${{ github.run_id }}", "4242")
    script = re.sub(r"\$\{\{ needs\.[\w-]+\.outputs\.digest \}\}", DIGEST, script)
    assert "${{" not in script, "unhandled expression in the attest step"
    return script


def _attest(tmp_path, dependency_change, frontend, backend):
    return subprocess.run(
        ["bash", "-c", _attest_script()],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "DEPENDENCY_CHANGE": dependency_change,
            "FRONTEND_SCA": frontend,
            "BACKEND_SCA": backend,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def _errors(result) -> list[str]:
    return [line for line in (result.stdout + result.stderr).splitlines() if "::error::" in line]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", ""])
def test_failed_frontend_scan_is_named(tmp_path, conclusion):
    result = _attest(tmp_path, "true", conclusion, "success")
    assert result.returncode != 0
    errors = _errors(result)
    assert any(
        "Frontend dependency scan" in e and f"'{conclusion}'" in e for e in errors
    ), errors
    assert not any("Backend" in e or "verdict" in e for e in errors), errors
    assert not (tmp_path / "candidate-attestation.json").exists()


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", ""])
def test_failed_backend_scan_is_named(tmp_path, conclusion):
    result = _attest(tmp_path, "true", "success", conclusion)
    assert result.returncode != 0
    errors = _errors(result)
    assert any(
        "Backend dependency scan" in e and f"'{conclusion}'" in e for e in errors
    ), errors
    assert not any("Frontend" in e or "verdict" in e for e in errors), errors
    assert not (tmp_path / "candidate-attestation.json").exists()


def test_both_failed_scans_are_named(tmp_path):
    result = _attest(tmp_path, "true", "failure", "cancelled")
    assert result.returncode != 0
    errors = _errors(result)
    assert any("Frontend dependency scan" in e and "'failure'" in e for e in errors), errors
    assert any("Backend dependency scan" in e and "'cancelled'" in e for e in errors), errors


@pytest.mark.parametrize("verdict", ["", "maybe", "True"])
def test_missing_dependency_verdict_is_named_with_its_value(tmp_path, verdict):
    result = _attest(tmp_path, verdict, "success", "success")
    assert result.returncode != 0
    errors = _errors(result)
    assert any("dependency-change verdict" in e and f"'{verdict}'" in e for e in errors), errors
    assert not (tmp_path / "candidate-attestation.json").exists()


@pytest.mark.parametrize(
    "dependency_change,frontend,backend",
    [("true", "success", "success"), ("false", "skipped", "skipped"), ("false", "failure", "success")],
)
def test_passing_preconditions_attest(tmp_path, dependency_change, frontend, backend):
    """A run with no dependency change does not need the scans (unchanged)."""
    result = _attest(tmp_path, dependency_change, frontend, backend)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _errors(result) == []
    attestation = json.loads((tmp_path / "candidate-attestation.json").read_text())
    assert attestation["sha"] == SHA
    assert attestation["dependency_change"] is (dependency_change == "true")
    assert attestation["frontend_sca"] == frontend
    assert attestation["backend_sca"] == backend
    assert set(attestation["digests"].values()) == {DIGEST}
