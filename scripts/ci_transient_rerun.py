#!/usr/bin/env python3
"""Decide whether a failed CI run gets its one automatic rerun.

A failed run is rerun at most once, and only when it failed for a known
transient reason. Each failed job's log is classified against an allow-list of
transient signatures, all taken from real failed runs of this repository.
Any test, coverage or hash-mismatch marker in a log vetoes the rerun, even
when a transient signature is also present. The checks are:

* the run is a completed, failed ``Tests``, ``Build and Push Docker Image`` or
  ``Stable Alpine Native Python Acceptance`` run on its first attempt, from a
  push or a pull request in this repository;
* its commit is still the head of its branch. Rerunning Tests for a superseded
  dev commit would cancel the current head's publication through the shared
  ``publish-images-dev:reusable`` lane (docs/shipping.md);
* for Tests, the latest Build run for the same commit has succeeded, so a
  rerun can never race the exact-SHA publication authorization;
* every job that did not succeed simply failed (not cancelled or timed out),
  and every one of those logs is transient.

``.github/workflows/ci-transient-rerun.yml`` calls this script and does the
``gh`` work; the policy lives here so it can be tested without GitHub.

Subcommands:
  classify LOG...   one JSON verdict per log file
  targets           run ids a triggering run asks to evaluate, one per line
  decide            JSON {"rerun": bool, "reason": str} for one run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

BUILD = "Build and Push Docker Image"
TESTS = "Tests"
# Pulls its base image and BuildKit through mirror.gcr.io, and publishes
# nothing, so it is rerun on its own evidence without waiting on Build.
ALPINE_PYTHON = "Stable Alpine Native Python Acceptance"
WORKFLOWS = frozenset({BUILD, TESTS, ALPINE_PYTHON})
EVENTS = frozenset({"push", "pull_request"})

# Allow-list. Each pattern is copied from the text of a real failed job; the
# run it came from is named beside it and in the unit tests' fixtures.
TRANSIENT_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Build 45959288444: a source download's TLS connection dropped.
    ("ssl-unexpected-eof", re.compile(r"\[SSL: UNEXPECTED_EOF_WHILE_READING\]")),
    # Build 46063299761: the runner briefly lost its route out.
    (
        "network-unreachable",
        re.compile(r"\[Errno 101\] Network (?:is )?unreachable|\bENETUNREACH\b"),
    ),
    # Build 45925576147: buildx's GitHub Actions cache evicted an entry mid-build.
    (
        "buildx-cache-entry-gone",
        re.compile(r"failed to copy: cache entry no longer exists"),
    ),
    # Build 46255185930: the Actions cache blob store answered 404. The
    # "ERROR CODE:" prefix is buildx's; an expired job log fetched from the
    # API is bare BlobNotFound XML and must not match.
    ("actions-cache-blob-not-found", re.compile(r"ERROR CODE: BlobNotFound")),
    # Build 46047899404: Trivy's installer could not see a published release.
    (
        "trivy-installer-version-missing",
        re.compile(r"aquasecurity/trivy crit unable to find '"),
    ),
    # Build 46191029020: busybox.net timed out on every retry. Only the final
    # attempt (N/N) counts; an early retry that later recovered is not the
    # failure.
    (
        "busybox-fetch-timeout",
        re.compile(
            r"fetch failed: https://busybox\.net/\S+ \(attempt (\d+)/\1\): "
            r"<urlopen error timed out>"
        ),
    ),
    # Tests 49013564038: GHCR dropped an ARM64 blob upload.
    (
        "ghcr-blob-write-eof",
        re.compile(r'writing blob: [A-Za-z]+ \\?"https://ghcr\.io/[^"\\\s]+\\?": EOF'),
    ),
    # Alpine Python 49903923026 and Build 49903923003: Google's Docker Hub
    # mirror hit its per-minute request quota, on a base-image blob GET and
    # while setup-buildx pulled the BuildKit daemon. BuildKit does not fall
    # back to Docker Hub after a failed blob download. Only the Artifact
    # Registry quota text or a 429 from mirror.gcr.io itself match; another
    # service's quota or another host's 429 does not.
    (
        "mirror-gcr-quota",
        re.compile(
            r"Quota exceeded for quota metric '[^']+' and limit '[^']+' of "
            r"service 'artifactregistry\.googleapis\.com'"
            r"|unexpected status from GET request to https://mirror\.gcr\.io/\S+: "
            r"429 Too Many Requests"
        ),
    ),
    # Build 49895123456 and 49898948855: Docker Hub rejected the GitHub
    # runner's preconfigured login (actions/runner-images#15549). Anchored to
    # Docker Hub's registry and token hosts: the same words from GHCR or any
    # other registry are a real credential error.
    (
        "docker-hub-runner-login-rejected",
        re.compile(
            r'Get "https://registry-1\.docker\.io/v2/[^"\s]+": '
            r"(?:unauthorized: incorrect username or password"
            r"|toomanyrequests: too many failed login attempts)"
            r"|failed to fetch oauth token: unexpected status from POST request "
            r"to https://auth\.docker\.io/token: 429 Too Many Requests"
        ),
    ),
    # Build 50346418344 and 50375860488 (AMD64): an Alpine source tarball
    # missing from both distfiles mirrors, and GitLab's anti-bot proxy
    # answered the upstream fallback with 418; the rerun passed both times.
    # Only a 418 from gitlab.alpinelinux.org as the last URL tried on the
    # upstream-fallback route matches, with or without the attempt count the
    # fetcher records since bead ljqo4. Since bead k0fcq the fetcher then
    # rebuilds the archive from GitLab's Git objects; when that Git fetch
    # also failed on the network (never when it was refused) the line ends
    # with the repository's "(git network failure)" entry. A SHA512 mismatch
    # is a different message and is vetoed as a hash mismatch anyway.
    (
        "alpine-gitlab-upstream-418",
        re.compile(
            r"SourceFetchError: upstream-fallback source retrieval failed .*; "
            r"https://gitlab\.alpinelinux\.org/\S+ "
            r"\(status 418(?:, \d+ attempts)?\)"
            r"(?:; https://gitlab\.alpinelinux\.org/\S+\.git "
            r"\(git network failure\))?\)$"
        ),
    ),
    # Tests 48154951189: publication refused because Build had failed. Only a
    # Tests run carries this, and decide() reruns Tests only once that Build
    # has since succeeded: the manual recovery docs/shipping.md describes.
    (
        "publish-refused-failed-build",
        re.compile(
            r"Refusing publication of [0-9a-f]{40}: latest "
            r"Build and Push Docker Image run \d+ concluded \w+"
        ),
    ),
)
TESTS_ONLY_SIGNATURES = frozenset({"publish-refused-failed-build"})

_HASH_WORD = (
    r"(?:sha-?(?:1|224|256|384|512)(?:sums?)?|checksums?|digests?|hash(?:es)?"
    r"|datahash|integrity)"
)
_MISMATCH = r"(?:mismatch(?:ed)?|do(?:es)? not match|did not match|differs?)"

# Vetoes. A word joined by "-" or "_" is part of an identifier, not prose:
# CodeQL prints the query id `py/equals-hash-mismatch`, and SBOM JSON carries
# keys like `package_set_sha256`.
BLOCKING_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("test-failure", re.compile(r"^FAILED \S+::")),
    ("test-failure", re.compile(r"^=*\s*\d+ failed\b.*\b(?:passed|in \d)")),
    ("test-failure", re.compile(r"^\s*Test Files\s+\d+ failed\b")),
    ("test-failure", re.compile(r"^\s*Tests\s+\d+ failed\b")),
    ("coverage-failure", re.compile(r"Required test coverage of [\d.]+% not reached")),
    ("coverage-failure", re.compile(r"Coverage failure: total of")),
    (
        "coverage-failure",
        re.compile(r"Coverage for \w+ \([\d.]+%\) does not meet (?:global )?threshold"),
    ),
    (
        "hash-mismatch",
        re.compile(
            rf"(?<![\w-]){_HASH_WORD}(?![\w-])[^\n]{{0,120}}?"
            rf"(?<![\w-]){_MISMATCH}(?![\w-])",
            re.IGNORECASE,
        ),
    ),
    (
        "hash-mismatch",
        re.compile(
            r"(?:do(?:es)? not|did not) match the (?:hash|checksum|digest)",
            re.IGNORECASE,
        ),
    ),
    ("hash-mismatch", re.compile(r"\bEINTEGRITY\b|integrity checksum failed")),
    ("hash-mismatch", re.compile(r"\bstores \S+ but the verified candidate is")),
    ("hash-mismatch", re.compile(r"Registry content differs from the artifact")),
    ("hash-mismatch", re.compile(r"candidate digest substitution")),
)

_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SCRIPT_ECHO = "\x1b[36;1m"


class Classification(NamedTuple):
    transient: bool
    signatures: tuple[str, ...]
    blockers: tuple[str, ...]
    reason: str


class Decision(NamedTuple):
    rerun: bool
    reason: str


def evidence_lines(text: str) -> list[str]:
    """The lines a job printed, minus the runner's echo of its own scripts.

    The runner prints every ``run:`` step's script before running it: the
    first line after ``##[group]Run`` and the rest in cyan (ESC[36;1m). A
    script that *handles* an error contains that error's text, so the echo is
    never evidence of what happened.
    """
    lines = []
    for raw in text.replace("\ufeff", "").splitlines():
        if _SCRIPT_ECHO in raw:
            continue
        line = _ANSI.sub("", _TIMESTAMP.sub("", raw.rstrip("\r")))
        if line.startswith("##[group]Run "):
            continue
        if line.strip():
            lines.append(line)
    return lines


def classify_log(text: str) -> Classification:
    lines = evidence_lines(text)
    if not lines:
        return Classification(False, (), (), "no log text")
    signatures = _matches(TRANSIENT_SIGNATURES, lines)
    blockers = _matches(BLOCKING_MARKERS, lines)
    if blockers:
        return Classification(
            False, signatures, blockers, "blocked by " + ", ".join(blockers)
        )
    if not signatures:
        return Classification(False, (), (), "no known transient signature")
    return Classification(True, signatures, (), "transient: " + ", ".join(signatures))


def _matches(
    patterns: tuple[tuple[str, re.Pattern[str]], ...], lines: list[str]
) -> tuple[str, ...]:
    found: list[str] = []
    for name, pattern in patterns:
        if name not in found and any(pattern.search(line) for line in lines):
            found.append(name)
    return tuple(found)


def _repo(run: dict[str, Any]) -> str | None:
    head = run.get("head_repository")
    return head.get("full_name") if isinstance(head, dict) else None


def _latest(run: dict[str, Any], name: str, sha_runs: list[dict[str, Any]]):
    """The latest run of `name` for the same commit, event, branch and repo."""
    peers = [
        other
        for other in sha_runs
        if other.get("name") == name
        and other.get("head_sha") == run.get("head_sha")
        and other.get("event") == run.get("event")
        and other.get("head_branch") == run.get("head_branch")
        and _repo(other) == _repo(run)
    ]
    if not peers:
        return None
    return max(
        peers,
        key=lambda r: (r.get("run_number", 0), r.get("run_attempt", 0), r.get("id", 0)),
    )


def _first_failed_attempt(run: dict[str, Any] | None) -> bool:
    return bool(
        run
        and run.get("status") == "completed"
        and run.get("conclusion") == "failure"
        and run.get("run_attempt") == 1
    )


def targets(trigger: dict[str, Any], sha_runs: list[dict[str, Any]]) -> list[int]:
    """Runs a completed trigger asks to evaluate.

    A run evaluates itself. A Build run also evaluates the commit's Tests run:
    a Tests failure seen before Build finished was deferred, and Build's
    completion (on any attempt) is the moment it can be decided.
    """
    found: list[int] = []
    if trigger.get("name") in WORKFLOWS and _first_failed_attempt(trigger):
        found.append(trigger["id"])
    if trigger.get("name") == BUILD:
        tests = _latest(trigger, TESTS, sha_runs)
        if _first_failed_attempt(tests) and tests["id"] not in found:
            found.append(tests["id"])
    return found


def decide(
    run: dict[str, Any],
    *,
    sha_runs: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    logs: dict[int, str],
    branch_head: str,
    repository: str,
) -> Decision:
    name = run.get("name")
    if name not in WORKFLOWS:
        return Decision(False, f"workflow {name!r} is not rerun automatically")
    if run.get("status") != "completed" or run.get("conclusion") != "failure":
        return Decision(
            False, f"run is {run.get('status')}/{run.get('conclusion')}, not failed"
        )
    if run.get("run_attempt") != 1:
        return Decision(
            False, f"run is on attempt {run.get('run_attempt')}; one rerun only"
        )
    if run.get("event") not in EVENTS:
        return Decision(False, f"event {run.get('event')!r} is not rerun")
    if _repo(run) != repository:
        return Decision(False, f"run is from {_repo(run)!r}, not {repository}")
    if branch_head != run.get("head_sha"):
        return Decision(
            False,
            f"{run.get('head_branch')} head is {branch_head}, not the run's "
            f"{run.get('head_sha')}",
        )
    if name == TESTS:
        build = _latest(run, BUILD, sha_runs)
        if build is None:
            return Decision(False, "no Build run exists for this commit yet")
        if build.get("status") != "completed" or build.get("conclusion") != "success":
            return Decision(
                False,
                f"Build run {build.get('id')} is "
                f"{build.get('status')}/{build.get('conclusion')}; Tests is "
                "rerun only after Build succeeds",
            )

    unfinished = [
        job
        for job in jobs
        if job.get("conclusion") not in (None, "success", "skipped", "neutral", "failure")
    ]
    if unfinished:
        job = unfinished[0]
        return Decision(False, f"{job.get('name')} concluded {job.get('conclusion')}")
    failed = [job for job in jobs if job.get("conclusion") == "failure"]
    if not failed:
        return Decision(False, "no failed jobs")

    found: list[str] = []
    for job in failed:
        text = logs.get(job.get("id"))
        if text is None:
            return Decision(False, f"{job.get('name')}: log unavailable")
        result = classify_log(text)
        signatures = result.signatures
        if name != TESTS:
            signatures = tuple(s for s in signatures if s not in TESTS_ONLY_SIGNATURES)
        if result.blockers or not signatures:
            reason = result.reason if result.blockers else "no known transient signature"
            return Decision(False, f"{job.get('name')}: {reason}")
        found.extend(s for s in signatures if s not in found)
    return Decision(True, "every failed job is transient: " + ", ".join(found))


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _read_logs(directory: Path) -> dict[int, str]:
    logs: dict[int, str] = {}
    for path in directory.glob("*.log"):
        if path.stem.isdigit():
            logs[int(path.stem)] = path.read_text(encoding="utf-8", errors="replace")
    return logs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    classify = sub.add_parser("classify", help="classify job log files")
    classify.add_argument("logs", nargs="+")

    target = sub.add_parser("targets", help="runs a completed trigger evaluates")
    target.add_argument("--run", required=True, help="trigger run JSON file")
    target.add_argument("--sha-runs", required=True, help="JSON list of the commit's runs")

    dec = sub.add_parser("decide", help="decide one run")
    dec.add_argument("--run", required=True, help="run JSON file")
    dec.add_argument("--sha-runs", required=True, help="JSON list of the commit's runs")
    dec.add_argument("--jobs", required=True, help="JSON list of the attempt's jobs")
    dec.add_argument("--logs-dir", required=True, help="directory of <job-id>.log")
    dec.add_argument("--branch-head", required=True)
    dec.add_argument("--repository", required=True)

    args = parser.parse_args(argv)
    if args.command == "classify":
        for path in args.logs:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
            result = classify_log(text)
            print(
                json.dumps(
                    {
                        "file": path,
                        "transient": result.transient,
                        "signatures": list(result.signatures),
                        "blockers": list(result.blockers),
                        "reason": result.reason,
                    }
                )
            )
        return 0
    if args.command == "targets":
        for run_id in targets(_load(args.run), _load(args.sha_runs)):
            print(run_id)
        return 0
    decision = decide(
        _load(args.run),
        sha_runs=_load(args.sha_runs),
        jobs=_load(args.jobs),
        logs=_read_logs(Path(args.logs_dir)),
        branch_head=args.branch_head,
        repository=args.repository,
    )
    print(json.dumps({"rerun": decision.rerun, "reason": decision.reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
