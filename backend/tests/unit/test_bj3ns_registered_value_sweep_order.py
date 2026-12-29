"""A registered value is swept before the URL rules can cut it in two.

Bead ``enhancedchannelmanager-bj3ns``. The registered-value sweep ran last. A
password such as ``Ab&x=Zq9secret`` in a query string was first masked by the
credential-named query rule only up to the ``&``, so the sweep then no longer
found the whole value and ``&x=Zq9secret`` stayed in the log line. The sweep
now runs first in ``_redact_persistent_string`` (every log sink and
``ecm.log``), so ``redact_log_diagnostic`` and the MCP server's copy get the
same order.

The values are synthetic and patterned (docs/pytest_conventions.md); each
holds one of the characters a URL rule treats as a boundary.
"""
import importlib.util
import re
from pathlib import Path

import pytest

import log_utils
from log_utils import _redact_persistent_string, redact_log_diagnostic, register_sensitive_values

MCP_MODULE_PATH = Path(__file__).resolve().parents[3] / "mcp-server" / "log_redaction.py"

VALUES = {
    "ampersand-equals": "Ab&x=Zq9bj3nsK",
    "percent": "Pq%41rT9bj3nsM",
    "slash": "Lm/n0Ov8bj3nsR",
    "spaces": "Hj k7 Tz9bj3nsW",
}
# Every piece of a value between its boundary characters, so a value cut in
# two at a boundary is caught by the piece left behind.
PIECE_SPLIT_RE = re.compile(r"[&=%/ ]")


def _pieces(value):
    return [piece for piece in PIECE_SPLIT_RE.split(value) if len(piece) >= 2]


def _contexts(value):
    return {
        "query": f"http://bj3ns-provider.example/get.php?username=bj3nsuser&password={value}&type=m3u",
        "status-error": (
            "Client error '401 Unauthorized' for url "
            f"'http://bj3ns-provider.example/player_api.php?username=bj3nsuser&password={value}'"
        ),
        "key-value": f"login failed password={value} retry",
        "bare": f"provider rejected {value} for bj3nsuser",
    }


@pytest.fixture(autouse=True)
def registered_values():
    log_utils._reset_sensitive_values_for_tests()
    register_sensitive_values(*VALUES.values())
    yield
    log_utils._reset_sensitive_values_for_tests()


@pytest.fixture(scope="module")
def mcp_redaction():
    spec = importlib.util.spec_from_file_location("ecm_mcp_log_redaction_bj3ns", MCP_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_fully_redacted(out, value):
    leftovers = [piece for piece in _pieces(value) if piece in out]
    assert leftovers == [], f"value pieces left in {out!r}"


CASES = [
    (name, context)
    for name in VALUES
    for context in ("query", "status-error", "key-value", "bare")
]
CASE_IDS = [f"{name}-{context}" for name, context in CASES]


@pytest.mark.parametrize("name,context", CASES, ids=CASE_IDS)
def test_log_diagnostic_removes_the_whole_registered_value(name, context):
    value = VALUES[name]
    _assert_fully_redacted(redact_log_diagnostic(_contexts(value)[context]), value)


@pytest.mark.parametrize("name,context", CASES, ids=CASE_IDS)
def test_log_sink_scrub_removes_the_whole_registered_value(name, context):
    value = VALUES[name]
    _assert_fully_redacted(_redact_persistent_string(_contexts(value)[context]), value)


@pytest.mark.parametrize("name,context", CASES, ids=CASE_IDS)
def test_mcp_scrub_removes_the_whole_registered_value(mcp_redaction, name, context):
    value = VALUES[name]
    mcp_redaction.register_sensitive_values(value)
    _assert_fully_redacted(mcp_redaction.redact_text(_contexts(value)[context]), value)


def test_the_example_from_the_bead_no_longer_leaves_its_tail():
    register_sensitive_values("Ab&x=Zq9secret")
    out = redact_log_diagnostic(
        "Client error '401 Unauthorized' for url "
        "'http://bj3ns-provider.example/get.php?username=bj3nsuser&password=Ab&x=Zq9secret'"
    )
    assert "Zq9secret" not in out
    assert "***REDACTED***" in out
