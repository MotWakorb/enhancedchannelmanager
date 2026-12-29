"""A CI watcher polls on a bounded budget and obeys the endpoint's rate headers.

Policy under test: ``scripts/gh_watch_budget.py`` (bead
enhancedchannelmanager-r7dww). On 2026-11-08 several ``gh run watch`` monitors
at the default 3-second interval were running when the shared REST quota ran
out; the monitors exited with HTTP 403 and that read like a failed workflow.
``/rate_limit`` claimed 4185 requests remaining while the run endpoint itself
answered remaining 0 with a reset time. The helper must:

* poll one run at a bounded interval and stop at a request budget or deadline;
* take its backoff from the polled endpoint's own ``Retry-After`` and
  ``x-ratelimit-remaining`` / ``x-ratelimit-reset`` headers, never from
  ``/rate_limit``, and back off rather than retry at once;
* report "the monitor could not read the run" (exit 3) apart from "the run did
  not succeed" (exit 1).

Fixtures in ``fixtures/gh_watch_budget`` use the ``gh api --include`` format.
Recorded 2026-12-13 from this repository's REST API, trimmed to the fields the
helper reads: ``run_completed_success.txt`` (run 49066702114),
``run_completed_failure.txt`` (run 49034574272), ``run_queued.txt`` (run
46923705987, still queued when recorded) and ``not_found_404.txt`` (run id 1).
Synthetic, because a quota cannot be exhausted on demand, with message text and
header names from GitHub's rate-limit documentation and numbers from the
incident: ``quota_exhausted_403.txt`` (remaining 0, reset 2026-11-08 03:29:43
UTC), ``contradictory_403.txt`` (a rate-limit refusal while remaining claims
4185) and ``secondary_limit_429.txt`` (``Retry-After: 90``).
"""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "gh_watch_budget.py"
FIXTURES = ROOT / "backend" / "tests" / "fixtures" / "gh_watch_budget"
REPO = "MotWakorb/enhancedchannelmanager"
INCIDENT_RESET = 1794108583  # 2026-11-08T03:29:43Z, from quota_exhausted_403.txt


@pytest.fixture(scope="module")
def gw():
    spec = importlib.util.spec_from_file_location("gh_watch_budget", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["gh_watch_budget"] = module
    spec.loader.exec_module(module)
    return module


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class Harness:
    """A fake clock, sleep and fetch: nothing here waits or touches GitHub."""

    def __init__(self, gw, responses: list[str | None], start: float) -> None:
        self.gw = gw
        self.responses = list(responses)
        self.now = start
        self.sleeps: list[float] = []
        self.fetches = 0
        self.log: list[str] = []

    def fetch(self):
        self.fetches += 1
        text = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return None if text is None else self.gw.parse_gh_include(text)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0, "a zero or negative wait is a retry without backoff"
        self.sleeps.append(seconds)
        self.now += seconds

    def run(self, **kwargs):
        options = {"interval": 60, "max_requests": 50, "deadline": 4 * 3600}
        options.update(kwargs)
        return self.gw.watch(
            self.fetch,
            clock=lambda: self.now,
            sleep=self.sleep,
            log=self.log.append,
            **options,
        )


# --- parsing -----------------------------------------------------------------


def test_parses_recorded_gh_include_output(gw):
    response = gw.parse_gh_include(_text("run_completed_success.txt"))
    assert response.status == 200
    assert response.headers["x-ratelimit-remaining"] == "4919"
    assert response.json()["conclusion"] == "success"


def test_parses_crlf_and_mixed_case_headers(gw):
    text = "HTTP/1.1 429 Too Many Requests\r\nretry-after: 7\r\n\r\n{}"
    response = gw.parse_gh_include(text)
    assert response.status == 429
    assert response.headers["retry-after"] == "7"


def test_output_without_status_line_is_unreadable(gw):
    assert gw.parse_gh_include("") is None
    assert gw.parse_gh_include("error connecting to api.github.com\n") is None


def test_polls_only_the_run_endpoint_never_rate_limit(gw):
    command = gw.gh_command(REPO, 49066702114)
    assert command == ["gh", "api", "--include", f"repos/{REPO}/actions/runs/49066702114"]
    assert not any("rate_limit" in part for part in command)


# --- completion and real failure ---------------------------------------------


def test_completion_exits_zero_with_one_request(gw):
    h = Harness(gw, [_text("run_completed_success.txt")], start=1_800_000_000)
    outcome = h.run()
    assert outcome.code == gw.EXIT_SUCCESS == 0
    assert outcome.requests == 1
    assert h.sleeps == []


def test_real_job_failure_is_run_failed_not_monitor_error(gw):
    h = Harness(
        gw,
        [_text("run_queued.txt"), _text("run_completed_failure.txt")],
        start=1_800_000_000,
    )
    outcome = h.run()
    assert outcome.code == gw.EXIT_RUN_FAILED == 1
    assert "conclusion=failure" in outcome.message
    assert "Stable Alpine Native Python Acceptance" in outcome.message
    assert h.sleeps == [60]


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "skipped", "neutral"])
def test_any_conclusion_but_success_is_run_failed(gw, conclusion):
    text = _text("run_completed_failure.txt").replace(
        '"conclusion": "failure"', f'"conclusion": "{conclusion}"'
    )
    outcome = Harness(gw, [text], start=1_800_000_000).run()
    assert outcome.code == gw.EXIT_RUN_FAILED
    assert f"conclusion={conclusion}" in outcome.message


def test_monitor_and_run_failure_exit_codes_differ(gw):
    assert len({gw.EXIT_SUCCESS, gw.EXIT_RUN_FAILED, gw.EXIT_USAGE, gw.EXIT_MONITOR_ERROR}) == 4


# --- pending publication: bounded interval, budget, deadline -----------------


def test_pending_run_polls_at_the_interval_until_the_budget_is_spent(gw):
    h = Harness(gw, [_text("run_queued.txt")], start=1_800_000_000)
    outcome = h.run(interval=60, max_requests=4)
    assert outcome.code == gw.EXIT_MONITOR_ERROR == 3
    assert outcome.requests == 4 == h.fetches
    assert h.sleeps == [60, 60, 60]
    assert "budget" in outcome.message
    assert "status=queued" in outcome.message


def test_pending_run_stops_before_the_deadline_without_a_wasted_request(gw):
    h = Harness(gw, [_text("run_queued.txt")], start=1_800_000_000)
    outcome = h.run(interval=60, deadline=150)
    assert outcome.code == gw.EXIT_MONITOR_ERROR
    assert h.fetches == 3  # t=0, 60, 120; the t=180 poll would pass the deadline
    assert "deadline" in outcome.message


def test_pending_then_completion(gw):
    h = Harness(
        gw,
        [_text("run_queued.txt"), _text("run_queued.txt"), _text("run_completed_success.txt")],
        start=1_800_000_000,
    )
    outcome = h.run(interval=30)
    assert outcome.code == gw.EXIT_SUCCESS
    assert h.sleeps == [30, 30]


# --- quota exhausted -----------------------------------------------------------


def test_quota_exhausted_waits_for_the_endpoint_reset(gw):
    start = INCIDENT_RESET - 600
    h = Harness(
        gw,
        [_text("quota_exhausted_403.txt"), _text("run_completed_success.txt")],
        start=start,
    )
    outcome = h.run()
    assert outcome.code == gw.EXIT_SUCCESS
    assert h.fetches == 2
    assert len(h.sleeps) == 1
    assert INCIDENT_RESET <= start + h.sleeps[0] <= INCIDENT_RESET + 10
    assert any("rate limit" in line for line in h.log)


def test_quota_exhausted_past_the_deadline_gives_up_without_polling(gw):
    start = INCIDENT_RESET - 3600
    h = Harness(gw, [_text("quota_exhausted_403.txt")], start=start)
    outcome = h.run(deadline=600)
    assert outcome.code == gw.EXIT_MONITOR_ERROR
    assert h.fetches == 1
    assert h.sleeps == []
    assert "rate limit" in outcome.message
    assert "not a run failure" in outcome.message


def test_success_response_with_zero_remaining_still_waits_for_reset(gw):
    queued = _text("run_queued.txt").replace(
        "X-Ratelimit-Remaining: 4917", "X-Ratelimit-Remaining: 0"
    ).replace("X-Ratelimit-Reset: 1797139440", f"X-Ratelimit-Reset: {INCIDENT_RESET}")
    start = INCIDENT_RESET - 900
    h = Harness(gw, [queued, _text("run_completed_success.txt")], start=start)
    h.run(interval=60)
    assert start + h.sleeps[0] >= INCIDENT_RESET


def test_remaining_below_reserve_yields_the_shared_quota_until_reset(gw):
    queued = _text("run_queued.txt").replace(
        "X-Ratelimit-Remaining: 4917", "X-Ratelimit-Remaining: 40"
    ).replace("X-Ratelimit-Reset: 1797139440", f"X-Ratelimit-Reset: {INCIDENT_RESET}")
    start = INCIDENT_RESET - 900
    h = Harness(gw, [queued, _text("run_completed_success.txt")], start=start)
    h.run(interval=60, reserve=100)
    assert start + h.sleeps[0] >= INCIDENT_RESET


# --- contradictory rate metadata -------------------------------------------------


def test_refusal_while_remaining_claims_quota_backs_off_instead_of_retrying(gw):
    # remaining=4185 must not be read as "safe to retry now".
    h = Harness(
        gw,
        [
            _text("contradictory_403.txt"),
            _text("contradictory_403.txt"),
            _text("contradictory_403.txt"),
            _text("run_completed_success.txt"),
        ],
        start=INCIDENT_RESET - 7200,
    )
    outcome = h.run(interval=15)
    assert outcome.code == gw.EXIT_SUCCESS
    assert h.sleeps == [60, 120, 240]


def test_zero_remaining_with_a_reset_already_past_waits_at_least_the_interval(gw):
    h = Harness(
        gw,
        [_text("quota_exhausted_403.txt"), _text("run_completed_success.txt")],
        start=INCIDENT_RESET + 3600,
    )
    outcome = h.run(interval=45)
    assert outcome.code == gw.EXIT_SUCCESS
    assert h.sleeps[0] >= 45


def test_retry_after_governs_a_secondary_limit(gw):
    h = Harness(
        gw,
        [_text("secondary_limit_429.txt"), _text("run_completed_success.txt")],
        start=INCIDENT_RESET - 7200,
    )
    h.run(interval=15)
    assert h.sleeps == [90]


def test_unparseable_rate_headers_fall_back_to_backoff(gw):
    text = _text("quota_exhausted_403.txt").replace(
        f"X-Ratelimit-Reset: {INCIDENT_RESET}", "X-Ratelimit-Reset: soon"
    )
    h = Harness(gw, [text, _text("run_completed_success.txt")], start=INCIDENT_RESET - 600)
    h.run(interval=15)
    assert h.sleeps == [60]


# --- the monitor could not read --------------------------------------------------


def test_not_found_is_a_monitor_error_without_retry(gw):
    h = Harness(gw, [_text("not_found_404.txt")], start=1_800_000_000)
    outcome = h.run()
    assert outcome.code == gw.EXIT_MONITOR_ERROR
    assert h.fetches == 1
    assert "HTTP 404" in outcome.message
    assert "not a run failure" in outcome.message


def test_transport_failures_back_off_then_give_up(gw):
    h = Harness(gw, [None], start=1_800_000_000)
    outcome = h.run(interval=20)
    assert outcome.code == gw.EXIT_MONITOR_ERROR
    assert h.fetches == gw.MAX_CONSECUTIVE_ERRORS
    assert h.sleeps == [20, 40, 80, 160]


def test_one_transport_failure_then_completion(gw):
    h = Harness(gw, [None, _text("run_completed_success.txt")], start=1_800_000_000)
    assert h.run(interval=20).code == gw.EXIT_SUCCESS


def test_server_error_is_retried_with_backoff(gw):
    text = "HTTP/2.0 502 Bad Gateway\n\n{}"
    h = Harness(gw, [text, _text("run_completed_success.txt")], start=1_800_000_000)
    assert h.run(interval=20).code == gw.EXIT_SUCCESS
    assert h.sleeps == [20]


def test_wrong_head_sha_is_a_monitor_error(gw):
    h = Harness(gw, [_text("run_completed_success.txt")], start=1_800_000_000)
    outcome = h.run(expect_sha="0" * 40)
    assert outcome.code == gw.EXIT_MONITOR_ERROR
    assert "head_sha" in outcome.message


def test_matching_head_sha_passes(gw):
    h = Harness(gw, [_text("run_completed_success.txt")], start=1_800_000_000)
    outcome = h.run(expect_sha="854f5629d391ac24801f5a4a4b2502c85500fdf8")
    assert outcome.code == gw.EXIT_SUCCESS


# --- command line ------------------------------------------------------------------


def _fake_gh(tmp_path: Path, fixture: str, exit_code: int) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{tmp_path}/calls"\n'
        f'cat "{FIXTURES / fixture}"\n'
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    return {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize(
    ("fixture", "gh_exit", "expected"),
    [
        ("run_completed_success.txt", 0, 0),
        ("run_completed_failure.txt", 0, 1),
        ("not_found_404.txt", 1, 3),
    ],
)
def test_cli_end_to_end_through_gh(tmp_path, fixture, gh_exit, expected):
    env = _fake_gh(tmp_path, fixture, gh_exit)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", REPO, "49066702114"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert result.returncode == expected, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls == [f"api --include repos/{REPO}/actions/runs/49066702114"]


@pytest.mark.parametrize("args", [["--interval", "3"], ["--max-requests", "0"], ["not-a-run-id"]])
def test_cli_rejects_unbounded_or_bad_arguments(args):
    argv = [sys.executable, str(SCRIPT), "--repo", REPO]
    argv += args if args == ["not-a-run-id"] else [*args, "49066702114"]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 2
