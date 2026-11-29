"""The shared channel-number vectors, asserted on the server side.

``frontend/src/utils/channelNumberVectors.json`` is read by this file AND by
``frontend/src/utils/channelNumberVectors.test.ts``, so a rule the browser and
the server must agree on is pinned once and checked twice. A missing fixture
is a hard failure, not a skip.
"""

import json
from pathlib import Path

import pytest

from channel_number import channel_number_ticks
from channel_number_apply import _slot_key as apply_slot_key
from channel_number_apply import numbers_match_baseline, same_channel_number
from channel_number_plan import _same_number as plan_same_number
from channel_number_plan import _slot_key as plan_slot_key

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


@pytest.mark.parametrize("vector", _VECTORS["tenthsTicks"], ids=lambda v: str(v["value"]))
def test_tenths_ticks_match_the_shared_table(vector):
    """Bead enhancedchannelmanager-0l16v: round half to even, on every path."""
    value = vector["value"]
    assert channel_number_ticks(value) == vector["tick"]
    # The two slot keys compare the same tick, not a re-derivation of it.
    assert apply_slot_key(value) == f"t{vector['tick']}"
    assert plan_slot_key(value) == f"t{vector['tick']}"


@pytest.mark.parametrize(
    "vector", _VECTORS["sameSlot"], ids=lambda v: f"{v['a']}-vs-{v['b']}",
)
def test_same_slot_matches_the_shared_table(vector):
    assert same_channel_number(vector["a"], vector["b"]) is vector["same"]
    assert plan_same_number(vector["a"], vector["b"]) is vector["same"]


@pytest.mark.parametrize(
    "vector", _VECTORS["baselineComparisons"],
    ids=lambda v: f"{v['current']}-vs-{v['baseline']}",
)
def test_baseline_comparison_matches_the_shared_table(vector):
    """Bead enhancedchannelmanager-caulm."""
    assert numbers_match_baseline(vector["current"], vector["baseline"]) is vector["agree"]
