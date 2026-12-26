"""The docs-only CI lane (bead enhancedchannelmanager-wf6dq.29).

A change confined to the audited docs allowlist (see
``scripts/classify_changed_paths.py``) skips the image builds and the full
backend, frontend and MCP suites, and runs only what can break: every backend
test that reads an allowlisted path (the ``docs_content`` marker) and the
strict mkdocs build.

The lane is only safe while the marked set is complete. These tests pin the
three things that keep it complete:

* ``tests/_docs_lane_guard.py`` watches every file open and directory listing
  a backend test makes (a ``sys.addaudithook`` hook) and fails any unmarked
  test that touches an allowlisted docs path. It runs in every backend run,
  so a new doc-reading test without the marker goes red on its own PR.
* No frontend or MCP test reads an allowlisted path, which is why the lane
  runs neither suite. A static scan below fails when that changes.
* The workflow runs exactly ``-m docs_content`` in the lane, keeps every
  required context, and never publishes an image for a docs-only merge.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND = REPO_ROOT / "backend"
TEST_WORKFLOW = REPO_ROOT / ".github/workflows/test.yml"
DOCS_LANE = (
    "needs.detect.outputs.code_paths_changed == 'false' "
    "&& needs.detect.outputs.docs_paths_changed != 'false'"
)


def _jobs():
    return yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


# --- The runtime guard -------------------------------------------------------


def test_guard_plugin_is_active_in_this_run(request):
    """The guard only protects the lane if it loads in every backend run."""
    assert request.config.pluginmanager.hasplugin("ecm_docs_lane_guard")


def test_docs_content_marker_is_registered(request):
    """--strict-markers rejects an unregistered marker. The guard registers it
    at configure time, so backend/pytest.ini (inventoried by the application
    seal) does not change."""
    markers = request.config.getini("markers")
    assert any(line.startswith("docs_content:") for line in markers)
    assert "--strict-markers" in (BACKEND / "pytest.ini").read_text(encoding="utf-8")


SAMPLE_TESTS = {
    "test_sample.py": '''
        import os
        import pathlib
        import pytest

        ROOT = pathlib.Path(os.environ["ECM_DOCS_LANE_ROOT"])

        def test_unmarked_open():
            (ROOT / "docs/user_guide/page.md").read_text()

        @pytest.mark.docs_content
        def test_marked_open():
            (ROOT / "docs/user_guide/page.md").read_text()

        def test_unmarked_changelog():
            (ROOT / "CHANGELOG.md").read_bytes()

        def test_unmarked_listing():
            os.listdir(ROOT / "docs/user_guide")

        def test_unmarked_glob():
            list((ROOT / "docs").rglob("*.md"))

        def test_unmarked_exists():
            assert (ROOT / "docs/runbooks/r.md").exists()

        def test_unmarked_is_file():
            assert os.path.isfile(ROOT / "docs/index.md")

        def test_unmarked_evidence_is_not_docs_lane():
            (ROOT / "docs/design/evidence/x.json").read_text()

        def test_unmarked_mkdocs_is_not_docs_lane():
            (ROOT / "mkdocs.yml").read_text()

        def test_unmarked_unrelated():
            (ROOT / "other.txt").read_text()

        @pytest.fixture
        def page():
            return (ROOT / "docs/runbooks/r.md").read_text()

        def test_unmarked_fixture_read(page):
            assert page
    ''',
    "test_module_level.py": '''
        import os
        import pathlib

        TEXT = (pathlib.Path(os.environ["ECM_DOCS_LANE_ROOT"]) / "docs/index.md").read_text()

        def test_uses_module_text():
            assert TEXT
    ''',
    "test_module_marked.py": '''
        import os
        import pathlib
        import pytest

        pytestmark = pytest.mark.docs_content
        TEXT = (pathlib.Path(os.environ["ECM_DOCS_LANE_ROOT"]) / "docs/index.md").read_text()

        def test_uses_module_text():
            assert TEXT
    ''',
}


@pytest.fixture(scope="module")
def guarded_run(tmp_path_factory):
    """Run a throwaway suite under the guard and return its per-test outcomes."""
    root = tmp_path_factory.mktemp("guarded")
    for rel in (
        "docs/user_guide/page.md", "docs/index.md", "docs/runbooks/r.md",
        "docs/design/evidence/x.json", "CHANGELOG.md", "mkdocs.yml", "other.txt",
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    cases = root / "cases"
    cases.mkdir()
    for name, body in SAMPLE_TESTS.items():
        (cases / name).write_text(textwrap.dedent(body), encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = dict(os.environ)
    env["ECM_DOCS_LANE_ROOT"] = str(root)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(BACKEND), env.get("PYTHONPATH")]))
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests._docs_lane_guard",
         "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:cov",
         "--strict-markers", "-rA", "-q", "--rootdir", str(root),
         "-c", str(root / "pytest.ini"), str(cases)],
        cwd=root, env=env, capture_output=True, text=True, check=False, timeout=300,
    )
    outcomes = {}
    for line in result.stdout.splitlines():
        match = re.match(r"^(PASSED|FAILED|ERROR) cases/(\S+)", line)
        if match:
            # A test that passes its call and errors in teardown is listed
            # twice; the error is the verdict.
            outcomes[match.group(2)] = (
                "ERROR" if outcomes.get(match.group(2)) == "ERROR" else match.group(1)
            )
    return outcomes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("test_id", "expected"),
    [
        ("test_sample.py::test_unmarked_open", "ERROR"),
        ("test_sample.py::test_marked_open", "PASSED"),
        ("test_sample.py::test_unmarked_changelog", "ERROR"),
        ("test_sample.py::test_unmarked_listing", "ERROR"),
        ("test_sample.py::test_unmarked_glob", "ERROR"),
        ("test_sample.py::test_unmarked_exists", "ERROR"),
        ("test_sample.py::test_unmarked_is_file", "ERROR"),
        ("test_sample.py::test_unmarked_evidence_is_not_docs_lane", "PASSED"),
        ("test_sample.py::test_unmarked_mkdocs_is_not_docs_lane", "PASSED"),
        ("test_sample.py::test_unmarked_unrelated", "PASSED"),
        ("test_sample.py::test_unmarked_fixture_read", "ERROR"),
        ("test_module_level.py::test_uses_module_text", "ERROR"),
        ("test_module_marked.py::test_uses_module_text", "PASSED"),
    ],
)
def test_guard_fails_exactly_the_unmarked_doc_readers(guarded_run, test_id, expected):
    outcomes, output = guarded_run
    assert outcomes.get(test_id) == expected, output


def test_guard_failure_names_the_marker_and_the_path(guarded_run):
    _outcomes, output = guarded_run
    assert "docs_content" in output
    assert "docs/user_guide/page.md" in output


# --- Frontend and MCP tests read no allowlisted docs -------------------------

# A docs path in a frontend or MCP test is only harmless while nothing reads
# it. Comments are stripped before scanning; what remains must be one of
# these reviewed message strings, or the docs lane must be extended to run
# that suite. Keys are (file, referenced path).
REVIEWED_NON_READING_REFERENCES = {
    ("frontend/src/cssAudits/sharedClassChunkLeak.audit.test.ts", "docs/css_guidelines.md"):
        "named in assertion failure messages only; the audit reads frontend/src",
    ("mcp-server/tests/test_2uwi3_group_ref_error_propagation.py", "docs/style_guide.md"):
        "part of an expected backend error string; no file is opened",
    ("mcp-server/tests/test_vphun_cloud_target_write_refusal.py", "docs/api.md"):
        "named in the module docstring only; no file is opened",
    ("frontend/src/services/httpClient.test.ts", "docs/style_guide.md"):
        "part of a recorded backend regex-lint 422 message; no file is opened",
    ("frontend/src/components/settings/NormalizationEngineSection.saveError.test.tsx",
     "docs/style_guide.md"):
        "part of a recorded backend regex-lint 422 message; no file is opened",
}
_DOCS_REFERENCE = re.compile(
    r"""(?<![\w./-])(?:\.\./)*(docs/[\w./-]*|CHANGELOG\.md)|['"`](docs)['"`]"""
)


def _strip_comments(path: Path) -> list[str]:
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(("//", "/*", "*", "#")):
            continue
        if path.suffix == ".py":
            line = line.split(" # ", 1)[0]
        else:
            line = re.split(r"\s//\s", line, maxsplit=1)[0]
        lines.append(line)
    return lines


def _frontend_and_mcp_test_files():
    frontend = [
        path for path in (REPO_ROOT / "frontend").rglob("*")
        if path.is_file()
        and "node_modules" not in path.parts
        and "dist" not in path.parts
        and re.search(r"\.(test|spec|audit)\.(ts|tsx|js|mjs)$|^vitest\.config\.ts$", path.name)
    ]
    mcp = sorted((REPO_ROOT / "mcp-server/tests").rglob("*.py"))
    return sorted(frontend) + mcp


def test_no_frontend_or_mcp_test_reads_allowlisted_docs():
    found = {}
    for path in _frontend_and_mcp_test_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for line in _strip_comments(path):
            for match in _DOCS_REFERENCE.finditer(line):
                reference = match.group(1) or match.group(2)
                found[(rel, reference)] = line.strip()
    unreviewed = {key: line for key, line in found.items()
                  if key not in REVIEWED_NON_READING_REFERENCES}
    assert unreviewed == {}, (
        "a frontend or MCP test now names a docs path outside a comment. The "
        "docs-only lane does not run those suites, so a docs change could break "
        "this test without CI noticing. Either confirm it opens nothing and add "
        "it to REVIEWED_NON_READING_REFERENCES, or extend the lane in "
        ".github/workflows/test.yml to run it."
    )
    stale = set(REVIEWED_NON_READING_REFERENCES) - set(found)
    assert stale == set(), f"reviewed references no longer present: {stale}"


def test_static_scan_sees_a_read(tmp_path):
    """The scan above must be able to fail: a real read is detected."""
    sample = tmp_path / "x.test.ts"
    sample.write_text(
        "// see docs/ignored.md\n"
        "const t = fs.readFileSync(path.join(root, 'docs', 'a.md'))\n"
        "const u = fs.readFileSync('../docs/user_guide/b.md')\n",
        encoding="utf-8",
    )
    refs = [m.group(1) or m.group(2)
            for line in _strip_comments(sample) for m in _DOCS_REFERENCE.finditer(line)]
    assert refs == ["docs", "docs/user_guide/b.md"]


# --- The workflow runs the lane, and only the lane ---------------------------


def _backend_step(name_fragment):
    steps = [step for step in _jobs()["backend"]["steps"]
             if name_fragment in step.get("name", "")]
    assert len(steps) == 1, name_fragment
    return steps[0]


def test_backend_job_runs_exactly_the_marked_set_in_the_docs_lane():
    step = _backend_step("doc-content tests")
    assert step["if"] == DOCS_LANE
    command = " ".join(step["run"].split())
    assert "python -m pytest" in command
    assert "-m docs_content" in command
    # Coverage over a few dozen tests would fail the whole-tree threshold.
    assert "--no-cov" in command
    # addopts stays in force, so tests/e2e stays ignored.
    assert "-o addopts" not in command and "-c " not in command
    assert step.get("working-directory") == "backend"


def test_full_suite_never_runs_in_the_docs_lane():
    step = _backend_step("Run pytest")
    assert step["if"] == "needs.detect.outputs.code_paths_changed != 'false'"
    assert "-m docs_content" not in step["run"]


def test_docs_lane_builds_the_site_strictly():
    steps = _jobs()["docs-link-check"]["steps"]
    build = [step for step in steps if step.get("id") == "mkdocs"]
    assert len(build) == 1
    assert "mkdocs build --strict" in build[0]["run"]
    assert f"({DOCS_LANE})" in build[0]["if"]


def test_docs_only_merge_publishes_no_image():
    """A docs-only merge builds no image, so it must not ask for publication.

    Without this the publish workflow waits for an attestation that never
    comes and fails the dev Tests run."""
    job = _jobs()["publish-verified-dev-images"]
    assert "detect" in job["needs"]
    assert job["if"].endswith("&& needs.detect.outputs.code_paths_changed != 'false'")
