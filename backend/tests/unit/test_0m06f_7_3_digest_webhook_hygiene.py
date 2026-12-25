"""M3U digest webhook follow-ups: the Low/Info review findings of 0m06f.7.1 /
7.2 and of the w17a3 include patterns (bead enhancedchannelmanager-0m06f.7.3).

Each test names its finding from the bead. I5 (the body-size comment) and
I6 / w17a3 L2 / L3 (behaviour now documented in
``docs/user_guide/settings/m3u-digest.md``) have no test of their own.
Credential fixtures are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import safe_regex
from tasks import m3u_digest
from tasks.m3u_digest import (
    M3UDigestTask,
    WEBHOOK_DIGEST_MAX_NAME_LENGTH,
    WebhookDigest,
    _DigestPayload,
    _PatternMatcher,
    _webhook_text,
    apply_exclude_filters,
    apply_include_filters,
)

BACKEND = Path(__file__).resolve().parents[2]
PASSWORD = "Hk3Vw9Rq" + "Lm2Tz8"


# ---------------------------------------------------------------------------
# L2: the provider name is scrubbed BEFORE it is cut
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("lead", [70, 80, 90])
def test_a_credential_url_straddling_the_name_cut_leaks_no_piece(lead):
    name = "n" * lead + f" http://ops:{PASSWORD}@provider-digest.invalid/get.php?password={PASSWORD}"
    assert len(name) > WEBHOOK_DIGEST_MAX_NAME_LENGTH
    text = _webhook_text(name)
    assert len(text) <= WEBHOOK_DIGEST_MAX_NAME_LENGTH
    assert not any(PASSWORD[i:i + 4] in text for i in range(len(PASSWORD) - 3)), text


# ---------------------------------------------------------------------------
# L4: destinations are sent concurrently
# ---------------------------------------------------------------------------
async def test_webhook_destinations_are_sent_concurrently(monkeypatch):
    state = {"active": 0, "peak": 0}

    class _Destination:
        last_error = "The webhook answered HTTP 500"

        def __init__(self, ok):
            self.ok = ok

        async def deliver(self, payload):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.01)
            state["active"] -= 1
            return self.ok

    task = M3UDigestTask()
    destinations = [("a", _Destination(True)), ("b", _Destination(True)),
                    ("c", _Destination(False)), ("broken", None)]
    monkeypatch.setattr(task, "_digest_webhook_destinations", lambda changes: destinations)
    digest = WebhookDigest(title="t", message="m", metadata={}, entity_id=None)
    assert await task._send_digest_webhooks([], digest) is False
    assert state["peak"] == 3

    monkeypatch.setattr(task, "_digest_webhook_destinations",
                        lambda changes: [("a", _Destination(True)), ("b", _Destination(True))])
    assert await task._send_digest_webhooks([], digest) is True


# ---------------------------------------------------------------------------
# CodeQL py/import-and-import-from
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("relative", [
    "tasks/m3u_digest.py",
    "tests/integration/test_0m06f71_task_webhook_toggle.py",
    "tests/integration/test_0m06f72_m3u_digest_webhook.py",
])
def test_no_module_is_imported_both_ways(relative):
    tree = ast.parse((BACKEND / relative).read_text())
    plain = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    from_ = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert plain & from_ == set()


# ---------------------------------------------------------------------------
# w17a3 L1: a timing-out pattern is dropped for the rest of the run
# ---------------------------------------------------------------------------
def test_safe_regex_search_can_raise_on_timeout():
    # The catastrophic pattern tests/unit/test_safe_regex.py uses.
    slow = safe_regex.compile(r"(a|aa)+b")
    text = "a" * 30 + "!"
    assert safe_regex.search(slow, text, timeout_ms=1) is None
    with pytest.raises(safe_regex.RegexTimeoutError):
        safe_regex.search(slow, text, timeout_ms=1, raise_on_timeout=True)


def _change(group, names=()):
    change = SimpleNamespace(
        group_name=group, change_type="streams_added", count=len(names),
        get_stream_names=lambda: list(names),
    )
    return change


@pytest.fixture
def slow_pattern(monkeypatch):
    """Make the pattern ``SLOW`` time out on every search, and count them."""
    calls = {"SLOW": 0}
    real = safe_regex.search

    def search(rx, value, **kwargs):
        if getattr(rx, "pattern", rx) == "SLOW":
            calls["SLOW"] += 1
            if kwargs.get("raise_on_timeout"):
                raise safe_regex.RegexTimeoutError("pattern timed out")
            return None
        return real(rx, value, **kwargs)

    monkeypatch.setattr(m3u_digest.safe_regex, "search", search)
    return calls


@pytest.mark.parametrize("apply", [apply_include_filters, apply_exclude_filters])
def test_a_timed_out_pattern_is_tried_once_per_run(apply, slow_pattern, caplog):
    changes = [_change(f"Group {i}", [f"Stream {i}"]) for i in range(50)]
    report: dict = {}
    with caplog.at_level(logging.WARNING, logger=m3u_digest.logger.name):
        apply(changes, ["SLOW", "^Group 1$"], ["SLOW"], report=report)
    assert slow_pattern["SLOW"] == 2  # once in the group list, once in the stream list
    assert report == {"patterns_timed_out": 2}
    warnings = [r for r in caplog.records if "timed out and is skipped" in r.getMessage()]
    assert len(warnings) == 2


def test_the_breaker_keeps_the_other_patterns(slow_pattern):
    changes = [_change("Sports"), _change("News")]
    kept = apply_include_filters(changes, ["SLOW", "^Sports$"], [], report={})
    assert [c.group_name for c in kept] == ["Sports"]


def test_a_matcher_without_a_report_still_drops_the_pattern(slow_pattern):
    matcher = _PatternMatcher([safe_regex.compile("SLOW")], "group include", None)
    assert matcher.matches("x") is False
    assert matcher.matches("y") is False
    assert slow_pattern["SLOW"] == 1
    assert not matcher


async def test_the_run_result_reports_timed_out_patterns(monkeypatch):
    task = M3UDigestTask()
    digest = WebhookDigest(title="t", message="m", metadata={}, entity_id=None)
    monkeypatch.setattr(task, "_fetch_account_names", AsyncMock(return_value=None))
    monkeypatch.setattr(task, "_build_digest_payload", lambda *a, **k: _DigestPayload(
        send_to_webhook=True, webhook_digest=digest, is_test=True, patterns_timed_out=2,
    ))
    monkeypatch.setattr(task, "_send_digest_webhooks", AsyncMock(return_value=True))
    result = await task.execute(force=True)
    assert result.success is True
    assert result.message.endswith("(2 digest patterns timed out and were skipped)")
    assert result.details["patterns_timed_out"] == 2


# ---------------------------------------------------------------------------
# w17a3 L4: stored pattern lists are cleaned
# ---------------------------------------------------------------------------
def test_pattern_lists_drop_blanks_and_duplicates():
    from routers.m3u_digest import _cleaned_patterns

    cleaned = _cleaned_patterns(["^Sports", "", "  ", "^Sports", " HD$", "^News"], "group include")
    assert cleaned == ["^Sports", " HD$", "^News"]


def test_pattern_lists_are_capped():
    from routers.m3u_digest import MAX_DIGEST_PATTERNS, _cleaned_patterns

    assert len(_cleaned_patterns([f"^g{i}$" for i in range(MAX_DIGEST_PATTERNS)], "group include")) \
        == MAX_DIGEST_PATTERNS
    with pytest.raises(HTTPException) as caught:
        _cleaned_patterns([f"^g{i}$" for i in range(MAX_DIGEST_PATTERNS + 1)], "group include")
    assert caught.value.status_code == 400
    # Duplicates do not count towards the cap.
    assert len(_cleaned_patterns(["^g$"] * (MAX_DIGEST_PATTERNS + 5), "group include")) == 1


def test_an_invalid_pattern_is_still_refused():
    from routers.m3u_digest import _cleaned_patterns

    with pytest.raises(HTTPException) as caught:
        _cleaned_patterns(["^(unclosed"], "stream exclude")
    assert caught.value.status_code == 400
    assert "stream exclude" in caught.value.detail
