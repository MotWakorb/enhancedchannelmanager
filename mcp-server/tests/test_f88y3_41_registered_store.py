"""The MCP registered-value store keeps retired keys (enhancedchannelmanager-f88y3.41).

The store held at most 32 values and evicted the oldest. Every credential
read re-registers the current keys, so they are always the newest and were
never the ones evicted; but each rotation adds up to three values, so a key
retired about ten rotations earlier stopped being swept, although the
backend never forgets a registered value (``log_utils.register_sensitive_values``:
a rotated credential can still turn up in a delayed error). The bound is now
256 distinct values, the swept spellings are computed once per change of the
store rather than on every log line, and the first eviction logs one WARNING
that names no value.

The secrets are built from patterned parts (the repo pytest conventions).
"""
import importlib.util
import logging
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "log_redaction.py"


def _fresh(name):
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _key(rotation: int, slot: str) -> str:
    return "Rk" + slot + "%04d" % rotation + "Fk" * 3


def test_keys_retired_by_many_rotations_are_still_swept():
    store = _fresh("ecm_mcp_store_rotations")
    rotations = 50
    for rotation in range(rotations):
        store.register_sensitive_values(_key(rotation, "b"), _key(rotation, "c"), _key(rotation, "m"))
    for rotation in range(rotations):
        for slot in "bcm":
            text = "delayed error quoting " + _key(rotation, slot)
            assert store.redact_text(text) == "delayed error quoting " + store.REDACTED


def test_store_is_bounded_and_keeps_the_newest():
    store = _fresh("ecm_mcp_store_bound")
    assert store._MAX_REGISTERED >= 256
    total = store._MAX_REGISTERED + 10
    for index in range(total):
        store.register_sensitive_values(_key(index, "x"))
    assert len(store._registered) == store._MAX_REGISTERED
    assert store.redact_text(_key(total - 1, "x")) == store.REDACTED
    assert store.redact_text(_key(0, "x")) == _key(0, "x")


def test_current_keys_survive_any_number_of_other_registrations():
    """Every credential read re-registers the current key, which moves it to
    the newest end, so it is never the value evicted."""
    store = _fresh("ecm_mcp_store_current")
    current = _key(9999, "k")
    for index in range(store._MAX_REGISTERED * 3):
        store.register_sensitive_values(_key(index, "o"))
        if index % 50 == 0:
            store.register_sensitive_values(current)
    store.register_sensitive_values(current)
    assert current in store._registered
    assert store.redact_text("key " + current) == "key " + store.REDACTED


def test_first_eviction_warns_once_without_the_value(caplog):
    store = _fresh("ecm_mcp_store_warning")
    with caplog.at_level(logging.WARNING):
        for index in range(store._MAX_REGISTERED + 3):
            store.register_sensitive_values(_key(index, "w"))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "registered" in r.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    for index in range(store._MAX_REGISTERED + 3):
        assert _key(index, "w") not in message


def test_forms_follow_direct_changes_to_the_store():
    """The cached spellings are keyed on the store's contents, so a test (or
    a reset) that edits ``_registered`` directly is never served stale forms."""
    store = _fresh("ecm_mcp_store_cache")
    value = _key(1, "z")
    store.register_sensitive_values(value)
    assert value in store.get_registered_sensitive_value_forms()
    with store._registered_lock:
        store._registered.clear()
    assert store.get_registered_sensitive_value_forms() == ()


@pytest.mark.parametrize("value", ["short7", None, "", "***REDACTED***"])
def test_values_that_would_rewrite_ordinary_text_are_not_registered(value):
    store = _fresh("ecm_mcp_store_reject")
    store.register_sensitive_values(value)
    assert store._registered == []
