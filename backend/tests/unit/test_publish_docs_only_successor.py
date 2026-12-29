"""A dev candidate stays publishable past newer documentation-only commits.

Bead enhancedchannelmanager-fapr2. Publication used to accept only the exact
branch head. A docs-only merge builds and publishes nothing (the docs-only
lane, bead wf6dq.29), so one landing while an earlier code merge was still
being authorized made that code merge stale, and no run ever published it.

``scripts/image_publish_policy.py`` now also accepts a candidate whose
successors on ``dev`` are all documentation, judged from the GitHub compare
API (base = candidate, head = branch head) and classified by
``scripts/classify_changed_paths.py`` itself. Every check fails closed: any
doubt is a stale candidate, never a publish. These tests pin each refusal
against the dangerous input it exists to stop, and parse real compare
responses recorded from the GitHub API (``fixtures/publish_compare``).
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = Path(
    os.environ.get(
        "IMAGE_PUBLISH_POLICY_SCRIPT", ROOT / "scripts" / "image_publish_policy.py"
    )
)
RECORDED = json.loads(
    (ROOT / "backend/tests/fixtures/publish_compare/recorded_compare.json").read_text(
        encoding="utf-8"
    )
)

CANDIDATE = "a" * 40
HEAD = "d" * 40
REPOSITORY = "owner/repo"
BUILD_WORKFLOW = "Build and Push Docker Image"
DOCS_FILES = [
    {"filename": "docs/shipping.md", "status": "modified"},
    {"filename": "CHANGELOG.md", "status": "modified"},
]


@pytest.fixture(scope="module")
def policy():
    spec = importlib.util.spec_from_file_location("image_publish_policy", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _page(files=None, *, commits=(HEAD,), **overrides):
    value = {
        "status": "ahead",
        "ahead_by": len(commits),
        "behind_by": 0,
        "total_commits": len(commits),
        "base_commit": {"sha": CANDIDATE},
        "merge_base_commit": {"sha": CANDIDATE},
        "commits": [{"sha": sha} for sha in commits],
        "files": copy.deepcopy(DOCS_FILES if files is None else files),
    }
    value.update(overrides)
    return value


def _check(policy, pages, *, candidate=CANDIDATE, head=HEAD):
    return policy.validate_docs_only_successor(pages, candidate=candidate, head=head)


# ─── Accepted: a strict ancestor whose every newer change is documentation ───


def test_docs_only_successor_is_accepted(policy):
    assert _check(policy, [_page()]) == ["docs/shipping.md", "CHANGELOG.md"]


def test_several_docs_only_commits_across_pages_are_accepted(policy):
    middle = "e" * 40
    first = _page(commits=(middle,))
    first.update(ahead_by=2, total_commits=2)
    later = {key: value for key, value in first.items() if key != "files"}
    later["commits"] = [{"sha": HEAD}]
    assert _check(policy, [first, later]) == ["docs/shipping.md", "CHANGELOG.md"]


def test_inert_beads_state_counts_as_docs_only(policy):
    """The classifier's inert allowlist is honoured, not reimplemented."""
    files = DOCS_FILES + [{"filename": ".beads/issues.jsonl", "status": "modified"}]
    assert ".beads/issues.jsonl" in _check(policy, [_page(files)])


# ─── Refused: a newer change the image could depend on ───────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "backend/main.py",
        "frontend/package.json",
        "scripts/image_publish_policy.py",
        ".github/workflows/publish-images.yml",
        "README.md",
        "mkdocs.yml",
        "docs/design/evidence/stable-alpine-parity.json",
        "docs/X.MD",
        "Dockerfile",
    ],
)
def test_any_non_docs_path_refuses(policy, path):
    files = DOCS_FILES + [{"filename": path, "status": "modified"}]
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        _check(policy, [_page(files)])


def test_code_renamed_into_docs_refuses(policy):
    """The rename source is a changed path too (bead 9ogyd)."""
    files = [
        {
            "filename": "docs/legacy_auth_test_notes.md",
            "previous_filename": "backend/tests/unit/test_auth_middleware.py",
            "status": "renamed",
        }
    ]
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        _check(policy, [_page(files)])


def test_empty_file_list_refuses(policy):
    """The classifier treats an empty set as unknown; so does publication."""
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        _check(policy, [_page([])])


def test_recorded_code_range_refuses(policy):
    """Real compare of the 0236 merge range: code paths, so stale."""
    recorded = RECORDED["ahead_code"]
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        _check(policy, recorded["pages"], candidate=recorded["base"], head=recorded["head"])


def test_recorded_code_range_passes_every_structural_check(policy, monkeypatch):
    """Only the classifier refuses the real range: the structure checks accept
    the real API shape, so a docs-only range of the same shape publishes."""
    recorded = RECORDED["ahead_code"]
    monkeypatch.setattr(policy, "_classify_docs_only", lambda paths: None)
    paths = _check(
        policy, recorded["pages"], candidate=recorded["base"], head=recorded["head"]
    )
    assert "backend/main.py" in paths and len(paths) == 17


# ─── Refused: not a strict ancestor ──────────────────────────────────────────


def test_recorded_behind_refuses(policy):
    recorded = RECORDED["behind"]
    with pytest.raises(policy.PolicyError, match="status 'behind'"):
        _check(policy, recorded["pages"], candidate=recorded["base"], head=recorded["head"])


def test_recorded_identical_is_not_a_successor(policy):
    recorded = RECORDED["identical"]
    with pytest.raises(policy.PolicyError):
        _check(policy, recorded["pages"], candidate=recorded["base"], head=recorded["head"])


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"status": "diverged", "behind_by": 2}, id="diverged"),
        pytest.param({"status": "behind", "ahead_by": 0, "behind_by": 1}, id="behind"),
        pytest.param({"status": "identical", "ahead_by": 0}, id="identical"),
        pytest.param({"behind_by": 1}, id="ahead-but-behind-by-one"),
        pytest.param({"behind_by": True}, id="behind-by-boolean"),
        pytest.param({"behind_by": "0"}, id="behind-by-string"),
        pytest.param({"ahead_by": 0, "total_commits": 0}, id="ahead-by-zero"),
        pytest.param({"merge_base_commit": {"sha": "b" * 40}}, id="other-merge-base"),
        pytest.param({"base_commit": {"sha": "b" * 40}}, id="other-base"),
        pytest.param({"merge_base_commit": None}, id="no-merge-base"),
    ],
)
def test_not_a_strict_descendant_refuses(policy, overrides):
    with pytest.raises(policy.PolicyError):
        _check(policy, [_page(**overrides)])


# ─── Refused: the file or commit set is not known to be complete ─────────────


def test_recorded_response_at_the_file_cap_refuses(policy):
    recorded = RECORDED["ahead_at_file_cap_first_two_pages"]
    assert len(recorded["pages"][0]["files"]) == 300
    with pytest.raises(policy.PolicyError, match="300-file cap"):
        _check(policy, recorded["pages"], candidate=recorded["base"], head=recorded["head"])


def test_synthetic_docs_only_response_at_the_file_cap_refuses(policy):
    files = [{"filename": f"docs/page{index}.md", "status": "added"} for index in range(300)]
    with pytest.raises(policy.PolicyError, match="300-file cap"):
        _check(policy, [_page(files)])
    assert _check(policy, [_page(files[:299])])


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param([], id="no-pages"),
        pytest.param({}, id="not-a-list"),
        pytest.param(["text"], id="page-not-an-object"),
        pytest.param([{"message": "Not Found", "status": "404"}], id="error-payload"),
        pytest.param([{**_page(), "message": "Server Error"}], id="error-mixed-in"),
        pytest.param([{**_page(), "errors": []}], id="errors-key"),
        pytest.param([{key: v for key, v in _page().items() if key != "files"}], id="no-files"),
        pytest.param([_page(files="docs/shipping.md")], id="files-not-a-list"),
        pytest.param([_page(files=[{"status": "modified"}])], id="file-without-name"),
        pytest.param(
            [_page(files=[{"filename": "docs/a.md", "previous_filename": 7}])],
            id="bad-rename-source",
        ),
        pytest.param([_page(), _page()], id="files-on-a-later-page"),
        pytest.param([_page(), {"commits": "x"}], id="later-page-malformed"),
        pytest.param(
            [_page(), {**{k: v for k, v in _page().items() if k != "files"}, "message": "x"}],
            id="later-page-error",
        ),
    ],
)
def test_malformed_or_error_responses_refuse(policy, pages):
    with pytest.raises(policy.PolicyError):
        _check(policy, pages)


def test_missing_commit_page_refuses(policy):
    """ahead_by 2 but only one commit served: a page went missing."""
    page = _page()
    page.update(ahead_by=2, total_commits=2)
    with pytest.raises(policy.PolicyError, match="commit list"):
        _check(policy, [page])


def test_head_absent_from_the_commit_list_refuses(policy):
    with pytest.raises(policy.PolicyError, match="commit list"):
        _check(policy, [_page(commits=("e" * 40,))])


def test_later_page_disagreeing_on_status_refuses(policy):
    first = _page(commits=("e" * 40,))
    first.update(ahead_by=2, total_commits=2)
    later = {key: value for key, value in first.items() if key != "files"}
    later.update(commits=[{"sha": HEAD}], behind_by=1)
    with pytest.raises(policy.PolicyError):
        _check(policy, [first, later])


@pytest.mark.parametrize(
    ("candidate", "head"),
    [
        (CANDIDATE, CANDIDATE),
        ("abc", HEAD),
        (CANDIDATE, "D" * 40),
        (CANDIDATE, ""),
    ],
)
def test_malformed_or_equal_revisions_refuse(policy, candidate, head):
    with pytest.raises(policy.PolicyError):
        _check(policy, [_page()], candidate=candidate, head=head)


def test_unavailable_classifier_refuses(policy, monkeypatch, tmp_path):
    monkeypatch.setattr(policy, "CLASSIFIER", tmp_path / "missing.py")
    with pytest.raises(policy.PolicyError, match="classifier"):
        _check(policy, [_page()])


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "code_paths_changed=true\n",
        "code_paths_changed=false\ncode_paths_changed=true\n",
        "docs_paths_changed=true\n",
    ],
)
def test_classifier_output_other_than_one_false_verdict_refuses(
    policy, monkeypatch, tmp_path, stdout
):
    fake = tmp_path / "classifier.py"
    fake.write_text(f"import sys\nsys.stdout.write({stdout!r})\n", encoding="utf-8")
    monkeypatch.setattr(policy, "CLASSIFIER", fake)
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        _check(policy, [_page()])


def test_failing_classifier_refuses_even_with_a_false_verdict(policy, monkeypatch, tmp_path):
    fake = tmp_path / "classifier.py"
    fake.write_text(
        "import sys\nprint('code_paths_changed=false')\nsys.exit(3)\n", encoding="utf-8"
    )
    monkeypatch.setattr(policy, "CLASSIFIER", fake)
    with pytest.raises(policy.PolicyError, match="classifier"):
        _check(policy, [_page()])


# ─── The publish decision itself ─────────────────────────────────────────────


def _run(name):
    return {
        "id": 7,
        "name": name,
        "head_sha": CANDIDATE,
        "head_branch": "dev",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_number": 7,
        "run_attempt": 1,
        "head_repository": {"full_name": REPOSITORY},
    }


def _decision_inputs(branch="dev", **extra):
    trigger = _run("Tests")
    trigger["head_branch"] = branch
    runs = [_run("Tests"), _run(BUILD_WORKFLOW)]
    for run in runs:
        run["head_branch"] = branch
    return {
        "trigger": trigger,
        "branch_sha": HEAD,
        "runs": runs,
        "repository": REPOSITORY,
        **extra,
    }


def test_decision_accepts_a_docs_only_successor_and_names_the_candidate(policy):
    decided = policy.validate_publish_candidate(**_decision_inputs(successor_pages=[_page()]))
    assert decided == ("dev", CANDIDATE)


def test_decision_without_successor_evidence_is_still_stale(policy):
    with pytest.raises(policy.PolicyError, match="stale trigger SHA"):
        policy.validate_publish_candidate(**_decision_inputs())


def test_decision_with_a_code_successor_refuses(policy):
    files = [{"filename": "backend/main.py", "status": "modified"}]
    with pytest.raises(policy.PolicyError, match="not documentation-only"):
        policy.validate_publish_candidate(
            **_decision_inputs(successor_pages=[_page(files)])
        )


def test_main_never_accepts_a_successor(policy):
    """Release tags publish only the exact main head (see the policy docstring)."""
    with pytest.raises(policy.PolicyError, match="stale trigger SHA"):
        policy.validate_publish_candidate(
            **_decision_inputs("main", successor_pages=[_page()])
        )


def test_cli_decision_reads_the_successor_compare_file(policy, tmp_path, capsys):
    values = _decision_inputs()
    compare = tmp_path / "compare.json"
    compare.write_text(json.dumps([_page()]), encoding="utf-8")
    base = [
        "--trigger", json.dumps(values["trigger"]),
        "--branch-sha", HEAD,
        "--runs", json.dumps(values["runs"]),
        "--repository", REPOSITORY,
    ]
    assert policy.main(base) == 1
    assert policy.main([*base, "--successor-compare", str(compare)]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "branch": "dev",
        "sha": CANDIDATE,
    }
    assert policy.main([*base, "--successor-compare", str(tmp_path / "absent.json")]) == 1


def _successor_cli(policy, compare, *, branch="dev", head=HEAD):
    return policy.main(
        [
            "docs-only-successor",
            "--branch", branch,
            "--candidate", CANDIDATE,
            "--head", head,
            "--compare", str(compare),
        ]
    )


def test_successor_cli_accepts_docs_only(policy, tmp_path, capsys):
    compare = tmp_path / "compare.json"
    compare.write_text(json.dumps([_page()]), encoding="utf-8")
    assert _successor_cli(policy, compare) == 0
    assert "documentation-only" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing-file"),
        pytest.param("", id="empty-file"),
        pytest.param("{not json", id="malformed-json"),
        pytest.param(json.dumps([_page([{"filename": "backend/main.py"}])]), id="code"),
    ],
)
def test_successor_cli_refuses(policy, tmp_path, capsys, content):
    compare = tmp_path / "compare.json"
    if content is not None:
        compare.write_text(content, encoding="utf-8")
    assert _successor_cli(policy, compare) == 1
    assert "SUCCESSOR DENIED" in capsys.readouterr().err


def test_successor_cli_refuses_main(policy, tmp_path):
    compare = tmp_path / "compare.json"
    compare.write_text(json.dumps([_page()]), encoding="utf-8")
    assert _successor_cli(policy, compare, branch="main") == 1
