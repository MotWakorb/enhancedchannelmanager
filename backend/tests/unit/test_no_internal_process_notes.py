"""Public source must not carry internal process notes (bead enhancedchannelmanager-hyr5s).

The repository is public. Comments, docstrings and docs describe a design
decision as a plain statement ("Policy: ...", "Trade-off: ..."), never as a
note about who still has to review it. This guard fails on the markers
below in tracked, non-test source files and lists each as ``file:line``.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

REVIEW_MARKERS = r"DEFAULTED|PO to review"
POLICY_MARKERS = r"PO[- ]decisions?\b|\bper (?:the )?PO\b|PO[- ]approved|PO chose"
CODE_MARKERS = re.compile(f"{REVIEW_MARKERS}|{POLICY_MARKERS}")
# docs/ holds historical decision records (ADRs, threat models) that name the
# deciding role; only the review-process markers are enforced there.
DOC_MARKERS = re.compile(REVIEW_MARKERS)

# Cleaned in bead jnxki, which another change is still shipping. Drop this
# exclusion once jnxki has shipped.
EXCLUDED = {"backend/log_utils.py", "backend/obfuscate.py"}

_TEST_NAME = re.compile(r"(^|/)(test_[^/]*|conftest\.py|[^/]*\.(test|spec)\.[jt]sx?)$")


def _is_scanned(path: str) -> bool:
    if path in EXCLUDED or _TEST_NAME.search(path):
        return False
    parts = path.split("/")
    if "tests" in parts or "__tests__" in parts:
        return False
    if parts[0] == "backend":
        return path.endswith(".py")
    if parts[0] == "frontend" and parts[1:2] == ["src"]:
        return path.endswith((".ts", ".tsx", ".js", ".jsx", ".css"))
    if parts[0] == "mcp-server":
        return path.endswith(".py")
    if parts[0] == "scripts":
        return path.endswith(".py")
    if parts[0] == "docs":
        return path.endswith(".md")
    return False


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    return [p for p in out.split("\0") if p and _is_scanned(p)]


def test_no_internal_process_notes_in_public_source():
    try:
        files = _tracked_files()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    hits = []
    for rel in files:
        markers = DOC_MARKERS if rel.startswith("docs/") else CODE_MARKERS
        try:
            text = (ROOT / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if markers.search(line):
                hits.append(f"{rel}:{lineno}: {line.strip()[:100]}")
    assert not hits, (
        "Internal process notes in public source. Reword as a plain design "
        "note (Policy: / Trade-off: / Default:):\n" + "\n".join(hits)
    )
