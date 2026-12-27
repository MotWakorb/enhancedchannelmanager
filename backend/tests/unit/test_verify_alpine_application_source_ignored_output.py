"""The application-source seal ignores gitignored build output, nothing more.

In a working checkout, build and test runs leave gitignored output under the
inventoried trees (``frontend/.dist_root/``, ``frontend/junit.xml``,
``backend/.coverage`` ...). The verifier counted those as unreviewed
application source, so it, and every test built on it, failed in place while
passing on a clean ``git archive`` export (beads enhancedchannelmanager-xv81s,
-e0hxz, -zj5gx, -uuwxd).

These tests build real temporary git repositories. They pin both halves of
the contract: ignored, untracked output is skipped, and everything else a
forgotten-file check exists to catch is still reported.
"""

import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[3]

IGNORE_RULES = (
    "frontend/.dist_root/\n"
    "frontend/.modal-harness-dist/\n"
    "frontend/junit.xml\n"
    "backend/.coverage\n"
    "backend/htmlcov/\n"
    "mcp-server/.coverage\n"
)
SOURCE_FILES = {
    "backend/service.py": b"reviewed backend source\n",
    "frontend/package.json": b'{"name": "reviewed"}\n',
    "mcp-server/server.py": b"reviewed mcp source\n",
}
BUILD_OUTPUT = (
    "frontend/.dist_root/assets/index-abc123.js",
    "frontend/.modal-harness-dist/modal-harness.html",
    "frontend/junit.xml",
    "backend/.coverage",
    "mcp-server/.coverage",
)


@pytest.fixture
def verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_application_source",
        ROOT / "scripts/verify_alpine_application_source.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(cwd, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=seal-test",
            "-c",
            "user.email=seal-test@example.invalid",
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        env=_git_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _write(root, relative, data=b"generated build output\n"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _manifest(root):
    return {
        "files": [
            {
                "path": relative,
                "sha256": hashlib.sha256((root / relative).read_bytes()).hexdigest(),
                "type": "file",
                "executable": False,
            }
            for relative in sorted(SOURCE_FILES)
        ]
    }


def _tree(root):
    root.mkdir(parents=True, exist_ok=True)
    for relative, data in SOURCE_FILES.items():
        _write(root, relative, data)
    (root / ".gitignore").write_text(IGNORE_RULES)
    return root


def _repo(root):
    _tree(root)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "reviewed tree")
    return root


def _extra(verifier, root):
    """Return the verifier's extra-file list, or [] when it accepts the tree."""
    try:
        verifier.verify(root, _manifest(root))
    except verifier.SourceError as error:
        message = str(error)
        assert "application source coverage mismatch" in message, message
        return message
    return []


@pytest.mark.parametrize("relative", BUILD_OUTPUT)
def test_gitignored_build_output_is_not_application_source(
    verifier, tmp_path, relative
):
    root = _repo(tmp_path / "repo")
    _write(root, relative)
    assert _git(root, "check-ignore", relative).strip() == relative

    result = verifier.verify(root, _manifest(root))

    assert result["file_count"] == len(SOURCE_FILES)
    assert result["ignored_untracked_excluded"] == 1


def test_untracked_unignored_new_file_is_still_reported(verifier, tmp_path):
    """A forgotten new file is the case the coverage check exists for."""
    root = _repo(tmp_path / "repo")
    for relative in BUILD_OUTPUT:
        _write(root, relative)
    _write(root, "backend/forgotten.py", b"unreviewed application code\n")
    _write(root, "frontend/src/Forgotten.tsx", b"export {}\n")

    extra = _extra(verifier, root)

    assert "backend/forgotten.py" in extra
    assert "frontend/src/Forgotten.tsx" in extra
    for relative in BUILD_OUTPUT:
        assert relative not in extra


@pytest.mark.parametrize(
    "relative",
    ["backend/.coverage", "frontend/.dist_root/assets/committed.js"],
)
def test_tracked_file_matched_by_gitignore_is_still_inventoried(
    verifier, tmp_path, relative
):
    """Force-added files ship in every checkout, so ignore rules never hide them."""
    root = _repo(tmp_path / "repo")
    _write(root, relative)
    _git(root, "add", "-f", relative)
    _git(root, "commit", "-q", "-m", "force-add ignored path")

    assert relative in _extra(verifier, root)


def _ignore_from_untracked_nested_gitignore(root):
    _write(root, "backend/generated/.gitignore", b"*\n")


def _ignore_from_modified_committed_gitignore(root):
    with (root / ".gitignore").open("a") as handle:
        handle.write("backend/generated/\n")


def _ignore_from_info_exclude(root):
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").strip())
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info/exclude").write_text("backend/generated/\n")


def _ignore_from_configured_excludes_file(root):
    excludes = root.parent / "personal-excludes"
    excludes.write_text("backend/generated/\n")
    _git(root, "config", "core.excludesFile", str(excludes))


@pytest.mark.parametrize(
    "make_ignored",
    [
        _ignore_from_untracked_nested_gitignore,
        _ignore_from_modified_committed_gitignore,
        _ignore_from_info_exclude,
        _ignore_from_configured_excludes_file,
    ],
    ids=["untracked-nested", "modified-committed", "info-exclude", "excludes-file"],
)
def test_only_committed_unmodified_gitignore_rules_hide_files(
    verifier, tmp_path, make_ignored
):
    """An ignore rule nobody reviewed cannot hide a forgotten file from the seal."""
    root = _repo(tmp_path / "repo")
    _write(root, "backend/generated/forgotten.py", b"unreviewed application code\n")
    make_ignored(root)
    check = subprocess.run(
        ["git", "check-ignore", "backend/generated/forgotten.py"],
        cwd=root,
        env={**_git_env(), "GIT_CONFIG_GLOBAL": os.devnull},
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, "fixture must make git ignore the file"

    assert "backend/generated/forgotten.py" in _extra(verifier, root)


def test_tool_written_gitignore_inside_committed_ignored_directory_is_skipped(
    verifier, tmp_path
):
    """coverage html writes htmlcov/.gitignore ("*") inside an already-ignored dir."""
    root = _repo(tmp_path / "repo")
    _write(root, "backend/htmlcov/.gitignore", b"# Created by coverage.py\n*\n")
    _write(root, "backend/htmlcov/index.html")

    assert verifier.verify(root, _manifest(root))["ignored_untracked_excluded"] == 2


def test_symlinks_inside_ignored_output_are_skipped_but_not_elsewhere(
    verifier, tmp_path
):
    root = _repo(tmp_path / "repo")
    outside = tmp_path / "operator-file"
    outside.write_text("operator data")
    _write(root, "frontend/.dist_root/assets/index.js")
    (root / "frontend/.dist_root/linked.js").symlink_to(outside)
    (root / "frontend/.dist_root/linked-dir").symlink_to(tmp_path)

    assert verifier.verify(root, _manifest(root))["ignored_untracked_excluded"] == 3

    (root / "backend/linked-dir").symlink_to(tmp_path)
    with pytest.raises(
        verifier.SourceError,
        match="application source directory symlink forbidden: backend/linked-dir",
    ):
        verifier.verify(root, _manifest(root))
    (root / "backend/linked-dir").unlink()
    (root / "backend/linked.py").symlink_to(outside)
    with pytest.raises(
        verifier.SourceError,
        match="regular application source file required: backend/linked.py",
    ):
        verifier.verify(root, _manifest(root))


def test_export_without_git_keeps_strict_coverage(verifier, tmp_path):
    """A git archive export (and the CI test copies) has no .git: today's rule."""
    root = _tree(tmp_path / "export")
    _write(root, "frontend/junit.xml")

    assert "frontend/junit.xml" in _extra(verifier, root)
    assert not (root / ".git").exists()


def test_subdirectory_of_another_repository_keeps_strict_coverage(
    verifier, tmp_path
):
    """Only a root that is itself the top of a git work tree consults git."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q", "-b", "main")
    (outer / ".gitignore").write_text("junit.xml\n")
    root = _tree(outer / "export")
    _write(root, "frontend/junit.xml")

    assert "frontend/junit.xml" in _extra(verifier, root)


def test_linked_worktree_skips_ignored_output(verifier, tmp_path):
    """In a linked worktree .git is a file; the same rules must apply."""
    main = _repo(tmp_path / "repo")
    worktree = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", str(worktree))
    assert (worktree / ".git").is_file()
    _write(worktree, "frontend/.dist_root/assets/index.js")
    _write(worktree, "backend/forgotten.py")

    extra = _extra(verifier, worktree)

    assert "backend/forgotten.py" in extra
    assert "frontend/.dist_root/assets/index.js" not in extra


def test_inherited_git_environment_cannot_redirect_the_repository(
    verifier, tmp_path, monkeypatch
):
    """Hooks export GIT_DIR/GIT_INDEX_FILE; the verifier must read root's own repo."""
    root = _repo(tmp_path / "repo")
    other = _repo(tmp_path / "other")
    _write(root, "frontend/junit.xml")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git/index"))

    assert verifier.verify(root, _manifest(root))["ignored_untracked_excluded"] == 1


def test_missing_git_executable_keeps_strict_coverage(
    verifier, tmp_path, monkeypatch
):
    root = _repo(tmp_path / "repo")
    _write(root, "frontend/junit.xml")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    assert "frontend/junit.xml" in _extra(verifier, root)


def test_strict_mode_reports_zero_ignored_exclusions(verifier, tmp_path):
    root = _tree(tmp_path / "export")

    assert verifier.verify(root, _manifest(root))["ignored_untracked_excluded"] == 0


def _repository_git(*args, check=True):
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        env=_git_env(),
        capture_output=True,
        text=True,
        check=check,
    )


requires_repository = pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs the project's git repository (absent in a git archive export)",
)


@requires_repository
def test_no_tracked_file_is_also_matched_by_gitignore():
    """A tracked-but-ignored file is dropped by ``git add -A`` in an export."""
    listed = _repository_git(
        "ls-files", "--cached", "--ignored", "--exclude-standard"
    ).stdout.split()

    assert listed == []


@requires_repository
@pytest.mark.parametrize(
    "relative",
    [
        "docs/images/event_sync/8-new-capture.png",
        "docs/images/normalization/new-capture.png",
        "docs/images/new-directory/capture.png",
        "frontend/test-results/.last-run.json",
    ],
)
def test_new_screenshots_and_playwright_output_stay_ignored(relative):
    """Re-admitting the reviewed screenshots must not re-admit new captures."""
    result = _repository_git("check-ignore", "--no-index", relative, check=False)

    assert result.returncode == 0, relative
