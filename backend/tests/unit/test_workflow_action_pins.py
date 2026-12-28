"""Every remote action a workflow or local action uses is pinned by commit SHA.

Bead enhancedchannelmanager-00u4b: some workflows still named actions by tag
(``rtCamp/action-slack-notify@v2``, ``actions/checkout@v6``, ...). A tag can be
moved to any commit by whoever controls the action's repository, so the code a
job runs could change with no change here. scripts/check_mcp_supply_chain.py
already refused tag refs, but only in build.yml, publish-images.yml and
release-cut-gate.yml. This test holds every workflow and every local composite
action to the same rule. First-party ``actions/*`` are not exempt: the repo
already SHA-pins them in the image workflows and test_workflow_lint_ci.py and
test_browser_specs_ci.py require it.

The rule, read from the parsed YAML (any ``uses`` key, so job-level reusable
workflows and composite-action steps are covered):

* ``./...`` (a local action or reusable workflow) is exempt: it is this tree;
* ``docker://image`` must carry an ``@sha256:<64 hex>`` digest;
* anything else (``owner/repo[/path]@ref``) must name a full 40-character
  lowercase commit SHA, and its line must end with a ``# vX.Y.Z`` comment that
  says which release that SHA is;
* every line pinning one ``owner/repo@sha`` names the same release.

Bead enhancedchannelmanager-ffarr made the comment the full release, not a
major such as ``# v6``. That is the form Dependabot can maintain: it rewrites
the comment only when the comment ends with a tag of the old SHA, and a
floating major tag has moved on by the time an update exists. It replaces the
version inside the comment and keeps the ``# v``, so a bumped line still
passes here.

To pin or bump an action, resolve the release tag to its commit
(``gh api repos/<owner>/<repo>/commits/<tag> --jq .sha``) and write
``uses: <owner>/<repo>@<sha> # v<X.Y.Z>``. To find the exact release of a
pinned SHA, list the tags that point at it:
``git ls-remote --tags https://github.com/<owner>/<repo>.git | grep <sha>``.

Run: python -m pytest --no-cov tests/unit/test_workflow_action_pins.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
GITHUB_DIR = ROOT / ".github"

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_DOCKER_DIGEST = re.compile(r"docker://[^@\s]+@sha256:[0-9a-f]{64}")
_VERSION_COMMENT = re.compile(r"#\s*(?P<version>v\d+\.\d+\.\d+)\s*$")


def _yaml_files(github_dir: Path) -> list[Path]:
    files = [
        *(github_dir / "workflows").glob("*.yml"),
        *(github_dir / "workflows").glob("*.yaml"),
        *(github_dir / "actions").glob("*/action.yml"),
        *(github_dir / "actions").glob("*/action.yaml"),
    ]
    return sorted(files)


def _uses_values(node) -> list[str]:
    """Every string under a ``uses`` key, at any depth."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_uses_values(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_uses_values(item))
    return found


def pin_violation(reference: str) -> str | None:
    """Why ``reference`` is not an immutable pin, or None when it is."""
    reference = reference.strip()
    if reference.startswith("./"):
        return None
    if reference.startswith("docker://"):
        if _DOCKER_DIGEST.fullmatch(reference):
            return None
        return "docker action without an @sha256 digest"
    target, separator, revision = reference.rpartition("@")
    if not separator or not target:
        return "remote action without a ref"
    if not _FULL_SHA.fullmatch(revision):
        return f"ref {revision!r} is not a full 40-character commit SHA"
    return None


def _uses_lines(text: str, reference: str) -> list[str]:
    pattern = re.compile(
        r"^\s*(?:-\s*)?uses:\s*[\"']?" + re.escape(reference) + r"[\"']?(\s.*)?$"
    )
    return [line for line in text.splitlines() if pattern.match(line)]


def _line_violations(text: str, reference: str) -> list[str]:
    """The lines naming ``reference`` must exist and carry a version comment."""
    lines = _uses_lines(text, reference)
    if not lines:
        return [f"{reference}: no `uses:` line found to carry its version comment"]
    return [
        f"{reference}: missing `# vX.Y.Z` comment on {line.strip()!r}"
        for line in lines
        if not _VERSION_COMMENT.search(line)
    ]


def violations(github_dir: Path) -> list[str]:
    problems: list[str] = []
    for path in _yaml_files(github_dir):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(github_dir).as_posix()
        references = _uses_values(yaml.safe_load(text))
        for reference in references:
            why = pin_violation(reference)
            if why:
                problems.append(f"{name}: {reference}: {why}")
        # Each distinct pinned reference once: _line_violations checks every
        # line that names it.
        for reference in dict.fromkeys(references):
            if pin_violation(reference) is None and not reference.startswith(
                ("./", "docker://")
            ):
                problems.extend(f"{name}: {p}" for p in _line_violations(text, reference))
    return problems


def _repository_pin(reference: str) -> str:
    """``owner/repo@sha`` for any ``owner/repo[/path]@sha`` reference, so
    ``actions/cache/restore`` and ``actions/cache/save`` count as one pin."""
    target, _, revision = reference.rpartition("@")
    return "/".join(target.split("/")[:2]) + "@" + revision


def comment_disagreements(github_dir: Path) -> list[str]:
    """Pins of one commit whose comments name different releases.

    A SHA is one release, so every line pinning it must say the same version.
    Two different comments mean at least one is wrong, and Dependabot only
    rewrites a comment that names a tag of the old SHA."""
    seen: dict[str, dict[str, list[str]]] = {}
    for path in _yaml_files(github_dir):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(github_dir).as_posix()
        for reference in dict.fromkeys(_uses_values(yaml.safe_load(text))):
            if reference.startswith(("./", "docker://")) or pin_violation(reference):
                continue
            for line in _uses_lines(text, reference):
                match = _VERSION_COMMENT.search(line)
                if match:
                    versions = seen.setdefault(_repository_pin(reference), {})
                    versions.setdefault(match.group("version"), []).append(name)
    return [
        f"{pin}: "
        + "; ".join(f"{v} in {', '.join(sorted(set(files)))}" for v, files in sorted(versions.items()))
        for pin, versions in sorted(seen.items())
        if len(versions) > 1
    ]


# ─── The checker itself ──────────────────────────────────────────────────────

SHA = "d23441a48e516b6c34aea4fa41551a30e30af803"


@pytest.mark.parametrize(
    "reference",
    [
        f"actions/checkout@{SHA}",
        f"github/codeql-action/init@{SHA}",
        f"octo/repo/.github/workflows/reuse.yml@{SHA}",
        "./.github/actions/fetch-candidate",
        "./.github/workflows/publish-images.yml",
        "docker://ghcr.io/x/y@sha256:" + "a" * 64,
    ],
)
def test_immutable_references_pass(reference):
    assert pin_violation(reference) is None


@pytest.mark.parametrize(
    "reference",
    [
        "rtCamp/action-slack-notify@v2",
        "actions/checkout@v6",
        "actions/checkout@v6.1.0",
        "actions/checkout@main",
        "actions/checkout@d23441a",  # short SHA
        "actions/checkout@" + SHA.upper(),
        "actions/checkout@" + SHA + "0",  # 41 characters
        "actions/checkout",  # no ref at all
        "octo/repo/.github/workflows/reuse.yml@v1",
        "docker://alpine:3.20",
        "docker://ghcr.io/x/y@sha256:short",
    ],
)
def test_mutable_references_fail(reference):
    assert pin_violation(reference) is not None


def _write_workflow(tmp_path: Path, body: str) -> Path:
    workflows = tmp_path / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "w.yml").write_text(body, encoding="utf-8")
    return tmp_path


def test_checker_reports_a_tag_pin_in_a_step(tmp_path):
    github = _write_workflow(
        tmp_path,
        "on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        "      - uses: rtCamp/action-slack-notify@v2\n",
    )
    found = violations(github)
    assert len(found) == 1 and "rtCamp/action-slack-notify@v2" in found[0]


def test_checker_reports_a_tag_pin_on_a_reusable_workflow_job(tmp_path):
    github = _write_workflow(
        tmp_path,
        "on: push\njobs:\n  a:\n    uses: octo/repo/.github/workflows/r.yml@v1\n",
    )
    assert len(violations(github)) == 1


def test_checker_reports_a_tag_pin_in_a_composite_action(tmp_path):
    action = tmp_path / "actions" / "local"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "name: x\nruns:\n  using: composite\n  steps:\n"
        "    - uses: actions/setup-python@v6\n",
        encoding="utf-8",
    )
    found = violations(tmp_path)
    assert len(found) == 1 and "actions/setup-python@v6" in found[0]


def test_checker_requires_the_version_comment(tmp_path):
    github = _write_workflow(
        tmp_path,
        f"on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        f"      - uses: actions/checkout@{SHA}\n"
        f"      - uses: actions/checkout@{SHA} # v6.1.0\n",
    )
    found = violations(github)
    assert len(found) == 1 and "missing `# vX.Y.Z` comment" in found[0]


@pytest.mark.parametrize("comment", ["# v6", "# v6.1", "# 6.1.0", "# v6.1.0 latest"])
def test_checker_requires_the_full_release_in_the_comment(tmp_path, comment):
    """Bead enhancedchannelmanager-ffarr: a major-only comment is refused.

    Dependabot rewrites the comment only when it ends with a release tag that
    points at the old SHA. A floating major tag such as ``v6`` has moved on by
    the time an update exists, so ``# v6`` is left as it was and goes stale
    the first time the action crosses a major version."""
    github = _write_workflow(
        tmp_path,
        f"on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        f"      - uses: actions/checkout@{SHA} {comment}\n",
    )
    found = violations(github)
    assert len(found) == 1 and "missing `# vX.Y.Z` comment" in found[0]


@pytest.mark.parametrize(
    "line",
    [
        # What Dependabot writes when it bumps `@<sha> # v6.1.0`: it swaps the
        # SHA and replaces the old version inside the comment, keeping the
        # `# v` around it (dependabot-core VersionCommenter#updated_comment).
        f"      - uses: actions/checkout@{SHA} # v6.2.0\n",
        f"      - uses: github/codeql-action/init@{SHA} # v4.38.0\n",
        f"      - uses: aquasecurity/trivy-action@{SHA} # v0.37.0\n",
        f"      - uses: actions/checkout@{SHA}  #  v10.0.12  \n",
    ],
)
def test_checker_accepts_the_comment_dependabot_writes(tmp_path, line):
    github = _write_workflow(
        tmp_path, "on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n" + line
    )
    assert violations(github) == []


def test_checker_reports_one_sha_carrying_two_versions(tmp_path):
    github = _write_workflow(
        tmp_path,
        f"on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        f"      - uses: actions/checkout@{SHA} # v6.1.0\n",
    )
    (github / "workflows" / "z.yml").write_text(
        f"on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        f"      - uses: actions/checkout@{SHA} # v6.0.0\n",
        encoding="utf-8",
    )
    found = comment_disagreements(github)
    assert len(found) == 1 and "v6.0.0" in found[0] and "v6.1.0" in found[0]


def test_checker_ignores_uses_text_inside_a_run_script(tmp_path):
    github = _write_workflow(
        tmp_path,
        "on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        "      - run: |\n          echo 'uses: actions/checkout@v6'\n",
    )
    assert violations(github) == []


# ─── The real tree ───────────────────────────────────────────────────────────


def test_discovery_reads_workflows_and_local_actions():
    files = {p.relative_to(GITHUB_DIR).as_posix() for p in _yaml_files(GITHUB_DIR)}
    assert "workflows/normalization-canary.yml" in files
    assert "actions/fetch-candidate/action.yml" in files
    references = [
        ref
        for path in _yaml_files(GITHUB_DIR)
        for ref in _uses_values(yaml.safe_load(path.read_text(encoding="utf-8")))
    ]
    # A vacuous pass (nothing discovered) must not read as "all pinned".
    assert len(references) > 50
    assert any(ref.startswith("rtCamp/action-slack-notify@") for ref in references)


def test_every_remote_action_is_pinned_by_commit_sha_with_a_version_comment():
    found = violations(GITHUB_DIR)
    assert not found, "tag-pinned or uncommented actions:\n" + "\n".join(found)


def test_every_pinned_sha_names_one_release_across_the_tree():
    found = comment_disagreements(GITHUB_DIR)
    assert not found, "one SHA, several version comments:\n" + "\n".join(found)


# Actions still pinned at more than one commit across the tree, with the reason.
# Remove an entry when its pins converge; the test below fails while an entry
# here no longer diverges.
KNOWN_SPLIT_PINS = {
    # publish-images.yml's multi-arch merge job is still on v3; every other job
    # is on v4. Bumping it needs its own publish verification.
    "docker/setup-buildx-action",
}


def pinned_commits_by_action(github_dir: Path) -> dict[str, set[str]]:
    """``owner/repo`` -> every commit SHA it is pinned at, tree-wide."""
    pins: dict[str, set[str]] = {}
    for path in _yaml_files(github_dir):
        for reference in _uses_values(yaml.safe_load(path.read_text(encoding="utf-8"))):
            if reference.startswith(("./", "docker://")) or pin_violation(reference):
                continue
            action, _, sha = _repository_pin(reference).partition("@")
            pins.setdefault(action, set()).add(sha)
    return pins


def test_checker_groups_sub_actions_under_their_repository(tmp_path):
    github = _write_workflow(
        tmp_path,
        f"on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n"
        f"      - uses: actions/cache/restore@{SHA} # v6.1.0\n"
        f"      - uses: actions/cache/save@{'b' * 40} # v6.0.0\n",
    )
    assert pinned_commits_by_action(github) == {"actions/cache": {SHA, "b" * 40}}


def test_every_action_is_pinned_at_one_release_across_the_tree():
    """Bead enhancedchannelmanager-dpn7r: docs-pages.yml sat on checkout v4
    and setup-python v5 while every other workflow had moved to v6, because
    nothing compared one workflow's pins with another's."""
    split = {
        action: sorted(shas)
        for action, shas in pinned_commits_by_action(GITHUB_DIR).items()
        if len(shas) > 1 and action not in KNOWN_SPLIT_PINS
    }
    assert not split, f"actions pinned at more than one commit: {split}"


def test_known_split_pins_still_diverge():
    pins = pinned_commits_by_action(GITHUB_DIR)
    converged = sorted(a for a in KNOWN_SPLIT_PINS if len(pins.get(a, ())) < 2)
    assert not converged, f"remove from KNOWN_SPLIT_PINS: {converged}"
