#!/usr/bin/env python3
"""Publish the bead board to the remote ``beads`` branch, scrubbed and verified.

The ``beads`` branch is public and is what the Release Cut Gate's G1a reads.
Nothing published there can be taken back, so this script refuses to publish
an export that any scan layer objects to (beads enhancedchannelmanager-c0tw8,
enhancedchannelmanager-103my):

1. Read the remote ``dev`` SHA, then ``bd export`` the board, so the export is
   at least as new as the SHA recorded in its ``Exported-From-Dev`` trailer.
2. Deny-list scan: every value in a deny-list file kept OUTSIDE the repository
   (default ``~/.config/ecm/board-denylist``; override with
   ``ECM_BOARD_DENYLIST`` or ``--denylist``) is matched case-insensitively as
   plaintext, and its SHA-256 is matched against every run of 8 or more hex
   digits in the export, so a published fingerprint of a short secret is
   caught too. A missing, empty or in-repo deny-list refuses the run.
3. detect-secrets 1.5.0 (exactly; run as ``<python> -m detect_secrets`` from a
   pinned environment) over the export. Hits are refused unless the reviewed
   allow-list ``scripts/board_publish_allowlist.json`` names the same bead,
   detector type and hashed secret, so a new hit always fails.
4. Commit ONLY ``.beads/issues.jsonl`` on top of the remote ``beads`` tip with
   git plumbing (no worktree, no checkout), push without force, re-fetch, and
   require the remote blob to equal the export byte for byte.
5. Run ``scripts/release_gate_policy.py check-board`` on the published board.

Findings are reported by bead id, field and deny-list line number only. The
matched value, and any hash of it, is never printed.

Exit codes: 0 published (or dry run clean) and G1a passes; 1 a scan refused
the export, or G1a fails on the published board; 2 the run could not proceed
(missing deny-list, wrong detect-secrets, git or bd failure, remote mismatch).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SCRIPTS = Path(__file__).resolve().parent
DEFAULT_ALLOWLIST = SCRIPTS / "board_publish_allowlist.json"
POLICY_SCRIPT = SCRIPTS / "release_gate_policy.py"
DENYLIST_ENV = "ECM_BOARD_DENYLIST"
DETECTOR_PYTHON_ENV = "ECM_DETECT_SECRETS_PYTHON"
DETECTOR_VERSION = "1.5.0"
DEFAULT_DETECTOR_VENV = (
    Path.home() / ".cache" / "ecm" / f"detect-secrets-{DETECTOR_VERSION}"
)
BOARD_PATH = ".beads/issues.jsonl"
EXPORT_TRAILER = "Exported-From-Dev"
MIN_FINGERPRINT_HEX = 8
HEX_RUN = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{%d,}(?![0-9A-Fa-f])" % MIN_FINGERPRINT_HEX)
_GIT_REDIRECTS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
)


class PublishError(RuntimeError):
    """The publish cannot proceed safely."""


@dataclass(frozen=True)
class DenyEntry:
    line_number: int
    value: str


@dataclass(frozen=True)
class DenyFinding:
    bead_id: str
    field: str
    line_number: int
    kind: str  # "plaintext" or "sha256-prefix"


@dataclass(frozen=True)
class DetectorHit:
    bead_id: str
    type: str
    hashed_value: str
    line_number: int


@dataclass(frozen=True)
class Allowlist:
    version: str
    keys: frozenset[tuple[str, str, str]]


# --- deny-list layer -----------------------------------------------------


def denylist_path() -> Path:
    override = os.environ.get(DENYLIST_ENV)
    if override:
        return Path(override)
    return Path.home() / ".config" / "ecm" / "board-denylist"


def load_denylist(path: Path, repo_root: Path | None = None) -> list[DenyEntry]:
    """Read one value per line; ``#`` comments and blank lines are skipped."""
    if repo_root is not None:
        resolved = path.resolve()
        root = repo_root.resolve()
        if resolved == root or root in resolved.parents:
            raise PublishError(
                f"deny-list {path} must live outside the repository: committing "
                "it would publish the values it protects"
            )
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise PublishError(
            f"deny-list {path} not found; create it (one known real identifier "
            f"per line) or point {DENYLIST_ENV} at it. Refusing to publish "
            "without it."
        ) from None
    except OSError as exc:
        raise PublishError(f"cannot read deny-list {path}: {exc.strerror}") from None
    entries = [
        DenyEntry(number, line.strip())
        for number, line in enumerate(text.splitlines(), start=1)
        if line.strip() and not line.strip().startswith("#")
    ]
    if not entries:
        raise PublishError(f"deny-list {path} has no entries; refusing to publish")
    return entries


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(child, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _records(export: Path) -> list[dict[str, Any]]:
    records = []
    for number, line in enumerate(
        export.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PublishError(f"export line {number} is not JSON: {exc.msg}") from None
        if not isinstance(record, dict):
            raise PublishError(f"export line {number} is not a JSON object")
        records.append(record)
    return records


def scan_denylist(export: Path, entries: list[DenyEntry]) -> list[DenyFinding]:
    needles = [(e, e.value.casefold()) for e in entries]
    digests = [
        (e, {hashlib.sha256(v.encode()).hexdigest() for v in {e.value, e.value.lower()}})
        for e in entries
    ]
    findings: dict[DenyFinding, None] = {}
    for record in _records(export):
        bead_id = str(record.get("id", "?"))
        for field, text in _strings(record, ""):
            folded = text.casefold()
            for entry, needle in needles:
                if needle in folded:
                    findings[DenyFinding(bead_id, field, entry.line_number, "plaintext")] = None
            runs = {m.group(0).lower() for m in HEX_RUN.finditer(text)}
            for entry, hexes in digests:
                if any(d.startswith(run) for run in runs for d in hexes):
                    findings[
                        DenyFinding(bead_id, field, entry.line_number, "sha256-prefix")
                    ] = None
    return list(findings)


# --- detect-secrets layer ------------------------------------------------


def detector_python(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get(DETECTOR_PYTHON_ENV)
    if env:
        return Path(env)
    return DEFAULT_DETECTOR_VENV / "bin" / "python"


def bootstrap_detector() -> Path:
    """Create the default pinned venv. Needs network access to PyPI."""
    python = DEFAULT_DETECTOR_VENV / "bin" / "python"
    if not python.exists():
        subprocess.run(
            [sys.executable, "-m", "venv", str(DEFAULT_DETECTOR_VENV)], check=True
        )
    subprocess.run(
        [str(python), "-m", "pip", "install", "--quiet", f"detect-secrets=={DETECTOR_VERSION}"],
        check=True,
    )
    return python


def run_detector(export: Path, python: Path) -> list[DetectorHit]:
    try:
        version = subprocess.run(
            [str(python), "-m", "detect_secrets", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise PublishError(
            f"cannot run detect-secrets via {python}: {exc.strerror}. Set "
            f"{DETECTOR_PYTHON_ENV} to a python with detect-secrets=="
            f"{DETECTOR_VERSION}, or pass --bootstrap-detect-secrets."
        ) from None
    if version.returncode != 0 or version.stdout.strip() != DETECTOR_VERSION:
        raise PublishError(
            f"detect-secrets via {python} reports {version.stdout.strip()!r}; "
            f"exactly {DETECTOR_VERSION} is required"
        )
    scan = subprocess.run(
        [str(python), "-m", "detect_secrets", "scan", "--all-files", export.name],
        cwd=export.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    if scan.returncode != 0:
        raise PublishError(f"detect-secrets scan failed (exit {scan.returncode})")
    try:
        results = json.loads(scan.stdout)["results"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise PublishError("detect-secrets produced unreadable output") from None
    lines = export.read_text(encoding="utf-8").splitlines()
    hits = []
    for file_hits in results.values():
        for hit in file_hits:
            number = int(hit["line_number"])
            try:
                bead_id = str(json.loads(lines[number - 1]).get("id", "?"))
            except (IndexError, json.JSONDecodeError, AttributeError):
                bead_id = "?"
            hits.append(DetectorHit(bead_id, hit["type"], hit["hashed_secret"], number))
    return hits


def load_allowlist(path: Path) -> Allowlist:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        version = raw["detect_secrets_version"]
        keys = frozenset(
            (e["bead"], e["type"], e["hashed_secret"]) for e in raw["entries"]
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise PublishError(f"allow-list {path} is unreadable: {exc}") from None
    if version != DETECTOR_VERSION:
        raise PublishError(
            f"allow-list {path} was reviewed against detect-secrets {version}, "
            f"not {DETECTOR_VERSION}"
        )
    return Allowlist(version, keys)


def unallowlisted(hits: list[DetectorHit], allowlist: Allowlist) -> list[DetectorHit]:
    return [h for h in hits if (h.bead_id, h.type, h.hashed_value) not in allowlist.keys]


# --- git -----------------------------------------------------------------


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTS}
    env.update(extra or {})
    return env


def _git(repo: Path, *args: str, extra_env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=_git_env(extra_env),
        check=False,
    )
    if result.returncode != 0:
        raise PublishError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _git_bytes(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, env=_git_env(), check=False
    )
    if result.returncode != 0:
        raise PublishError(f"git {args[0]} failed: {result.stderr.decode().strip()}")
    return result.stdout


def _fetch(repo: Path, remote: str) -> tuple[str, str]:
    """Fetch remote dev and beads; return their SHAs."""
    _git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        remote,
        f"+refs/heads/dev:refs/remotes/{remote}/dev",
        f"+refs/heads/beads:refs/remotes/{remote}/beads",
    )
    dev = _git(repo, "rev-parse", "--verify", f"refs/remotes/{remote}/dev^{{commit}}")
    beads = _git(repo, "rev-parse", "--verify", f"refs/remotes/{remote}/beads^{{commit}}")
    return dev, beads


def build_board_commit(
    repo: Path, parent: str, export: Path, dev_sha: str, workdir: Path
) -> str:
    """Commit ``export`` as .beads/issues.jsonl on ``parent``; nothing else changes."""
    blob = _git(repo, "hash-object", "-w", "--", str(export))
    index = {"GIT_INDEX_FILE": str(workdir / "board.index")}
    _git(repo, "read-tree", parent, extra_env=index)
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"100644,{blob},{BOARD_PATH}",
        extra_env=index,
    )
    tree = _git(repo, "write-tree", extra_env=index)
    message = workdir / "message"
    message.write_text(
        f"Publish bead board (exported at dev {dev_sha[:12]})\n\n"
        "Scanned by scripts/publish_board.py: deny-list (plaintext and SHA-256\n"
        f"prefixes) and detect-secrets {DETECTOR_VERSION}, no unreviewed findings.\n\n"
        f"{EXPORT_TRAILER}: {dev_sha}\n",
        encoding="utf-8",
    )
    commit = _git(repo, "commit-tree", tree, "-p", parent, "-F", str(message))
    changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", parent, commit)
    if changed not in ("", BOARD_PATH):
        raise PublishError(f"board commit would change more than {BOARD_PATH}")
    return commit


def _push(repo: Path, remote: str, commit: str) -> None:
    # No force: a board someone else published since our fetch rejects this.
    _git(repo, "push", "--quiet", remote, f"{commit}:refs/heads/beads")


def _check_board(board: Path) -> int:
    result = subprocess.run(
        [sys.executable, str(POLICY_SCRIPT), "check-board", str(board)],
        capture_output=True,
        text=True,
        check=False,
    )
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


# --- driver --------------------------------------------------------------


def _report(deny: list[DenyFinding], detector_hits: list[DetectorHit]) -> None:
    for f in deny:
        print(
            f"REFUSED deny-list: bead {f.bead_id} field {f.field} matches deny-list "
            f"line {f.line_number} ({f.kind})",
            file=sys.stderr,
        )
    for h in detector_hits:
        print(
            f"REFUSED detect-secrets: bead {h.bead_id} ({h.type}, export line "
            f"{h.line_number}) is not in the reviewed allow-list",
            file=sys.stderr,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true", help="do everything except push")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--repo", type=Path, default=None, help="default: cwd's git root")
    parser.add_argument("--bd", default="bd", help="bd executable")
    parser.add_argument("--denylist", type=Path, default=None)
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    parser.add_argument(
        "--detect-secrets-python",
        dest="detector_python",
        metavar="DETECT_SECRETS_PYTHON",
        default=None,
    )
    parser.add_argument(
        "--bootstrap-detect-secrets",
        dest="bootstrap_detector",
        action="store_true",
        help=f"create {DEFAULT_DETECTOR_VENV} with detect-secrets=="
        f"{DETECTOR_VERSION} if needed",
    )
    return parser


def _publish(args: argparse.Namespace, workdir: Path) -> int:
    repo = Path(_git(args.repo or Path.cwd(), "rev-parse", "--show-toplevel"))
    deny_entries = load_denylist(args.denylist or denylist_path(), repo_root=repo)
    allowlist = load_allowlist(args.allowlist)
    if args.bootstrap_detector and not args.detector_python:
        ds_python = bootstrap_detector()
    else:
        ds_python = detector_python(args.detector_python)

    dev_sha, parent = _fetch(repo, args.remote)
    export = workdir / "issues.jsonl"
    try:
        exported = subprocess.run(
            [args.bd, "export", "-o", str(export)],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise PublishError(f"cannot run {args.bd}: {exc.strerror}") from None
    if exported.returncode != 0 or not export.is_file() or export.stat().st_size == 0:
        raise PublishError(f"bd export failed (exit {exported.returncode})")

    deny = scan_denylist(export, deny_entries)
    detector_hits = unallowlisted(run_detector(export, ds_python), allowlist)
    if deny or detector_hits:
        _report(deny, detector_hits)
        print(
            f"Refusing to publish: {len(deny)} deny-list and {len(detector_hits)} "
            "detect-secrets finding(s). Scrub the named beads, then re-run.",
            file=sys.stderr,
        )
        return 1
    print(f"Scans clean: {len(deny_entries)} deny-list entries, detect-secrets {DETECTOR_VERSION}")

    commit = build_board_commit(repo, parent, export, dev_sha, workdir)
    if args.dry_run:
        built = workdir / "built.jsonl"
        built.write_bytes(_git_bytes(repo, "cat-file", "blob", f"{commit}:{BOARD_PATH}"))
        if built.read_bytes() != export.read_bytes():
            raise PublishError("built board commit does not hold the export")
        print(f"Dry run: built {commit} on {args.remote}/beads {parent[:12]}; not pushed")
        return _check_board(built)

    try:
        _push(repo, args.remote, commit)
    except PublishError as exc:
        raise PublishError(
            f"push of {commit} to {args.remote}/beads was rejected ({exc}); "
            "re-run to export against the new tip"
        ) from None
    _, remote_tip = _fetch(repo, args.remote)
    if remote_tip != commit:
        raise PublishError(f"{args.remote}/beads is {remote_tip}, expected {commit}")
    published = workdir / "published.jsonl"
    published.write_bytes(_git_bytes(repo, "cat-file", "blob", f"{remote_tip}:{BOARD_PATH}"))
    if published.read_bytes() != export.read_bytes():
        print("REMOTE DIFFERS from the export", file=sys.stderr)
        return 2
    print(f"Published {commit} to {args.remote}/beads; remote matches export")
    return _check_board(published)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="ecm-board-") as tmp:
        try:
            return _publish(args, Path(tmp))
        except PublishError as exc:
            print(f"PUBLISH FAIL: {exc}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
