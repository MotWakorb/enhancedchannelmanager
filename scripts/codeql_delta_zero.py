#!/usr/bin/env python3
"""Fail a CodeQL run that leaves an open HIGH/CRITICAL alert on its commit.

Called by the `codeql-analysis` job in .github/workflows/build.yml after
`github/codeql-action/analyze` has uploaded its SARIF. Two modes:

* ``pr``: the delta-zero gate on a pull request (ADR-005 Phase 3b). It reads
  ``refs/pull/<n>/merge`` and is a required check.
* ``post-merge``: the same decision on a push to ``dev``. A red result here
  does not block other pull requests directly, but every pull request's merge
  ref contains the same alert, so their gate fails too until the alert is
  remediated or dismissed. See docs/security/codeql-config.md.

Every decision is fail closed (bead enhancedchannelmanager-j14yr). The gate
passes only when it has read an analysis of THIS run's commit for THIS
language and either that analysis reports zero results, or its results have
pinned to alerts and none of them is an open HIGH/CRITICAL. An API error, an
analysis that never appears, an analysis that reports an error, and results
that never pin to alerts all fail.

Environment:
    GITHUB_REPOSITORY  owner/name
    LANGUAGE           the matrix language, for example ``python``
    EXPECTED_SHA       the commit the run analysed (``github.sha``)
    REF                the ref the analysis was uploaded against
    GATE_MODE          ``pr`` or ``post-merge``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

# Waits between polls, in seconds. The analyses endpoint reflects a SARIF
# upload almost at once; the ref-scoped alerts view can lag it by a minute or
# more. Both schedules are the ones the inline gate used before this script.
ANALYSIS_WAITS = (10, 20, 30, 45, 60, 60)
ALERT_WAITS = (10, 20, 30, 45)
BLOCKING_SEVERITIES = frozenset({"high", "critical"})
MODES = frozenset({"pr", "post-merge"})


class ApiError(RuntimeError):
    """A GitHub API call failed in a way the gate must not read as "clean"."""


class NotFound(ApiError):
    """HTTP 404. The analyses endpoint answers this before the first upload."""


Fetch = Callable[[str, bool], object]


def gh_fetch(path: str, paginate: bool) -> object:
    """Read one GitHub API path through the `gh` CLI and return parsed JSON.

    `gh api --paginate` prints each page as its own JSON array, back to back,
    so the pages are decoded one at a time and concatenated.
    """
    command = ["gh", "api"]
    if paginate:
        command.append("--paginate")
    command.append(path)
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        if "HTTP 404" in detail:
            raise NotFound(f"{path}: {detail}")
        raise ApiError(f"`gh api {path}` exited {completed.returncode}: {detail}")
    return decode_pages(completed.stdout, path)


def decode_pages(text: str, path: str) -> object:
    decoder = json.JSONDecoder()
    pages: list[object] = []
    index = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            page, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            raise ApiError(f"{path}: response is not JSON: {exc}") from exc
        pages.append(page)
    if not pages:
        raise ApiError(f"{path}: empty response")
    if len(pages) == 1:
        return pages[0]
    if not all(isinstance(page, list) for page in pages):
        raise ApiError(f"{path}: paginated response mixed arrays and objects")
    merged: list[object] = []
    for page in pages:
        merged.extend(page)  # type: ignore[arg-type]
    return merged


@dataclass(frozen=True)
class Context:
    repository: str
    language: str
    expected_sha: str
    ref: str
    mode: str

    @property
    def category(self) -> str:
        return f"/language:{self.language}"


def _require_list(value: object, path: str) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ApiError(f"{path}: expected a JSON array of objects")
    return value


def analyses_for_ref(ctx: Context, fetch: Fetch) -> list[dict]:
    path = (
        f"/repos/{ctx.repository}/code-scanning/analyses"
        f"?ref={ctx.ref}&tool_name=CodeQL&per_page=100"
    )
    try:
        return _require_list(fetch(path, False), path)
    except NotFound:
        return []


def find_analysis(ctx: Context, analyses: list[dict]) -> dict | None:
    """The newest analysis of this run's commit for this language, or None.

    An analysis of any other commit is never accepted: that is how an earlier
    scan of the same pull request, or of an older dev commit, once stood in
    for the current one.
    """
    matching = [
        analysis
        for analysis in analyses
        if analysis.get("category") == ctx.category
        and analysis.get("commit_sha") == ctx.expected_sha
    ]
    if not matching:
        return None
    return max(matching, key=lambda analysis: str(analysis.get("created_at", "")))


def alerts_for_ref(ctx: Context, fetch: Fetch) -> list[dict]:
    # No `state` filter: a dismissed alert pins to the new commit too, and an
    # analysis whose every result is already dismissed must still count as
    # "pinned" rather than as "never pinned".
    path = (
        f"/repos/{ctx.repository}/code-scanning/alerts"
        f"?ref={ctx.ref}&tool_name=CodeQL&per_page=100"
    )
    return _require_list(fetch(path, True), path)


def pinned_alerts(ctx: Context, alerts: list[dict]) -> list[dict]:
    pinned = []
    for alert in alerts:
        instance = alert.get("most_recent_instance") or {}
        if (
            instance.get("commit_sha") == ctx.expected_sha
            and instance.get("category") == ctx.category
        ):
            pinned.append(alert)
    return pinned


def blocking_alerts(alerts: list[dict]) -> list[dict]:
    return [
        alert
        for alert in alerts
        if alert.get("state") == "open"
        and ((alert.get("rule") or {}).get("security_severity_level") or "") in BLOCKING_SEVERITIES
    ]


def _results_count(analysis: dict) -> int:
    value = analysis.get("results_count")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ApiError(f"analysis {analysis.get('id')}: results_count is {value!r}")
    return value


def _superseded(ctx: Context, fetch: Fetch, analysis: dict) -> dict | None:
    """A newer analysis of the same language on dev, if dev has moved on."""
    created = str(analysis.get("created_at", ""))
    for other in analyses_for_ref(ctx, fetch):
        if (
            other.get("category") == ctx.category
            and other.get("commit_sha") != ctx.expected_sha
            and str(other.get("created_at", "")) > created
        ):
            return other
    return None


def evaluate(
    ctx: Context,
    fetch: Fetch = gh_fetch,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    """Return the process exit code: 0 pass, 1 fail."""
    out(
        f"CodeQL {ctx.mode} gate: language={ctx.language} ref={ctx.ref} "
        f"commit={ctx.expected_sha}"
    )

    analysis = None
    for attempt, wait in enumerate((*ANALYSIS_WAITS, None), start=1):
        analysis = find_analysis(ctx, analyses_for_ref(ctx, fetch))
        if analysis is not None:
            break
        out(f"  analysis poll {attempt}: no {ctx.category} analysis of {ctx.expected_sha[:10]} yet")
        if wait is not None:
            sleep(wait)
    if analysis is None:
        out(
            f"::error::No CodeQL analysis of commit {ctx.expected_sha} for "
            f"{ctx.category} appeared on {ctx.ref}. An analysis of another "
            "commit is not accepted. Failing closed."
        )
        return 1

    if analysis.get("error"):
        out(f"::error::CodeQL analysis {analysis.get('id')} reports an error: {analysis['error']}. Failing closed.")
        return 1

    results = _results_count(analysis)
    out(
        f"  analysis {analysis.get('id')} of {ctx.expected_sha[:10]} "
        f"created={analysis.get('created_at')} results={results}"
    )
    if results == 0:
        out(f"Delta-zero check passed: the analysis of {ctx.expected_sha[:10]} ({ctx.language}) reports 0 results")
        return 0

    pinned: list[dict] = []
    for attempt, wait in enumerate((*ALERT_WAITS, None), start=1):
        alerts = alerts_for_ref(ctx, fetch)
        pinned = pinned_alerts(ctx, alerts)
        out(f"  alert poll {attempt}: {len(alerts)} alerts on ref, {len(pinned)} pinned to this commit and language")
        if len(pinned) >= results:
            break
        if wait is not None:
            sleep(wait)

    if not pinned:
        if ctx.mode == "post-merge":
            newer = _superseded(ctx, fetch, analysis)
            if newer is not None:
                out(
                    f"::notice::dev has moved on: analysis {newer.get('id')} of "
                    f"{newer.get('commit_sha')} is newer, so this commit's alerts no "
                    "longer pin to dev. That run makes the decision for both commits."
                )
                return 0
        out(
            f"::error::The analysis of {ctx.expected_sha[:10]} reports {results} results "
            "but none of them pinned to an alert after every poll. The gate cannot "
            "tell what it found, so it fails closed. Rerun the job; if it repeats, "
            "see docs/security/codeql-config.md."
        )
        return 1
    if len(pinned) < results:
        out(
            f"::warning::{len(pinned)} alerts pinned for {results} results. Results "
            "that share a fingerprint fold into one alert, so this can be legitimate; "
            "deciding on the pinned alerts."
        )

    blocking = blocking_alerts(pinned)
    out(f"Final ({ctx.language}, commit {ctx.expected_sha[:10]}): {len(blocking)} open HIGH/CRITICAL alerts")
    if not blocking:
        out(f"Delta-zero check passed: 0 open HIGH/CRITICAL alerts on {ctx.ref} ({ctx.language})")
        return 0

    where = "this pull request" if ctx.mode == "pr" else "dev after this merge"
    out(f"::error::{len(blocking)} open HIGH/CRITICAL CodeQL alerts on {where}:")
    for alert in blocking:
        rule = alert.get("rule") or {}
        location = (alert.get("most_recent_instance") or {}).get("location") or {}
        out(
            f"- alert #{alert.get('number')} [{rule.get('security_severity_level')}] "
            f"{rule.get('id')} at {location.get('path')}:{location.get('start_line')} "
            f"(first seen {alert.get('created_at')})"
        )
    out("")
    out("Per ADR-005 Phase 1 dismissal policy, each must be either:")
    out("  (a) remediated (the fix closes the finding)")
    out("  (b) dismissed as false-positive with sanitizer evidence + test reference")
    out("  (c) dismissed as test-only with test path reference")
    out("See docs/adr/ADR-005-code-security-gating-strategy.md for full policy.")
    if ctx.mode == "post-merge":
        out(
            "Until then every pull request's delta-zero gate fails on the same alert. "
            "See docs/security/codeql-config.md, section 'When the post-merge check fires'."
        )
    return 1


def context_from_env(env: dict[str, str]) -> Context:
    missing = [
        name
        for name in ("GITHUB_REPOSITORY", "LANGUAGE", "EXPECTED_SHA", "REF", "GATE_MODE")
        if not env.get(name, "").strip()
    ]
    if missing:
        raise ValueError(f"missing environment: {', '.join(missing)}")
    mode = env["GATE_MODE"].strip()
    if mode not in MODES:
        raise ValueError(f"GATE_MODE must be one of {sorted(MODES)}, got {mode!r}")
    sha = env["EXPECTED_SHA"].strip()
    if len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
        raise ValueError(f"EXPECTED_SHA is not a full commit SHA: {sha!r}")
    return Context(
        repository=env["GITHUB_REPOSITORY"].strip(),
        language=env["LANGUAGE"].strip(),
        expected_sha=sha,
        ref=env["REF"].strip(),
        mode=mode,
    )


def main() -> int:
    try:
        ctx = context_from_env(dict(os.environ))
    except ValueError as exc:
        print(f"::error::{exc}. Failing closed.")
        return 1
    try:
        return evaluate(ctx)
    except ApiError as exc:
        print(f"::error::GitHub API error, failing closed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
