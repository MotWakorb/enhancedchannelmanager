"""The automatic CI rerun fires only for known transient failures, once.

Policy under test: ``scripts/ci_transient_rerun.py`` and its two callers.
A failed Build, Tests or Stable Alpine Native Python Acceptance run is rerun
at most once, and only when every failed job's log matches the allow-list of
transient signatures and carries no test, coverage or hash-mismatch marker.
Tests waits for Build to have succeeded, and nothing is rerun for a superseded
commit, a fork, or a second attempt.

The ``fixtures/ci_transient_rerun/*.log`` files are trimmed from real failed
job logs of this repository; the run each came from is named beside the
test that reads it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = Path(
    os.environ.get(
        "CI_TRANSIENT_RERUN_SCRIPT", ROOT / "scripts" / "ci_transient_rerun.py"
    )
)
FIXTURES = ROOT / "backend" / "tests" / "fixtures" / "ci_transient_rerun"
WORKFLOWS = ROOT / ".github" / "workflows"
RERUN_WORKFLOW = WORKFLOWS / "ci-transient-rerun.yml"

REPO = "MotWakorb/enhancedchannelmanager"
SHA = "5e64001586d5ba0feaf3d02ead6cda87903ca4c8"
BUILD = "Build and Push Docker Image"
TESTS = "Tests"
ALPINE_PYTHON = "Stable Alpine Native Python Acceptance"


@pytest.fixture(scope="module")
def rerun():
    spec = importlib.util.spec_from_file_location("ci_transient_rerun", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _line(text: str) -> str:
    """One log line in the runner's timestamped format."""
    return f"2026-12-12T19:23:26.1225732Z {text}\n"


# ─── Classifier: real transient logs ────────────────────────────────────


@pytest.mark.parametrize(
    ("fixture", "signature"),
    [
        # Build 45959288444 attempt 1, Build Docker Image (AMD64)
        ("ssl_unexpected_eof.log", "ssl-unexpected-eof"),
        # Build 46063299761 attempt 1, Build Docker Image (ARM64)
        ("errno_101_network_unreachable.log", "network-unreachable"),
        # Build 45925576147 attempt 1, Build Docker Image (AMD64)
        ("buildx_cache_entry_gone.log", "buildx-cache-entry-gone"),
        # Build 46255185930 attempt 1, Build Docker Image (AMD64)
        ("actions_cache_blob_not_found.log", "actions-cache-blob-not-found"),
        # Build 46047899404 attempt 1, MCP Container Security Scan (Trivy ARM64)
        ("trivy_installer_unable_to_find.log", "trivy-installer-version-missing"),
        # Build 46191029020 attempt 1, Build Docker Image (AMD64)
        ("busybox_fetch_timeout.log", "busybox-fetch-timeout"),
        # Tests 49013564038 attempt 1, Publish Verified Dev Images / Publish Images (ARM64)
        ("ghcr_writing_blob_eof.log", "ghcr-blob-write-eof"),
        # Tests 48154951189 attempt 1, Publish Verified Dev Images / Authorize
        ("authorize_refused_failed_build.log", "publish-refused-failed-build"),
        # Stable Alpine Native Python Acceptance 49903923026 attempt 1, Alpine
        # Python application (arm64): mirror.gcr.io answered a base-image blob
        # GET with 429 and the build failed. BuildKit did not fall back.
        ("mirror_gcr_blob_quota.log", "mirror-gcr-quota"),
        # Build 49903923003 attempt 1, Build MCP Image (AMD64): the same quota
        # while setup-buildx pulled the BuildKit daemon from the mirror.
        ("mirror_gcr_buildkit_boot_quota.log", "mirror-gcr-quota"),
        # Build 49895123456 attempt 1, Build Docker Image (ARM64): Docker Hub
        # rejected the runner's preconfigured login (actions/runner-images#15549).
        ("docker_hub_unauthorized.log", "docker-hub-runner-login-rejected"),
        # Build 49895123456 attempt 1, Build Docker Image (AMD64)
        ("docker_hub_oauth_token_429.log", "docker-hub-runner-login-rejected"),
        # Build 49898948855 attempt 1, Build Docker Image (ARM64)
        ("docker_hub_failed_login_attempts.log", "docker-hub-runner-login-rejected"),
        # Build 50346418344 attempt 1, Build Docker Image (AMD64): a source
        # tarball absent from both distfiles mirrors, and GitLab's anti-bot
        # proxy answered the upstream fallback with 418 (bead ljqo4).
        ("gitlab_upstream_fallback_418.log", "alpine-gitlab-upstream-418"),
    ],
)
def test_real_transient_failure_logs_classify_as_transient(rerun, fixture, signature):
    result = rerun.classify_log(_fixture(fixture))
    assert result.transient, result.reason
    assert signature in result.signatures
    assert result.blockers == ()


def test_signature_list_is_exactly_the_approved_allow_list(rerun):
    # The two temporary signatures from the bead are dropped: the registry
    # HTTP 400 on blob redirect (fixed, wjeo2) and the publish authorization
    # wait expiry (fixed, xw7xh). Adding one must be a deliberate edit here.
    assert {name for name, _ in rerun.TRANSIENT_SIGNATURES} == {
        "ssl-unexpected-eof",
        "network-unreachable",
        "buildx-cache-entry-gone",
        "actions-cache-blob-not-found",
        "trivy-installer-version-missing",
        "busybox-fetch-timeout",
        "ghcr-blob-write-eof",
        "publish-refused-failed-build",
        "mirror-gcr-quota",
        "docker-hub-runner-login-rejected",
        "alpine-gitlab-upstream-418",
    }


@pytest.mark.parametrize(
    "line",
    [
        "urllib.error.HTTPError: HTTP Error 400: Bad Request",
        "##[error]Exact-SHA publication authorization did not become green "
        "within 120 minutes: Build and Push Docker Image run 1 is in_progress",
    ],
)
def test_dropped_temporary_signatures_do_not_rerun(rerun, line):
    assert not rerun.classify_log(_line(line)).transient


_GITLAB_418 = (
    "#65 31.37 SourceFetchError: upstream-fallback source retrieval failed after "
    "primary HTTP 404 and edge HTTP 404 (origin apk-tools, source "
    "apk-tools-v3.0.13.tar.gz, tried "
    "https://distfiles.alpinelinux.org/distfiles/v3.24/apk-tools-v3.0.13.tar.gz "
    "(status 404); "
    "https://distfiles.alpinelinux.org/distfiles/edge/apk-tools-v3.0.13.tar.gz "
    "(status 404); "
    "https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/"
    "apk-tools-v3.0.13.tar.gz (status {status}))"
)


def test_gitlab_418_after_bounded_retries_is_still_transient(rerun):
    # ljqo4: the fetcher now retries a 418 and records the attempt count in
    # the same parenthesis; an exhausted run must still get its one rerun.
    line = _GITLAB_418.format(status="418, 5 attempts")
    result = rerun.classify_log(_line(line))
    assert result.transient and "alpine-gitlab-upstream-418" in result.signatures


@pytest.mark.parametrize("status", ["403", "401", "404", "410", "418, 5 attempts; x"])
def test_other_upstream_fallback_statuses_are_not_transient(rerun, status):
    # Only GitLab's 418 as the final route is known transient; a 403 or a
    # 404 there may be a real block or a moved source and needs a person.
    line = _GITLAB_418.format(status=status)
    assert not rerun.classify_log(_line(line)).transient


def test_418_from_a_host_other_than_alpine_gitlab_is_not_transient(rerun):
    line = _GITLAB_418.format(status="418").replace(
        "https://gitlab.alpinelinux.org/", "https://gitlab.example.org/"
    )
    assert not rerun.classify_log(_line(line)).transient


_GITLAB_418_THEN_GIT = (
    "#62 66.42 SourceFetchError: upstream-fallback source retrieval failed after "
    "primary HTTP 404 and edge HTTP 404; gitlab-git-archive rebuild failed "
    "(origin apk-tools, source apk-tools-v3.0.13.tar.gz, tried "
    "https://distfiles.alpinelinux.org/distfiles/v3.24/apk-tools-v3.0.13.tar.gz "
    "(status 404); "
    "https://distfiles.alpinelinux.org/distfiles/edge/apk-tools-v3.0.13.tar.gz "
    "(status 404); "
    "https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/"
    "apk-tools-v3.0.13.tar.gz (status 418, 5 attempts); "
    "https://gitlab.alpinelinux.org/alpine/apk-tools.git (git {outcome}))"
)


def test_gitlab_418_then_a_git_network_failure_is_still_transient(rerun):
    # k0fcq: after the 418 the fetcher rebuilds the archive from GitLab's Git
    # objects; when that fetch also fails on the network, one rerun applies.
    line = _GITLAB_418_THEN_GIT.format(outcome="network failure")
    result = rerun.classify_log(_line(line))
    assert result.transient and "alpine-gitlab-upstream-418" in result.signatures


@pytest.mark.parametrize(
    "outcome",
    ["refused", "local step timed out", "archive over the size cap", "budget spent"],
)
def test_gitlab_418_then_a_non_network_rebuild_failure_is_not_transient(rerun, outcome):
    # A refused Git fetch (a missing ref, a 403) may be a moved or deleted
    # tag, and a local step that timed out or overflowed is no network
    # hiccup: a person decides.
    line = _GITLAB_418_THEN_GIT.format(outcome=outcome)
    assert not rerun.classify_log(_line(line)).transient


def test_a_git_rebuild_failure_from_another_host_is_not_transient(rerun):
    line = _GITLAB_418_THEN_GIT.format(outcome="network failure").replace(
        "https://gitlab.alpinelinux.org/alpine/apk-tools.git",
        "https://gitlab.example.org/alpine/apk-tools.git",
    )
    assert not rerun.classify_log(_line(line)).transient


def test_gitlab_418_with_a_sha512_mismatch_is_not_rerun(rerun):
    # A wrong-bytes failure is an integrity failure even beside a 418.
    text = _line(_GITLAB_418.format(status="418")) + _line(
        "SourceFetchError: upstream-fallback source SHA512 mismatch against the "
        "APKBUILD sha512sums row; no alternate on wrong bytes"
    )
    result = rerun.classify_log(text)
    assert not result.transient and "hash-mismatch" in result.blockers


# ─── Classifier: never for test, gate or integrity failures ─────────────


def test_real_pytest_failure_is_not_transient(rerun):
    # Tests 48899765012 attempt 1, Backend Tests: a timing assertion.
    result = rerun.classify_log(_fixture("pytest_failure.log"))
    assert not result.transient
    assert "test-failure" in result.blockers


def test_real_vitest_failure_is_not_transient(rerun):
    # Tests 40427782885 attempt 1, Frontend Tests: Vitest's summary is ANSI
    # coloured in the real log.
    text = _fixture("vitest_failure.log")
    assert "\x1b[" in text
    result = rerun.classify_log(_fixture("ssl_unexpected_eof.log") + text)
    assert not result.transient
    assert "test-failure" in result.blockers


def test_real_stale_candidate_refusal_is_not_transient(rerun):
    # Tests 48899765012 attempt 2: dev moved on. Rerunning would race the
    # current head's publication lane.
    result = rerun.classify_log(_fixture("authorize_refused_stale_candidate.log"))
    assert not result.transient
    assert result.signatures == ()


def test_expired_log_api_error_body_is_not_a_cache_blob_failure(rerun):
    # Fetching an expired job log returns Azure's BlobNotFound XML. That is
    # a missing log, not the buildx actions-cache failure.
    result = rerun.classify_log(_fixture("expired_log_api_error.log"))
    assert not result.transient
    assert result.signatures == ()


def test_docker_hub_login_error_without_a_host_is_not_transient(rerun):
    # Build 49898948855 attempt 1, Build Docker Image (AMD64): the same
    # Docker Hub outage, but this message names no registry. GHCR and any
    # other registry print it for a genuinely wrong credential, so it is not
    # rerun.
    result = rerun.classify_log(_fixture("docker_hub_auth_required_no_host.log"))
    assert not result.transient
    assert result.signatures == ()


@pytest.mark.parametrize(
    "line",
    [
        # Another Google service's quota is not the mirror's.
        "ERROR: error from registry: Quota exceeded for quota metric 'Requests "
        "per minute' and limit 'Requests per minute' of service "
        "'compute.googleapis.com' for consumer 'project_number:1'.",
        # A mirror miss or refusal that is not a rate limit.
        "#8 ERROR: failed to copy: httpReadSeeker: failed open: unexpected "
        "status from GET request to https://mirror.gcr.io/v2/library/python/"
        "blobs/sha256:6d356b48?ns=docker.io: 404 Not Found",
        "#8 ERROR: failed to copy: httpReadSeeker: failed open: unexpected "
        "status from GET request to https://mirror.gcr.io/v2/library/python/"
        "blobs/sha256:6d356b48?ns=docker.io: 403 Forbidden",
        # A 429 from any other host.
        "#8 ERROR: failed to copy: httpReadSeeker: failed open: unexpected "
        "status from GET request to https://ghcr.io/v2/owner/repo/blobs/"
        "sha256:6d356b48: 429 Too Many Requests",
        "gh: API rate limit exceeded (HTTP 429)",
        "ERROR: HTTP 429 Too Many Requests from https://pypi.org/simple/x/",
        # A wrong credential for another registry.
        'Error response from daemon: Get "https://ghcr.io/v2/": unauthorized: '
        "incorrect username or password",
        "Error: Cannot perform an interactive login from a non TTY device",
        "denied: requested access to the resource is denied",
        # The Docker Hub token endpoint failing other than by rate limit.
        "failed to fetch oauth token: unexpected status from POST request to "
        "https://auth.docker.io/token: 401 Unauthorized",
        # Ordinary build failures.
        'ERROR: failed to build: failed to solve: process "/bin/sh -c apk add '
        'x" did not complete successfully: exit code: 1',
        "#8 ERROR: docker.io/library/python:3.12: not found",
    ],
)
def test_registry_failures_that_are_not_quota_or_hub_login_do_not_rerun(rerun, line):
    assert not rerun.classify_log(_line(line)).transient


def test_mirror_quota_with_a_real_test_failure_is_not_rerun(rerun):
    text = _fixture("mirror_gcr_blob_quota.log") + _fixture("pytest_failure.log")
    result = rerun.classify_log(text)
    assert "mirror-gcr-quota" in result.signatures
    assert not result.transient


@pytest.mark.parametrize("text", ["", "\n\n", "   "])
def test_empty_log_is_not_transient(rerun, text):
    assert not rerun.classify_log(text).transient


@pytest.mark.parametrize(
    ("marker", "blocker"),
    [
        ("FAILED tests/unit/test_x.py::test_y - AssertionError: 1", "test-failure"),
        ("1 failed, 25072 passed, 109 skipped in 663.97s (0:11:03)", "test-failure"),
        (" Test Files  1 failed | 312 passed (313)", "test-failure"),
        ("      Tests  2 failed | 4021 passed (4023)", "test-failure"),
        (
            "FAIL Required test coverage of 26% not reached. Total coverage: 25.10%",
            "coverage-failure",
        ),
        (
            "ERROR: Coverage for lines (61.2%) does not meet global threshold (62%)",
            "coverage-failure",
        ),
        (
            "complete source input SHA512 mismatch: busybox-1.37.0.tar.bz2",
            "hash-mismatch",
        ),
        ("pinned source checksum mismatch: musl-1.2.5.tar.gz", "hash-mismatch"),
        (
            "source dbus-1.16.6.tar.xz source SHA512 mismatch against the "
            "APKBUILD sha512sums row; refusing",
            "hash-mismatch",
        ),
        (
            "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE "
            "REQUIREMENTS FILE.",
            "hash-mismatch",
        ),
        ("sha256sum: WARNING: 1 computed checksum did NOT match", "hash-mismatch"),
        ("npm error code EINTEGRITY", "hash-mismatch"),
        (
            "##[error]ghcr.io/motwakorb/enhancedchannelmanager@sha256:aa stores "
            "sha256:bb but the verified candidate is sha256:cc",
            "hash-mismatch",
        ),
        (
            "##[error]Registry content differs from the artifact that was "
            "built, scanned and attested; refusing to promote it.",
            "hash-mismatch",
        ),
    ],
)
def test_transient_signature_with_a_blocking_marker_is_not_rerun(
    rerun, marker, blocker
):
    # Each transient fixture alone reruns (above); adding one marker line
    # must stop it, whatever the transient signature.
    for fixture in ("ssl_unexpected_eof.log", "ghcr_writing_blob_eof.log"):
        result = rerun.classify_log(_fixture(fixture) + _line(marker))
        assert not result.transient, (fixture, marker)
        assert blocker in result.blockers


def test_transient_log_plus_real_pytest_failure_is_not_rerun(rerun):
    text = _fixture("errno_101_network_unreachable.log") + _fixture(
        "pytest_failure.log"
    )
    result = rerun.classify_log(text)
    assert "network-unreachable" in result.signatures
    assert not result.transient


@pytest.mark.parametrize(
    "marker",
    [
        "FAIL Required test coverage of 26% not reached. Total coverage: 25.10%",
        "FAILED tests/unit/test_x.py::test_y - AssertionError: 1",
        "complete source input SHA512 mismatch: busybox-1.37.0.tar.bz2",
    ],
)
def test_blocking_marker_alone_is_not_transient(rerun, marker):
    assert not rerun.classify_log(_line(marker)).transient


def test_workflow_script_echo_lines_are_not_evidence(rerun):
    # The real GHCR log echoes its own `run:` script, which contains the
    # digest-mismatch error text. The echo must not block the rerun...
    text = _fixture("ghcr_writing_blob_eof.log")
    assert "differs from the artifact" in text
    assert rerun.classify_log(text).transient
    # ...and echoed text must not create a transient match either.
    echoed = (
        "2026-12-12T19:21:48.3079686Z \x1b[36;1m  echo 'writing blob: Post "
        '"https://ghcr.io/v2/x/blobs/uploads/": EOF\'\x1b[0m\n'
        "2026-12-12T19:21:48.3079686Z ##[group]Run echo '[SSL: "
        "UNEXPECTED_EOF_WHILE_READING]'\n"
    )
    assert not rerun.classify_log(echoed).transient


def test_codeql_query_names_are_not_hash_mismatches(rerun):
    # Real CodeQL output (Build 40089538099): `py/equals-hash-mismatch` is a
    # query id, not an integrity failure.
    codeql = _line(
        'Interpreted problem query "Inconsistent equality and hashing" '
        "(py/equals-hash-mismatch) at path /home/runner/work/_temp/"
        "codeql_databases/python/results/codeql/python-queries/Classes/"
        "Comparisons/EqualsOrHash.bqrs."
    )
    result = rerun.classify_log(_fixture("ssl_unexpected_eof.log") + codeql)
    assert result.transient, result.reason


def test_busybox_retry_that_did_not_exhaust_is_not_the_failure(rerun):
    # An early attempt's timeout followed by a different failure is not the
    # busybox transient; only the final attempt counts.
    # Real retry line, older wording (Build 45744037337 attempt 1).
    retry = _line(
        "#43 121.7 fetch failed: https://busybox.net/downloads/"
        "busybox-1.37.0.tar.bz2 (attempt 1/3): <urlopen error timed out>; "
        "retry in 1s"
    )
    text = retry + _line("##[error]Process completed with exit code 1.")
    assert not rerun.classify_log(text).transient
    final = retry.replace("(attempt 1/3)", "(attempt 3/3)").replace("; retry in 1s", "")
    assert rerun.classify_log(final).transient


# ─── Decision: attempt, head, Build ordering, every failed job ──────────


def _run(name: str, **overrides):
    value = {
        "id": 900 if name == TESTS else 800,
        "name": name,
        "head_sha": SHA,
        "head_branch": "dev",
        "event": "push",
        "status": "completed",
        "conclusion": "failure",
        "run_number": 7,
        "run_attempt": 1,
        "head_repository": {"full_name": REPO},
    }
    value.update(overrides)
    return value


def _job(job_id: int, conclusion: str = "failure"):
    return {"id": job_id, "name": f"job {job_id}", "conclusion": conclusion}


def _decide(rerun, run, *, runs=None, jobs=None, logs=None, head=SHA):
    if runs is None:
        runs = [run, _run(BUILD, conclusion="success")]
    if jobs is None:
        jobs = [_job(1)]
    if logs is None:
        logs = {1: _fixture("ghcr_writing_blob_eof.log")}
    return rerun.decide(
        run,
        sha_runs=runs,
        jobs=jobs,
        logs=logs,
        branch_head=head,
        repository=REPO,
    )


def test_tests_run_reruns_after_build_succeeded(rerun):
    decision = _decide(rerun, _run(TESTS))
    assert decision.rerun, decision.reason


def test_build_run_reruns_without_waiting_on_tests(rerun):
    run = _run(BUILD)
    decision = _decide(
        rerun,
        run,
        runs=[run, _run(TESTS, status="in_progress", conclusion=None)],
        logs={1: _fixture("buildx_cache_entry_gone.log")},
    )
    assert decision.rerun, decision.reason


def test_second_attempt_is_never_rerun(rerun):
    decision = _decide(rerun, _run(TESTS, run_attempt=2))
    assert not decision.rerun
    assert "attempt" in decision.reason


@pytest.mark.parametrize(
    "build",
    [
        {"status": "in_progress", "conclusion": None},
        {"status": "queued", "conclusion": None},
        {"status": "completed", "conclusion": "failure"},
        {"status": "completed", "conclusion": "cancelled"},
    ],
)
def test_tests_run_waits_for_a_successful_build(rerun, build):
    run = _run(TESTS)
    decision = _decide(rerun, run, runs=[run, _run(BUILD, **build)])
    assert not decision.rerun
    assert "Build" in decision.reason


def test_tests_run_without_any_build_run_is_not_rerun(rerun):
    run = _run(TESTS)
    assert not _decide(rerun, run, runs=[run]).rerun


def test_build_selection_is_the_latest_eligible_push_build(rerun):
    run = _run(TESTS)
    old_success = _run(BUILD, id=801, run_number=6, conclusion="success")
    latest_failure = _run(BUILD, id=802, run_number=8, conclusion="failure")
    fork_success = _run(
        BUILD,
        id=803,
        run_number=9,
        conclusion="success",
        event="pull_request",
        head_repository={"full_name": "someone/fork"},
    )
    decision = _decide(
        rerun, run, runs=[run, old_success, latest_failure, fork_success]
    )
    assert not decision.rerun


def test_superseded_commit_is_not_rerun(rerun):
    # Rerunning Tests for a superseded SHA re-enters the dev publication lane
    # and cancels the current head's authorization (docs/shipping.md).
    decision = _decide(rerun, _run(TESTS), head="f" * 40)
    assert not decision.rerun
    assert "head" in decision.reason


def test_fork_run_is_not_rerun(rerun):
    fork = {"event": "pull_request", "head_repository": {"full_name": "x/fork"}}
    run = _run(TESTS, **fork)
    build = _run(BUILD, conclusion="success", **fork)
    decision = _decide(rerun, run, runs=[run, build])
    assert not decision.rerun
    assert "x/fork" in decision.reason


def test_pull_request_run_from_this_repository_is_eligible(rerun):
    run = _run(TESTS, event="pull_request", head_branch="ci/feature")
    build = _run(
        BUILD, event="pull_request", head_branch="ci/feature", conclusion="success"
    )
    assert _decide(rerun, run, runs=[run, build]).rerun


@pytest.mark.parametrize("event", ["workflow_dispatch", "schedule", "workflow_run"])
def test_other_events_are_not_rerun(rerun, event):
    run = _run(TESTS, event=event)
    build = _run(BUILD, event=event, conclusion="success")
    assert not _decide(rerun, run, runs=[run, build]).rerun


@pytest.mark.parametrize("name", ["Publish Verified Images", "Docs Pages"])
def test_other_workflows_are_not_rerun(rerun, name):
    assert not _decide(rerun, _run(name)).rerun


@pytest.mark.parametrize(
    "overrides",
    [
        {"conclusion": "success"},
        {"conclusion": "cancelled"},
        {"status": "in_progress", "conclusion": None},
    ],
)
def test_only_completed_failed_runs_are_rerun(rerun, overrides):
    assert not _decide(rerun, _run(TESTS, **overrides)).rerun


def test_every_failed_job_must_be_transient(rerun):
    decision = _decide(
        rerun,
        _run(TESTS),
        jobs=[_job(1), _job(2)],
        logs={
            1: _fixture("ghcr_writing_blob_eof.log"),
            2: _fixture("pytest_failure.log"),
        },
    )
    assert not decision.rerun
    assert "job 2" in decision.reason


def test_job_with_a_transient_signature_and_a_test_failure_is_not_rerun(rerun):
    decision = _decide(
        rerun,
        _run(TESTS),
        logs={
            1: _fixture("ghcr_writing_blob_eof.log") + _fixture("pytest_failure.log")
        },
    )
    assert not decision.rerun
    assert "test-failure" in decision.reason


def test_sha256_inside_an_identifier_is_not_a_hash_mismatch(rerun):
    # Real SBOM JSON in Build logs carries keys like `package_set_sha256`.
    line = _line(
        '#121 224.5 {"result": {"package_set_sha256": "4644438c", '
        '"scope": "native_digest-differs-check"}}'
    )
    result = rerun.classify_log(_fixture("ssl_unexpected_eof.log") + line)
    assert result.transient, result.reason


def test_failed_job_without_a_log_is_not_rerun(rerun):
    decision = _decide(rerun, _run(TESTS), jobs=[_job(1), _job(2)])
    assert not decision.rerun


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "startup_failure"])
def test_a_job_that_did_not_simply_fail_blocks_the_rerun(rerun, conclusion):
    decision = _decide(rerun, _run(TESTS), jobs=[_job(1), _job(2, conclusion)])
    assert not decision.rerun


def test_run_without_failed_jobs_is_not_rerun(rerun):
    decision = _decide(rerun, _run(TESTS), jobs=[_job(1, "success")], logs={})
    assert not decision.rerun


def test_build_refusal_counts_only_for_the_tests_workflow(rerun):
    # Build never refuses publication; that text in a Build log is not ours.
    run = _run(BUILD)
    decision = _decide(
        rerun, run, logs={1: _fixture("authorize_refused_failed_build.log")}
    )
    assert not decision.rerun


def _alpine_python_run(**overrides):
    values = {"id": 700, "event": "pull_request", "head_branch": "fix/x"}
    values.update(overrides)
    return _run(ALPINE_PYTHON, **values)


def test_alpine_python_run_is_rerun_for_a_mirror_quota(rerun):
    # Stable Alpine Native Python Acceptance 49903923026 attempt 1 (PR #1231):
    # the arm64 leg failed on mirror.gcr.io's quota and was rerun by hand.
    # It does not publish, so it waits on no Build run.
    run = _alpine_python_run()
    decision = _decide(
        rerun, run, runs=[run], logs={1: _fixture("mirror_gcr_blob_quota.log")}
    )
    assert decision.rerun, decision.reason
    assert "mirror-gcr-quota" in decision.reason


def test_alpine_python_run_with_a_failed_backend_test_is_not_rerun(rerun):
    # The job runs the whole backend gate in the image it built, so a real
    # test failure in its log vetoes the rerun like anywhere else.
    run = _alpine_python_run()
    decision = _decide(
        rerun,
        run,
        runs=[run],
        jobs=[_job(1), _job(2)],
        logs={
            1: _fixture("mirror_gcr_blob_quota.log"),
            2: _fixture("pytest_failure.log"),
        },
    )
    assert not decision.rerun
    assert "job 2" in decision.reason


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_attempt": 2},
        {"event": "workflow_dispatch"},
        {"head_repository": {"full_name": "someone/fork"}},
    ],
)
def test_alpine_python_run_keeps_the_same_bounds(rerun, overrides):
    run = _alpine_python_run(**overrides)
    decision = _decide(
        rerun, run, runs=[run], logs={1: _fixture("mirror_gcr_blob_quota.log")}
    )
    assert not decision.rerun


def test_alpine_python_run_does_not_accept_the_tests_only_signature(rerun):
    run = _alpine_python_run()
    decision = _decide(
        rerun, run, runs=[run], logs={1: _fixture("authorize_refused_failed_build.log")}
    )
    assert not decision.rerun


# A job that hits its timeout-minutes is cancelled by GitHub, not failed.
# Recorded from Stable Alpine Native Python Acceptance 50321074899 (PR #1243,
# head d9a61796f): the amd64 job's backend gate passed (26532 passed in
# 1:47:37), then the job hit its 110-minute limit while retaining evidence.
# GitHub's annotation on it: "The job has exceeded the maximum execution time
# of 1h50m0s". The run concluded cancelled and its Request Transient Rerun
# Evaluation job was skipped (bead enhancedchannelmanager-khe2e).
TIMED_OUT_AMD64 = {
    "id": 155223818867,
    "name": "Alpine Python application (amd64, not whole-image acceptance)",
    "conclusion": "cancelled",
}
GREEN_ARM64 = {
    "id": 155223816902,
    "name": "Alpine Python application (arm64, not whole-image acceptance)",
    "conclusion": "success",
}
SKIPPED_REQUEST = {
    "id": 155297295752,
    "name": "Request Transient Rerun Evaluation",
    "conclusion": "skipped",
}
TIMED_OUT_GATE_LOG = _line(
    "================ 26532 passed, 150 skipped in 6457.89s (1:47:37) ================"
) + _line("##[error]The job has exceeded the maximum execution time of 1h50m0s")


def test_alpine_python_run_cancelled_by_its_time_limit_is_not_rerun(rerun):
    # Rerunning would only meet the same limit again.
    run = _alpine_python_run(id=50321074899, conclusion="cancelled")
    decision = _decide(
        rerun,
        run,
        runs=[run],
        jobs=[GREEN_ARM64, TIMED_OUT_AMD64, SKIPPED_REQUEST],
        logs={TIMED_OUT_AMD64["id"]: TIMED_OUT_GATE_LOG},
    )
    assert not decision.rerun
    assert "cancelled" in decision.reason
    assert "test-failure" not in decision.reason
    assert rerun.targets(run, [run]) == []


@pytest.mark.parametrize("run_conclusion", ["failure", "cancelled"])
def test_timed_out_job_beside_a_failed_job_is_not_rerun(rerun, run_conclusion):
    # One architecture fails on a transient quota while the other hits its
    # time limit: the request job does fire (a need failed), and the time-out
    # still blocks the rerun, reported as a cancel, not a test failure.
    run = _alpine_python_run(conclusion=run_conclusion)
    failed_arm64 = dict(GREEN_ARM64, conclusion="failure")
    decision = _decide(
        rerun,
        run,
        runs=[run],
        jobs=[failed_arm64, TIMED_OUT_AMD64],
        logs={
            failed_arm64["id"]: _fixture("mirror_gcr_blob_quota.log"),
            TIMED_OUT_AMD64["id"]: TIMED_OUT_GATE_LOG,
        },
    )
    assert not decision.rerun
    assert "cancelled" in decision.reason
    assert "test-failure" not in decision.reason
    if run_conclusion == "failure":
        assert decision.reason == f"{TIMED_OUT_AMD64['name']} concluded cancelled"


def test_a_time_limit_annotation_is_not_a_transient_signature(rerun):
    # Even read as a log, a time-out is neither transient nor a test failure.
    result = rerun.classify_log(TIMED_OUT_GATE_LOG)
    assert not result.transient
    assert result.signatures == () and result.blockers == ()


# ─── Targets: which runs a trigger evaluates ────────────────────────────


def test_failed_build_trigger_targets_itself_and_a_failed_tests_run(rerun):
    build = _run(BUILD)
    tests = _run(TESTS)
    assert rerun.targets(build, [build, tests]) == [800, 900]


def test_successful_build_trigger_targets_the_waiting_tests_run(rerun):
    build = _run(BUILD, conclusion="success", run_attempt=2)
    tests = _run(TESTS)
    assert rerun.targets(build, [build, tests]) == [900]


def test_successful_build_trigger_skips_running_or_retried_tests(rerun):
    build = _run(BUILD, conclusion="success")
    running = _run(TESTS, status="in_progress", conclusion=None)
    retried = _run(TESTS, id=901, run_number=8, run_attempt=2)
    assert rerun.targets(build, [build, running]) == []
    assert rerun.targets(build, [build, retried]) == []


def test_alpine_python_trigger_targets_only_itself(rerun):
    run = _alpine_python_run()
    tests = _run(TESTS)
    assert rerun.targets(run, [run, tests, _run(BUILD)]) == [700]
    assert rerun.targets(_alpine_python_run(conclusion="success"), [tests]) == []


def test_tests_trigger_targets_only_itself(rerun):
    tests = _run(TESTS)
    build = _run(BUILD)
    assert rerun.targets(tests, [tests, build]) == [900]
    assert rerun.targets(_run(TESTS, conclusion="success"), [build]) == []


# ─── CLI contract used by the workflow ──────────────────────────────────


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_decide_reads_files_and_prints_a_json_verdict(tmp_path):
    run = _run(TESTS)
    (tmp_path / "run.json").write_text(json.dumps(run))
    (tmp_path / "runs.json").write_text(
        json.dumps([run, _run(BUILD, conclusion="success")])
    )
    (tmp_path / "jobs.json").write_text(json.dumps([_job(150764796733)]))
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "150764796733.log").write_text(_fixture("ghcr_writing_blob_eof.log"))
    args = [
        "decide",
        "--run", str(tmp_path / "run.json"),
        "--sha-runs", str(tmp_path / "runs.json"),
        "--jobs", str(tmp_path / "jobs.json"),
        "--logs-dir", str(logs),
        "--branch-head", SHA,
        "--repository", REPO,
    ]  # fmt: skip
    result = _cli(*args)
    assert result.returncode == 0, result.stderr
    verdict = json.loads(result.stdout)
    assert verdict["rerun"] is True
    assert "ghcr-blob-write-eof" in verdict["reason"]

    (logs / "150764796733.log").write_text(_fixture("pytest_failure.log"))
    verdict = json.loads(_cli(*args).stdout)
    assert verdict["rerun"] is False


def test_cli_targets_prints_run_ids(tmp_path):
    build = _run(BUILD, conclusion="success")
    (tmp_path / "run.json").write_text(json.dumps(build))
    (tmp_path / "runs.json").write_text(json.dumps([build, _run(TESTS)]))
    result = _cli(
        "targets",
        "--run", str(tmp_path / "run.json"),
        "--sha-runs", str(tmp_path / "runs.json"),
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["900"]


def test_cli_classify_reports_each_file(tmp_path):
    result = _cli(
        "classify",
        str(FIXTURES / "busybox_fetch_timeout.log"),
        str(FIXTURES / "pytest_failure.log"),
    )
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert [row["transient"] for row in rows] == [True, False]


# ─── Workflow wiring ─────────────────────────────────────────────────────


def _workflow(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _all_uses(workflow: dict) -> list[str]:
    uses = []
    for job in workflow["jobs"].values():
        if "uses" in job:
            uses.append(job["uses"])
        uses.extend(step["uses"] for step in job.get("steps", []) if "uses" in step)
    return uses


def test_every_covered_workflow_is_named_as_the_policy_names_it(rerun):
    # decide() matches a run by its workflow's `name:`. A rename on either
    # side would silently drop that workflow from the rerun.
    names = {
        _workflow(WORKFLOWS / f)["name"]
        for f in ("build.yml", "test.yml", "alpine-python.yml")
    }
    assert names == set(rerun.WORKFLOWS)


def test_rerun_workflow_is_dispatch_only_with_minimal_permissions():
    workflow = _workflow(RERUN_WORKFLOW)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {}
    assert list(workflow["jobs"]) == ["rerun"]
    job = workflow["jobs"]["rerun"]
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert "inputs.head_sha" in workflow["concurrency"]["group"]
    for uses in _all_uses(workflow):
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), uses
    checkout = next(s for s in job["steps"] if "uses" in s)
    assert checkout["with"]["persist-credentials"] == "false"


def test_rerun_workflow_reruns_failed_jobs_once_through_the_policy():
    job = _workflow(RERUN_WORKFLOW)["jobs"]["rerun"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/ci_transient_rerun.py targets" in script
    assert "scripts/ci_transient_rerun.py decide" in script
    reruns = re.findall(r"gh run rerun[^\n]*", script)
    assert len(reruns) == 1 and "--failed" in reruns[0]
    # The attempt is re-read immediately before the rerun, so two evaluations
    # that both saw attempt 1 cannot each rerun it.
    assert script.index("run_attempt") < script.index("gh run rerun")


@pytest.mark.parametrize(
    ("workflow_file", "failure_only"),
    [("build.yml", False), ("test.yml", True), ("alpine-python.yml", True)],
)
def test_covered_workflows_request_an_evaluation_without_turning_red(
    workflow_file, failure_only
):
    workflow = _workflow(WORKFLOWS / workflow_file)
    job = workflow["jobs"]["request-transient-rerun"]
    others = {name for name in workflow["jobs"] if name != "request-transient-rerun"}
    # Every other job, so a failure anywhere is seen; a job added later and
    # left out would make its failures invisible to the rerun.
    assert set(job["needs"]) == others
    assert job["continue-on-error"] == "true"
    assert job["permissions"] == {"actions": "write"}
    condition = " ".join(job["if"].split())
    assert "!cancelled()" in condition
    assert "github.event.pull_request.head.repo.full_name == github.repository" in (
        condition
    )
    if failure_only:
        assert "contains(needs.*.result, 'failure')" in condition
        assert "github.run_attempt == 1" in condition
    else:
        # Build's success is what lets a waiting Tests run be rerun, so Build
        # requests an evaluation on every attempt.
        assert "failure" not in condition
    assert "steps" in job and "checkout" not in json.dumps(job["steps"])
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "gh workflow run ci-transient-rerun.yml" in script
    assert "--ref dev" in script
    # A dispatch error is a warning, never a red job on a green run.
    assert "::warning::" in script
