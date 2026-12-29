"""The published images ship no test suites (bead 9naez).

The ECM image's ``COPY backend/ /app/`` and the MCP image's ``COPY . .`` used
to ship ``backend/tests`` and ``mcp-server/tests``, sample credentials
included. The build-context ignore files now keep them out. The Alpine Python
gate builds ``docker/alpine-native/Dockerfile.backend-test`` from the same
root context and runs the backend suite inside it, so that Dockerfile has its
own ignore file, which BuildKit uses in place of the root one.

These tests pin all three files and the build commands that depend on them.
The matcher below implements the subset of Docker's ignore syntax these files
use: ``**`` across directories, ``*`` within one segment, and a pattern that
names a directory excludes everything under it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ROOT_IGNORE = REPO_ROOT / ".dockerignore"
BACKEND_TEST_IGNORE = REPO_ROOT / "docker/alpine-native/Dockerfile.backend-test.dockerignore"
MCP_IGNORE = REPO_ROOT / "mcp-server/.dockerignore"


def _patterns(path: Path) -> list[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    parts = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts) + "(?:/.*)?")


def _excluded(patterns: list[str], relative: str) -> bool:
    assert not any(pattern.startswith("!") for pattern in patterns), "matcher has no negation"
    return any(_pattern_regex(pattern.strip("/")).fullmatch(relative) for pattern in patterns)


def _workflow(name: str) -> str:
    return (REPO_ROOT / ".github/workflows" / name).read_text()


def test_the_matcher_follows_dockers_rules_for_the_patterns_used():
    patterns = ["**/__pycache__", "frontend/dist", "backend/tests", ".native-ci-inputs.*"]

    assert _excluded(patterns, "backend/tests/unit/test_x.py")
    assert _excluded(patterns, "backend/tests")
    assert _excluded(patterns, "backend/routers/__pycache__/x.pyc")
    assert _excluded(patterns, "__pycache__/x.pyc")
    assert _excluded(patterns, ".native-ci-inputs.abc/file")
    assert not _excluded(patterns, "backend/tests_helpers.py")
    assert not _excluded(patterns, "backend/main.py")
    assert not _excluded(patterns, "frontend/distribution/x")


def test_the_published_ecm_image_context_excludes_the_backend_test_suite():
    patterns = _patterns(ROOT_IGNORE)

    test_files = [path for path in (REPO_ROOT / "backend/tests").rglob("*") if path.is_file()]
    assert test_files
    shipped = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in test_files
        if not _excluded(patterns, path.relative_to(REPO_ROOT).as_posix())
    ]
    assert shipped == []
    # The application itself still reaches the image.
    for application_file in ("backend/main.py", "backend/entrypoint.sh", "backend/routers/backup.py",
                             "backend/requirements.txt", "backend/credential_sentinel.py"):
        assert not _excluded(patterns, application_file), application_file
    # The native-image fixtures the build copies from the root tests/ remain.
    assert not _excluded(patterns, "tests/native_image/runtime_checks.py")


def test_the_published_dockerfile_copies_the_backend_from_the_root_context():
    """The exclusion only works if the image is built from the root context with
    the root ignore file: no Dockerfile-specific ignore file may shadow it."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()

    assert "\nCOPY backend/ /app/\n" in dockerfile
    assert not (REPO_ROOT / "Dockerfile.dockerignore").exists()
    assert not (REPO_ROOT / "docker/alpine-native/Dockerfile.candidate.dockerignore").exists()
    build = _workflow("build.yml")
    assert build.count("context: .\n") >= 2  # the AMD64 and ARM64 ECM candidates


def test_the_alpine_python_gate_context_keeps_the_backend_test_suite():
    patterns = _patterns(BACKEND_TEST_IGNORE)

    assert not _excluded(patterns, "backend/tests/unit/test_9naez_image_excludes_tests.py")
    assert not _excluded(patterns, "backend/tests/conftest.py")
    # Everything else matches the root file exactly, so the two cannot drift.
    assert patterns == [pattern for pattern in _patterns(ROOT_IGNORE) if pattern != "backend/tests"]
    # The gate image copies the whole checkout and runs the backend gate in it.
    dockerfile = (REPO_ROOT / "docker/alpine-native/Dockerfile.backend-test").read_text()
    assert "COPY . /proof/source/" in dockerfile
    assert 'CMD ["bash", "scripts/backend-gate.sh"]' in dockerfile
    # BuildKit finds the Dockerfile-specific ignore file next to the --file path.
    gate = _workflow("alpine-python.yml")
    assert "docker buildx build" in gate
    assert "--file docker/alpine-native/Dockerfile.backend-test" in gate


@pytest.mark.parametrize("relative", ["tests/conftest.py", "tests/fixtures", ".coveragerc"])
def test_the_mcp_image_context_excludes_its_test_suite(relative):
    assert _excluded(_patterns(MCP_IGNORE), relative)


def test_the_mcp_image_context_keeps_the_server():
    patterns = _patterns(MCP_IGNORE)

    for application_file in ("server.py", "config.py", "requirements.txt", "tools/__init__.py",
                             "resources/__init__.py"):
        assert not _excluded(patterns, application_file), application_file
    build = _workflow("build.yml")
    assert build.count("context: ./mcp-server\n") == 2
