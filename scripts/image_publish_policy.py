#!/usr/bin/env python3
"""Validate that a workflow-run candidate may publish mutable image tags.

A candidate is publishable only while it is current on its branch. Current
means the branch head IS the candidate, or, on ``dev`` only, the head is a
strict descendant whose every newer change is documentation or inert state
(bead enhancedchannelmanager-fapr2). A docs-only merge builds and publishes
nothing, so without the second case a docs-only merge that landed while an
earlier code merge was still being authorized left that code merge
unpublished. ``main`` keeps the exact-head rule: its tags name releases, and
releases are cut one at a time, so the race this closes does not arise there.

The docs-only judgment is ``scripts/classify_changed_paths.py``'s own
``code_paths_changed=false`` verdict over the compare API's complete
changed-file set (renames contribute both names). The image published is
still the candidate's: its tags, labels and attestation name the candidate
SHA, and none of the allowlisted files is in the image. Every doubt refuses.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import re
from pathlib import Path
from typing import Any


class PolicyError(ValueError):
    """Publishing input is missing, stale, or not authoritative."""


REQUIRED_WORKFLOWS = frozenset({"Tests", "Build and Push Docker Image"})
ALLOWED_BRANCHES = frozenset({"dev", "main"})
REQUIRED_DIGESTS = frozenset({"ecm_amd64", "ecm_arm64", "mcp_amd64", "mcp_arm64"})
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
# Branches whose candidate may stay current past newer docs-only commits.
SUCCESSOR_BRANCHES = frozenset({"dev"})
# The compare API lists at most 300 changed files for the whole comparison,
# on the first page only. A response at the cap may hide more, so it is
# never known complete (the classify-changed-paths action's push rule).
COMPARE_FILE_CAP = 300
_COMPARE_ERROR_KEYS = ("message", "documentation_url", "errors")
# Fields every page of one comparison repeats; a page that disagrees is not
# part of the same answer.
_COMPARE_SUMMARY_KEYS = ("status", "ahead_by", "behind_by", "total_commits")
CLASSIFIER = Path(__file__).resolve().with_name("classify_changed_paths.py")


def validate_candidate_attestation(
    attestation: dict[str, Any], *, expected_sha: str, expected_build_run_id: int
) -> dict[str, str]:
    """Bind publication to four exact verified OCI manifests and SCA evidence."""
    if attestation.get("sha") != expected_sha:
        raise PolicyError("candidate attestation is for the wrong revision")
    if attestation.get("build_run_id") != expected_build_run_id:
        raise PolicyError("candidate attestation is for the wrong Build run")
    digests = attestation.get("digests")
    if not isinstance(digests, dict) or set(digests) != REQUIRED_DIGESTS:
        raise PolicyError("candidate attestation must bind exactly four architectures")
    if any(not isinstance(value, str) or not _DIGEST.fullmatch(value) for value in digests.values()):
        raise PolicyError("candidate attestation contains a malformed digest")
    if len(set(digests.values())) != len(REQUIRED_DIGESTS):
        raise PolicyError("candidate attestation reuses a digest across candidates")
    if attestation.get("dependency_change") is True:
        for name in ("frontend_sca", "backend_sca"):
            if attestation.get(name) != "success":
                raise PolicyError(f"dependency-changing revision lacks successful {name}")
    elif attestation.get("dependency_change") is not False:
        raise PolicyError("candidate attestation lacks a dependency-change verdict")
    return {name: digests[name] for name in sorted(REQUIRED_DIGESTS)}


def _head_repository(run: dict[str, Any]) -> Any:
    repository = run.get("head_repository")
    return repository.get("full_name") if isinstance(repository, dict) else None


def _latest_run(
    runs: list[dict[str, Any]], workflow: str, *, branch: str, repository: str
) -> dict[str, Any]:
    """Latest of this repository's push runs of ``workflow`` on ``branch``.

    The runs API lists every run of the commit, including a fork pull
    request's. Filtering before choosing keeps such a run, for example one
    awaiting approval, from shadowing the push run. No eligible run is still
    a refusal.
    """
    matches = [
        run
        for run in runs
        if run.get("name") == workflow
        and run.get("event") == "push"
        and run.get("head_branch") == branch
        and _head_repository(run) == repository
    ]
    if not matches:
        raise PolicyError(f"missing {workflow!r} workflow run")
    return max(
        matches,
        key=lambda run: (
            int(run.get("run_number", -1)),
            int(run.get("run_attempt", -1)),
            int(run.get("id", -1)),
        ),
    )


def _exact_int(value: Any) -> int | None:
    # JSON `true` is a Python int; it must never stand in for a count.
    return value if type(value) is int else None


def _classify_docs_only(paths: list[str]) -> None:
    """Refuse unless the classifier itself says no code path changed."""
    envelope = json.dumps({"complete": True, "paths": paths})
    try:
        result = subprocess.run(
            [sys.executable, str(CLASSIFIER), "--input-format", "envelope"],
            input=envelope,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PolicyError(f"the changed-path classifier could not run: {exc}") from exc
    if result.returncode != 0:
        raise PolicyError(
            f"the changed-path classifier exited {result.returncode}: "
            f"{result.stderr.strip()[-500:]}"
        )
    verdicts = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip().startswith("code_paths_changed=")
    ]
    if verdicts != ["code_paths_changed=false"]:
        detail = result.stderr.strip().splitlines()
        raise PolicyError(
            "the changes after the candidate are not documentation-only: "
            + (detail[-1] if detail else f"classifier verdicts {verdicts!r}")
        )


def validate_docs_only_successor(
    pages: Any, *, candidate: str, head: str
) -> list[str]:
    """Return the changed paths when ``head`` is a docs-only successor.

    ``pages`` is the compare API's answer for ``candidate...head``, every page
    (``gh api --paginate --slurp``). Accepted only when ``candidate`` is a
    strict ancestor of ``head`` (status ``ahead``, ``behind_by`` 0, merge
    base and base both the candidate), the commit list is complete and ends
    in ``head``, the file list is below the API's cap, and the classifier
    reports no code path among the changed files and rename sources. Any
    other shape raises ``PolicyError``.
    """
    if not isinstance(candidate, str) or not _COMMIT.fullmatch(candidate):
        raise PolicyError("candidate is not a full commit SHA")
    if not isinstance(head, str) or not _COMMIT.fullmatch(head):
        raise PolicyError("branch head is not a full commit SHA")
    if candidate == head:
        raise PolicyError("the branch head is the candidate, not a successor")
    if not isinstance(pages, list) or not pages:
        raise PolicyError("the compare response has no pages")
    if not all(isinstance(page, dict) for page in pages):
        raise PolicyError("a compare response page is not an object")
    for page in pages:
        if any(key in page for key in _COMPARE_ERROR_KEYS):
            raise PolicyError(
                f"the compare API returned an error: {page.get('message')!r}"
            )
    first, later = pages[0], pages[1:]
    for page in later:
        if "files" in page:
            raise PolicyError("a later compare page carries files")
        if not isinstance(page.get("commits"), list):
            raise PolicyError("a later compare page has no commit list")
        if any(page.get(key) != first.get(key) for key in _COMPARE_SUMMARY_KEYS):
            raise PolicyError("compare pages disagree about the comparison")

    status = first.get("status")
    ahead_by = _exact_int(first.get("ahead_by"))
    behind_by = _exact_int(first.get("behind_by"))
    if status != "ahead" or behind_by != 0 or ahead_by is None or ahead_by < 1:
        raise PolicyError(
            f"the branch head is not a strict descendant of the candidate "
            f"(status {status!r}, ahead_by {first.get('ahead_by')!r}, "
            f"behind_by {first.get('behind_by')!r})"
        )
    if _exact_int(first.get("total_commits")) != ahead_by:
        raise PolicyError("compare total_commits disagrees with ahead_by")
    for key in ("base_commit", "merge_base_commit"):
        value = first.get(key)
        if not isinstance(value, dict) or value.get("sha") != candidate:
            raise PolicyError(f"the compare {key} is not the candidate")

    files = first.get("files")
    if not isinstance(files, list):
        raise PolicyError("the compare response has no file list")
    if len(files) >= COMPARE_FILE_CAP:
        raise PolicyError(
            f"the compare file list reached the API's {COMPARE_FILE_CAP}-file cap, "
            "so the changed-file set is not known complete"
        )

    commits: list[Any] = []
    for page in pages:
        if not isinstance(page.get("commits"), list):
            raise PolicyError("a compare page has no commit list")
        commits.extend(page["commits"])
    shas = [commit.get("sha") if isinstance(commit, dict) else None for commit in commits]
    if len(shas) != ahead_by or len(set(shas)) != len(shas) or head not in shas:
        raise PolicyError(
            f"the compare commit list is incomplete: {len(shas)} of {ahead_by} "
            f"commits, branch head {'present' if head in shas else 'absent'}"
        )

    paths: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            raise PolicyError("a compare file entry has no filename")
        paths.append(entry["filename"])
        if "previous_filename" in entry:
            previous = entry["previous_filename"]
            if not isinstance(previous, str):
                raise PolicyError("a compare file entry has a malformed rename source")
            paths.append(previous)
    _classify_docs_only(paths)
    return paths


def validate_publish_candidate(
    *,
    trigger: dict[str, Any],
    branch_sha: str,
    runs: list[dict[str, Any]],
    repository: str,
    successor_pages: Any = None,
) -> tuple[str, str]:
    """Return ``(branch, sha)`` only for a current fully-green push commit.

    Current: ``branch_sha`` is the commit, or (``dev`` only, with
    ``successor_pages`` given) a docs-only successor of it.
    """
    if not isinstance(repository, str) or not repository:
        raise PolicyError("repository is required")
    sha = trigger.get("head_sha")
    branch = trigger.get("head_branch")
    if not isinstance(sha, str) or not sha:
        raise PolicyError("trigger is missing head_sha")
    if branch not in ALLOWED_BRANCHES:
        raise PolicyError(f"branch {branch!r} is not publishable")
    if trigger.get("event") != "push":
        raise PolicyError("only push-origin workflow runs may publish")
    if _head_repository(trigger) != repository:
        raise PolicyError("trigger workflow ran for another repository")
    if trigger.get("status") != "completed":
        raise PolicyError("trigger workflow is not completed")
    if branch_sha != sha:
        if branch not in SUCCESSOR_BRANCHES or successor_pages is None:
            raise PolicyError(
                f"stale trigger SHA {sha}; refs/heads/{branch} currently points to {branch_sha}"
            )
        validate_docs_only_successor(successor_pages, candidate=sha, head=branch_sha)

    for workflow in REQUIRED_WORKFLOWS:
        run = _latest_run(runs, workflow, branch=branch, repository=repository)
        if run.get("head_sha") != sha or run.get("head_branch") != branch:
            raise PolicyError(f"latest {workflow!r} run is for the wrong revision")
        if run.get("event") != "push":
            raise PolicyError(f"latest {workflow!r} run is not push-origin")
        if run.get("status") != "completed":
            raise PolicyError(f"latest {workflow!r} run is still {run.get('status')!r}")
        if run.get("conclusion") != "success":
            raise PolicyError(
                f"latest {workflow!r} run concluded {run.get('conclusion')!r}"
            )
    return branch, sha


def _read_compare(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise PolicyError(f"the compare response could not be read: {exc}") from exc


def successor_main(argv: list[str]) -> int:
    """``docs-only-successor``: exit 0 only for a docs-only successor head."""
    parser = argparse.ArgumentParser(
        prog="image_publish_policy.py docs-only-successor",
        description="Accept a branch head whose changes after the candidate are docs-only.",
    )
    parser.add_argument("--branch", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--compare", required=True)
    args = parser.parse_args(argv)
    try:
        if args.branch not in SUCCESSOR_BRANCHES:
            raise PolicyError(f"branch {args.branch!r} publishes only its exact head")
        paths = validate_docs_only_successor(
            _read_compare(args.compare), candidate=args.candidate, head=args.head
        )
    except (PolicyError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"SUCCESSOR DENIED: {exc}", file=sys.stderr)
        return 1
    print(
        f"refs/heads/{args.branch} {args.head} is a documentation-only successor of "
        f"{args.candidate}: {len(paths)} changed path(s), none of them code.",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["docs-only-successor"]:
        return successor_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trigger", required=True)
    parser.add_argument("--branch-sha", required=True)
    parser.add_argument("--runs", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--attestation")
    parser.add_argument("--build-run-id", type=int)
    parser.add_argument(
        "--successor-compare",
        help="Compare API pages (candidate...branch head) for a docs-only successor.",
    )
    args = parser.parse_args(argv)
    try:
        branch, sha = validate_publish_candidate(
            trigger=json.loads(args.trigger),
            branch_sha=args.branch_sha,
            runs=json.loads(args.runs),
            repository=args.repository,
            successor_pages=(
                None
                if args.successor_compare is None
                else _read_compare(args.successor_compare)
            ),
        )
        output: dict[str, Any] = {"branch": branch, "sha": sha}
        if args.attestation is not None:
            if args.build_run_id is None:
                raise PolicyError("attestation requires Build run id")
            digests = validate_candidate_attestation(
                json.loads(args.attestation),
                expected_sha=sha,
                expected_build_run_id=args.build_run_id,
            )
            output.update({"build_run_id": args.build_run_id, "digests": digests})
    except (PolicyError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"IMAGE PUBLISH DENIED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
