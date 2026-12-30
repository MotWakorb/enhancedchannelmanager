"""Provider sample data once copied into the tree must never come back (beads 9naez, 9w61z).

9naez: an 8-digit M3U provider password from a backup/restore drill was
committed as sample data in two backend test files, and the published images
shipped ``backend/tests``, so every image built after it carried the value.

9w61z: a second provider's Xtream Codes stream URL, with its real hostname,
username and 8-digit password, was used as sample data in a CHANGELOG entry
and in several backend test files.

The fixtures now use obviously fake values. This guard keeps the leaked
provider hostname out of every tracked text file, in any form: inside a URL,
in a comment, in a quoted string or as part of a longer name. Every
domain-shaped token (two or more dot-separated labels) is lowercased, and every
contiguous run of two or more of its labels is hashed and compared against the
stored SHA-256 of the leaked hostname, the same matching the old-release clean
rebuilds used (``.github/rebuild/check_image.py`` on the ``image-rebuild/*``
tags). An earlier version of this guard looked only at URLs and so missed the
hostname written bare in code comments (bead ke3nf). The hostname is a
provider's public domain, not a secret, so storing its digest reveals nothing
new.

There is deliberately no password check: a hash of a short numeric secret is
reversible by trying every candidate, so storing one in a public repository
would publish the password. Both passwords are being rotated, and a secret
scan that blocks pull requests is tracked separately to catch their return.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

# bead 9w61z: the provider hostname from the leaked stream URL, lowercased.
LEAKED_HOSTNAME_SHA256S = frozenset(
    {"3f8e11a0293888fefdbfa0f9c471f9a2f5d4173deed4d3e6bded81a2e54b2cca"}
)

# A dotted, domain-shaped token, matched in lowercased text. Every contiguous
# run of two or more of its labels is hashed, so the hostname is found inside a
# longer name (a subdomain, or a suffixed name) as well as on its own.
DOMAIN_TOKEN = re.compile(rb"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")

# Used only where git is unavailable: the Alpine Python gate copies the
# checkout into its image without ``.git``. These are the directories the build
# context excludes, none of which is tracked source.
UNTRACKED_DIRECTORIES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "coverage",
        "playwright-report",
        "test-results",
    }
)


def _tracked_files(root: Path) -> list[Path]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            env=env,
            capture_output=True,
            check=False,
        )
    except OSError:
        result = None
    if result is not None and result.returncode == 0 and result.stdout:
        names = os.fsdecode(result.stdout).split("\0")
        return [root / name for name in names if name]
    files = []
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in UNTRACKED_DIRECTORIES]
        files.extend(Path(directory) / name for name in filenames)
    return files


def _label_runs(token: bytes):
    labels = token.split(b".")
    for start in range(len(labels)):
        for end in range(start + 2, len(labels) + 1):
            yield b".".join(labels[start:end])


def _matching_hostnames(
    data: bytes, digests: frozenset[str] = LEAKED_HOSTNAME_SHA256S
) -> set[bytes]:
    return {
        run
        for token in set(DOMAIN_TOKEN.findall(data.lower()))
        for run in _label_runs(token)
        if hashlib.sha256(run).hexdigest() in digests
    }


def _text_files(root: Path):
    for path in _tracked_files(root):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        yield path.relative_to(root).as_posix(), data


def _files_containing_leaked_hostname(
    root: Path, digests: frozenset[str] = LEAKED_HOSTNAME_SHA256S
) -> list[str]:
    return sorted(name for name, data in _text_files(root) if _matching_hostnames(data, digests))


# Marked for the docs-only lane: a pull request that changes only documentation
# runs nothing but ``pytest -m docs_content``, and docs are where pasted sample
# data is likeliest to come back.
@pytest.mark.docs_content
def test_the_leaked_provider_hostname_is_absent_from_every_tracked_file():
    found = _files_containing_leaked_hostname(REPO_ROOT)

    # Paths only: the message never prints the hostname.
    assert found == [], f"leaked provider hostname (bead 9w61z) found in: {found}"


def test_the_hostname_matcher_finds_a_known_host_in_any_domain_shaped_token():
    """The guard is only as good as its scan, so prove the scan on known input.

    The real hostname is not planted here, so the matcher is checked against
    the hash of a known fake host, with the same rules.
    """
    fake = b"provider.example.invalid"
    fake_hash = frozenset({hashlib.sha256(fake).hexdigest()})

    match = _matching_hostnames
    # In a URL: case-insensitive, and tolerant of a port, userinfo and a bare host.
    assert match(b'url = "https://provider.example.invalid/live/u/p/1.ts"', fake_hash) == {fake}
    assert match(b"HTTPS://Provider.Example.INVALID:8080/get.php", fake_hash) == {fake}
    assert match(b"http://user:pw@provider.example.invalid/x", fake_hash) == {fake}
    assert match(b"'https://provider.example.invalid'", fake_hash) == {fake}
    # Outside a URL: a comment, a reST literal, a quoted string, a log line.
    assert match(b"# shows ``provider.example.invalid`` instead of Unknown", fake_hash) == {fake}
    assert match(b'hostname="provider.example.invalid"', fake_hash) == {fake}
    assert match(b"[PROVIDER.EXAMPLE.INVALID] - TSN 5", fake_hash) == {fake}
    # Inside a longer name: a subdomain, a suffixed name, a sentence's full stop.
    assert match(b"https://sub.provider.example.invalid/x", fake_hash) == {fake}
    assert match(b"cdn.provider.example.invalid.evil", fake_hash) == {fake}
    assert match(b"seen on provider.example.invalid.", fake_hash) == {fake}
    # A label that merely contains one of its labels is a different host.
    assert match(b"myprovider.example.invalid", fake_hash) == set()
    assert match(b"my-provider.example.invalid", fake_hash) == set()
    assert match(b"provider.example.invalidx", fake_hash) == set()
    assert match(b"provider example invalid", fake_hash) == set()
    # The real digest does not match the fake host.
    assert match(b"https://provider.example.invalid/x") == set()


def test_the_scan_reports_a_planted_non_url_occurrence_by_path(tmp_path):
    """End to end over a tree: a bare hostname in a comment is reported, by path only."""
    fake_hash = frozenset({hashlib.sha256(b"provider.example.invalid").hexdigest()})
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "clean.py").write_text("# nothing to see at other.example.invalid\n")
    (tmp_path / "backend" / "leaky.py").write_text("# renders ``provider.example.invalid`` here\n")

    assert _files_containing_leaked_hostname(tmp_path, fake_hash) == ["backend/leaky.py"]


def test_the_walk_fallback_covers_files_when_git_is_absent(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "sample.py").write_text("x = 1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skipped.js").write_text("y = 2\n")

    names = {path.relative_to(tmp_path).as_posix() for path in _tracked_files(tmp_path)}

    assert "backend/sample.py" in names
    assert "node_modules/skipped.js" not in names
