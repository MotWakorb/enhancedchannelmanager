#!/usr/bin/env python3
"""Validate that a workflow-run candidate may publish mutable image tags."""

from __future__ import annotations

import argparse
import json
import sys
import re
from typing import Any


class PolicyError(ValueError):
    """Publishing input is missing, stale, or not authoritative."""


REQUIRED_WORKFLOWS = frozenset({"Tests", "Build and Push Docker Image"})
ALLOWED_BRANCHES = frozenset({"dev", "main"})
REQUIRED_DIGESTS = frozenset({"ecm_amd64", "ecm_arm64", "mcp_amd64", "mcp_arm64"})
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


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


def validate_publish_candidate(
    *,
    trigger: dict[str, Any],
    branch_sha: str,
    runs: list[dict[str, Any]],
    repository: str,
) -> tuple[str, str]:
    """Return ``(branch, sha)`` only for the current fully-green push commit."""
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
        raise PolicyError(
            f"stale trigger SHA {sha}; refs/heads/{branch} currently points to {branch_sha}"
        )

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trigger", required=True)
    parser.add_argument("--branch-sha", required=True)
    parser.add_argument("--runs", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--attestation")
    parser.add_argument("--build-run-id", type=int)
    args = parser.parse_args(argv)
    try:
        branch, sha = validate_publish_candidate(
            trigger=json.loads(args.trigger),
            branch_sha=args.branch_sha,
            runs=json.loads(args.runs),
            repository=args.repository,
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
