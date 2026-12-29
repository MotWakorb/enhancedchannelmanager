"""Provider sample data once copied into the tree must never come back (beads 9naez, 9w61z).

9naez: an 8-digit M3U provider password from a backup/restore drill was
committed as sample data in two backend test files, and the published images
shipped ``backend/tests``, so every image built after it carried the value.

9w61z: a second provider's Xtream Codes stream URL, with its real hostname,
username and 8-digit password, was used as sample data in a CHANGELOG entry
and in several backend test files.

The fixtures now use obviously fake values. This guard keeps the leaked
provider hostname out of every URL in the tree: each hostname written in a URL
(``scheme://[userinfo@]host``) is lowercased, hashed and compared against the
stored SHA-256 of the leaked one. The hostname is a provider's public domain,
not a secret, so storing its digest reveals nothing new.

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

# Files under the reviewed release seal (backend/, frontend/ and mcp-server/
# outside backend/tests) that still write the 9w61z hostname in a URL, with no
# credentials. Changing them means re-sealing the release, so they are listed
# here until that happens. The list may only shrink: the stale-entry test below
# fails as soon as a file no longer carries the hostname.
HOSTNAME_PENDING_RESEAL = frozenset(
    {
        "backend/bandwidth_tracker.py",
        "frontend/src/components/M3UAccountModal.passwordHint.test.tsx",
    }
)

# The host part of a URL: after ``scheme://`` and any ``userinfo@``, up to the
# port, path, query, quote or whitespace.
URL_HOSTNAME_TOKEN = re.compile(
    rb"[A-Za-z][A-Za-z0-9+.-]*://(?:[^/?#@\s'\"`<>]*@)?([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
)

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


def _matching_hostnames(
    data: bytes, digests: frozenset[str] = LEAKED_HOSTNAME_SHA256S
) -> set[bytes]:
    return {
        host
        for host in {match.lower() for match in URL_HOSTNAME_TOKEN.findall(data)}
        if hashlib.sha256(host).hexdigest() in digests
    }


def _text_files(root: Path):
    for path in _tracked_files(root):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        yield path.relative_to(root).as_posix(), data


def _files_containing_leaked_hostname(root: Path) -> list[str]:
    return sorted(name for name, data in _text_files(root) if _matching_hostnames(data))


# Marked for the docs-only lane: a pull request that changes only documentation
# runs nothing but ``pytest -m docs_content``, and docs are where pasted sample
# data is likeliest to come back.
@pytest.mark.docs_content
def test_the_leaked_provider_hostname_is_absent_from_every_url_in_the_tree():
    found = set(_files_containing_leaked_hostname(REPO_ROOT))

    unexpected = sorted(found - HOSTNAME_PENDING_RESEAL)
    # Paths only: the message never prints the hostname.
    assert unexpected == [], f"leaked provider hostname (bead 9w61z) found in a URL in: {unexpected}"


@pytest.mark.docs_content
def test_the_pending_reseal_list_only_names_files_that_still_need_scrubbing():
    found = set(_files_containing_leaked_hostname(REPO_ROOT))

    stale = sorted(HOSTNAME_PENDING_RESEAL - found)
    assert stale == [], f"no longer carry the hostname; drop them from HOSTNAME_PENDING_RESEAL: {stale}"


def test_the_hostname_matcher_finds_a_known_host_in_urls_only():
    """The guard is only as good as its scan, so prove the scan on known input.

    The real hostname is not planted here, so the matcher is checked against
    the hash of a known fake host, with the same rules.
    """
    fake = b"provider.example.invalid"
    fake_hash = frozenset({hashlib.sha256(fake).hexdigest()})

    match = _matching_hostnames
    assert match(b'url = "https://provider.example.invalid/live/u/p/1.ts"', fake_hash) == {fake}
    # Case-insensitive, and tolerant of a port, userinfo and a bare host.
    assert match(b"HTTPS://Provider.Example.INVALID:8080/get.php", fake_hash) == {fake}
    assert match(b"http://user:pw@provider.example.invalid/x", fake_hash) == {fake}
    assert match(b"'https://provider.example.invalid'", fake_hash) == {fake}
    # A different host that merely contains or extends it is not a match.
    assert match(b"https://sub.provider.example.invalid/x", fake_hash) == set()
    assert match(b"https://provider.example.invalid.evil/x", fake_hash) == set()
    # Outside a URL the hostname is not scanned.
    assert match(b"hostname = provider.example.invalid", fake_hash) == set()
    assert match(b"https://provider.example.invalid/x") == set()


def test_the_walk_fallback_covers_files_when_git_is_absent(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "sample.py").write_text("x = 1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skipped.js").write_text("y = 2\n")

    names = {path.relative_to(tmp_path).as_posix() for path in _tracked_files(tmp_path)}

    assert "backend/sample.py" in names
    assert "node_modules/skipped.js" not in names
