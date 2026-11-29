"""The shared channel-number vectors, asserted on the server side.

``frontend/src/utils/channelNumberVectors.json`` is read by this file AND by
``frontend/src/utils/channelNumberVectors.test.ts``, so a rule the browser and
the server must agree on is pinned once and checked twice. A missing fixture
is a hard failure, not a skip.
"""

import json
from pathlib import Path

import pytest

from channel_number_apply import numbers_match_baseline

# backend/tests/unit/... -> parents[3] is the repository root.
_FIXTURE_PATH = (
    Path(__file__).resolve().parents[3]
    / "frontend" / "src" / "utils" / "channelNumberVectors.json"
)


def _load() -> dict:
    assert _FIXTURE_PATH.is_file(), (
        f"shared vectors not found at {_FIXTURE_PATH}; if the file moved, move "
        "both test suites with it"
    )
    with open(_FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


_VECTORS = _load()


@pytest.mark.parametrize(
    "vector", _VECTORS["baselineComparisons"],
    ids=lambda v: f"{v['current']}-vs-{v['baseline']}",
)
def test_baseline_comparison_matches_the_shared_table(vector):
    """Bead enhancedchannelmanager-caulm."""
    assert numbers_match_baseline(vector["current"], vector["baseline"]) is vector["agree"]
