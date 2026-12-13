#!/usr/bin/env python3
"""Watch one GitHub Actions run on a bounded GitHub API request budget.

``gh run watch`` polls every 3 seconds by default. On 2026-11-08 several such
monitors were running when the shared authenticated REST quota (5000 requests
an hour) ran out; they exited with HTTP 403, which read like a failed workflow
although every job had passed (bead enhancedchannelmanager-r7dww). This helper
is the bounded replacement:

* one ``GET repos/{repo}/actions/runs/{id}`` per poll, at ``--interval``
  seconds (default 60, minimum 15), stopping after ``--max-requests`` polls or
  ``--deadline-minutes``, whichever comes first;
* backoff comes from the polled endpoint's own response headers:
  ``Retry-After`` first, then ``x-ratelimit-remaining`` with
  ``x-ratelimit-reset``. It never asks ``/rate_limit``, which on 2026-11-08
  reported 4185 remaining while the run endpoint answered 0;
* a rate-limit refusal without usable headers, a server error, or a failed
  ``gh`` call backs off exponentially; nothing is retried immediately;
* when remaining quota drops to ``--reserve`` or below, it waits for the
  reset instead of spending the quota other tools share.

Exit codes keep "the monitor could not read the run" apart from "the run
did not succeed":

  0  the run completed with conclusion ``success``
  1  the run completed with any other conclusion (a real failure)
  2  bad arguments
  3  monitor error: budget or deadline spent, rate-limited past the deadline,
     HTTP 4xx, repeated transport failures, or a run for the wrong head SHA.
     Exit 3 says nothing about the run; read it again before acting.

Usage:
  scripts/gh_watch_budget.py --repo OWNER/REPO RUN_ID [--expect-sha SHA]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

EXIT_SUCCESS = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2
EXIT_MONITOR_ERROR = 3

MIN_INTERVAL = 15
DEFAULT_INTERVAL = 60
DEFAULT_MAX_REQUESTS = 150
DEFAULT_DEADLINE_MINUTES = 150
DEFAULT_RESERVE = 100
# GitHub's guidance for a secondary limit without Retry-After: wait at least
# a minute, then back off exponentially.
SECONDARY_LIMIT_BACKOFF = 60
MAX_BACKOFF = 900
RESET_MARGIN = 2
MAX_CONSECUTIVE_ERRORS = 5
GH_TIMEOUT = 60

PENDING_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
MONITOR_PREFIX = "MONITOR ERROR (not a run failure):"


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]  # names lower-cased
    body: str

    def json(self) -> Any:
        return json.loads(self.body)

    def int_header(self, name: str) -> int | None:
        try:
            return int(self.headers[name].strip())
        except (KeyError, ValueError):
            return None


@dataclass(frozen=True)
class Outcome:
    code: int
    message: str
    requests: int


def parse_gh_include(text: str) -> Response | None:
    """Parse ``gh api --include`` output; None when there is no HTTP response."""
    normalized = text.replace("\r\n", "\n")
    head, _, body = normalized.partition("\n\n")
    lines = head.split("\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return Response(int(parts[1]), headers, body)


def gh_command(repo: str, run_id: int) -> list[str]:
    return ["gh", "api", "--include", f"repos/{repo}/actions/runs/{run_id}"]


def _is_rate_limited(response: Response) -> bool:
    if response.status == 429:
        return True
    if response.status != 403:
        return False
    if response.int_header("x-ratelimit-remaining") == 0 or "retry-after" in response.headers:
        return True
    try:
        message = str(response.json().get("message", ""))
    except (ValueError, AttributeError):
        return False
    return "rate limit" in message.lower()


def _until_reset(response: Response, now: float) -> float | None:
    reset = response.int_header("x-ratelimit-reset")
    return None if reset is None else reset - now + RESET_MARGIN


def watch(
    fetch: Callable[[], Response | None],
    *,
    interval: float,
    max_requests: int,
    deadline: float,
    reserve: int = DEFAULT_RESERVE,
    expect_sha: str | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> Outcome:
    """Poll until the run completes or the budget, deadline or reads give out."""
    start = clock()
    requests = 0
    errors = 0  # consecutive transport failures and server errors
    throttles = 0  # consecutive rate-limit refusals without usable headers
    last_seen = "nothing read yet"

    def monitor_error(reason: str) -> Outcome:
        return Outcome(EXIT_MONITOR_ERROR, f"{MONITOR_PREFIX} {reason}", requests)

    while True:
        requests += 1
        now = clock()
        response = fetch()
        run: dict[str, Any] | None = None
        wait: float

        if response is None or response.status >= 500:
            errors += 1
            what = "no HTTP response from gh" if response is None else f"HTTP {response.status}"
            if errors >= MAX_CONSECUTIVE_ERRORS:
                return monitor_error(f"{errors} consecutive read failures, last: {what}")
            wait = min(interval * 2 ** (errors - 1), MAX_BACKOFF)
            log(f"poll {requests}: {what}; retrying in {wait:.0f}s")
        elif _is_rate_limited(response):
            retry_after = response.int_header("retry-after")
            remaining = response.int_header("x-ratelimit-remaining")
            until_reset = _until_reset(response, now)
            if retry_after is not None:
                wait = max(retry_after, interval)
                basis = f"Retry-After {retry_after}s"
            elif remaining == 0 and until_reset is not None:
                wait = max(until_reset, interval)
                basis = "remaining 0, waiting for x-ratelimit-reset"
            else:
                throttles += 1
                wait = min(max(SECONDARY_LIMIT_BACKOFF * 2 ** (throttles - 1), interval), MAX_BACKOFF)
                basis = f"no usable reset header (remaining={remaining}), backing off"
            log(f"poll {requests}: HTTP {response.status} rate limit; {basis}; next poll in {wait:.0f}s")
            last_seen = f"rate limited (HTTP {response.status})"
        elif response.status != 200:
            return monitor_error(f"HTTP {response.status} reading the run: {response.body.strip()[:200]}")
        else:
            try:
                run = response.json()
                status = run["status"]
            except (ValueError, KeyError, TypeError):
                run = None
            if run is None:
                errors += 1
                if errors >= MAX_CONSECUTIVE_ERRORS:
                    return monitor_error(f"{errors} consecutive unreadable run bodies")
                wait = min(interval * 2 ** (errors - 1), MAX_BACKOFF)
                log(f"poll {requests}: unreadable run body; retrying in {wait:.0f}s")
            else:
                errors = throttles = 0
                label = f"run {run.get('id')} '{run.get('name')}'"
                if expect_sha and run.get("head_sha") != expect_sha:
                    return monitor_error(
                        f"{label} has head_sha {run.get('head_sha')}, expected {expect_sha}"
                    )
                if status == "completed":
                    conclusion = run.get("conclusion")
                    summary = f"{label} conclusion={conclusion} {run.get('html_url', '')}".rstrip()
                    if conclusion == "success":
                        return Outcome(EXIT_SUCCESS, f"RUN SUCCEEDED: {summary}", requests)
                    return Outcome(EXIT_RUN_FAILED, f"RUN DID NOT SUCCEED: {summary}", requests)
                if status not in PENDING_STATUSES:
                    log(f"poll {requests}: unrecognized status {status!r}; treating as pending")
                last_seen = f"status={status}"
                wait = interval
                remaining = response.int_header("x-ratelimit-remaining")
                until_reset = _until_reset(response, now)
                if remaining is not None and remaining <= reserve and until_reset is not None:
                    wait = max(until_reset, interval)
                    log(f"poll {requests}: remaining quota {remaining} <= reserve {reserve}; waiting for reset")
                log(f"poll {requests}/{max_requests}: {label} {last_seen}; next poll in {wait:.0f}s")

        if requests >= max_requests:
            return monitor_error(f"request budget of {max_requests} spent; last seen {last_seen}")
        if clock() + wait - start > deadline:
            return monitor_error(
                f"next poll in {wait:.0f}s would pass the {deadline:.0f}s deadline; "
                f"last seen {last_seen}"
            )
        sleep(wait)


def _gh_fetch(repo: str, run_id: int) -> Callable[[], Response | None]:
    def fetch() -> Response | None:
        try:
            result = subprocess.run(
                gh_command(repo, run_id),
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None
        response = parse_gh_include(result.stdout)
        if response is None and result.stderr.strip():
            print(f"gh: {result.stderr.strip()[:300]}", file=sys.stderr)
        return response

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_id", type=int)
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--deadline-minutes", type=int, default=DEFAULT_DEADLINE_MINUTES)
    parser.add_argument("--reserve", type=int, default=DEFAULT_RESERVE)
    parser.add_argument("--expect-sha", help="fail as a monitor error if the run is for another commit")
    args = parser.parse_args(argv)
    if args.interval < MIN_INTERVAL:
        parser.error(f"--interval must be at least {MIN_INTERVAL} seconds")
    if args.max_requests < 1 or args.deadline_minutes < 1 or args.reserve < 0 or args.run_id < 1:
        parser.error("--max-requests, --deadline-minutes and RUN_ID must be positive; --reserve >= 0")

    try:
        outcome = watch(
            _gh_fetch(args.repo, args.run_id),
            interval=args.interval,
            max_requests=args.max_requests,
            deadline=args.deadline_minutes * 60,
            reserve=args.reserve,
            expect_sha=args.expect_sha,
        )
    except FileNotFoundError:
        print(f"{MONITOR_PREFIX} gh is not installed", file=sys.stderr)
        return EXIT_MONITOR_ERROR
    print(f"{outcome.message} ({outcome.requests} API requests)")
    return outcome.code


if __name__ == "__main__":
    sys.exit(main())
