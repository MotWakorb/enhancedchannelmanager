"""Keep the docs-only lane's test set complete (bead enhancedchannelmanager-wf6dq.29).

A change confined to the docs allowlist in ``scripts/classify_changed_paths.py``
runs only the backend tests marked ``docs_content`` (``pytest -m
docs_content``). That is safe only if every test that reads an allowlisted
path carries the marker. This plugin enforces it by behaviour, not by grep:

* a ``sys.addaudithook`` hook sees every ``open``, ``os.listdir`` and
  ``os.scandir`` the process makes (``Path.read_text``, ``glob`` and
  ``os.walk`` all go through these);
* ``os.stat`` and ``os.lstat`` raise no audit event, so the plugin wraps
  them, which is what ``Path.exists()``, ``Path.is_file()`` and
  ``os.path.exists()`` call: a test that only checks a doc is present still
  breaks when a docs-only change deletes or renames it;
* while a test's setup, call or teardown runs, or while a test module is
  imported, any touched path the classifier puts on the docs allowlist (or a
  listing of a directory under ``docs/``) is recorded against that test or
  module;
* an unmarked test with a recorded read fails at teardown, and every unmarked
  test in a module that read docs at import fails at setup, naming the marker
  and the paths.

It runs in every backend pytest run, CI's full suite included, so a new
doc-reading test without the marker fails on the pull request that adds it.

Limits, stated so nobody mistakes them for coverage:

* reads made by a child process (``subprocess``) are invisible to the hook;
* a fixture wider than function scope that reads docs is charged to the first
  test that requests it, so put ``pytestmark = pytest.mark.docs_content`` on
  the whole module when a shared fixture reads docs;
* listing the repository root is not counted, so a test that only notices
  ``CHANGELOG.md`` by enumerating the root is not caught.

The repository root defaults to the checkout this file lives in.
``ECM_DOCS_LANE_ROOT`` overrides it, for this plugin's own tests.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

MARKER = "docs_content"
PLUGIN_NAME = "ecm_docs_lane_guard"
_CLASSIFIER = Path(__file__).resolve().parents[2] / "scripts" / "classify_changed_paths.py"
_WATCHED_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "os.stat"})
_LISTING_EVENTS = frozenset({"os.listdir", "os.scandir"})


def _load_predicate():
    spec = importlib.util.spec_from_file_location("_ecm_docs_lane_classifier", _CLASSIFIER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_docs_lane_path, module.DOCS_LANE_EXCLUDED_PREFIXES


class DocsLaneGuard:
    """Records allowlisted docs touched while a test or module import is active."""

    def __init__(self, root: Path):
        self.root = os.path.abspath(root)
        self._is_docs_lane_path, self._excluded = _load_predicate()
        self._active: str | None = None
        self.reads: dict[str, set[str]] = {}

    def begin(self, key: str) -> None:
        self._active = key

    def end(self) -> None:
        self._active = None

    def _relative(self, raw) -> str | None:
        if raw is None:
            raw = "."
        if isinstance(raw, int):
            return None
        absolute = os.path.abspath(os.fsdecode(raw))
        if absolute != self.root and not absolute.startswith(self.root + os.sep):
            return None
        return os.path.relpath(absolute, self.root).replace(os.sep, "/")

    def classify(self, event: str, raw) -> str | None:
        """Return the repository path when this event touches the docs lane."""
        rel = self._relative(raw)
        if rel is None:
            return None
        if event in _LISTING_EVENTS:
            if rel == "docs" or (
                rel.startswith("docs/") and not (rel + "/").startswith(self._excluded)
            ):
                return rel + "/"
            return None
        return rel if self._is_docs_lane_path(rel) else None

    def audit(self, event: str, args) -> None:
        # An audit hook runs inside every open() in the process. It must be
        # cheap when idle and must never raise into the caller.
        if self._active is None or event not in _WATCHED_EVENTS:
            return
        try:
            hit = self.classify(event, args[0] if args else None)
        except Exception:  # noqa: BLE001 - a hook must never break an open()
            return
        if hit is not None:
            self.reads.setdefault(self._active, set()).add(hit)


_GUARD: DocsLaneGuard | None = None


def _wrap_stat(name: str):
    original = getattr(os, name)

    def stat(path, *args, **kwargs):
        if _GUARD is not None:
            _GUARD.audit("os.stat", (path,))
        return original(path, *args, **kwargs)

    stat.__wrapped__ = original
    stat.__name__ = name
    # shutil and others ask `fn in os.supports_follow_symlinks` (and the
    # dir_fd/fd sets) before passing those keywords; a wrapper missing from
    # them silently loses its capabilities (shutil.copystat stops copying).
    for capabilities in (os.supports_follow_symlinks, os.supports_dir_fd,
                         os.supports_fd, os.supports_effective_ids):
        if original in capabilities:
            capabilities.add(stat)
    return stat


def _guard() -> DocsLaneGuard:
    # Audit hooks cannot be removed, so one guard and one hook per process.
    global _GUARD
    if _GUARD is None:
        root = os.environ.get("ECM_DOCS_LANE_ROOT") or str(Path(__file__).resolve().parents[2])
        _GUARD = DocsLaneGuard(Path(root))
        sys.addaudithook(_GUARD.audit)
        # importlib binds the posix module directly, so imports never pay for
        # this; pathlib and os.path look `os.stat` up at call time.
        os.stat = _wrap_stat("stat")
        os.lstat = _wrap_stat("lstat")
    return _GUARD


def _module_key(nodeid: str) -> str:
    return "collect::" + nodeid


def _message(nodeid: str, paths: set[str], when: str) -> str:
    listed = ", ".join(sorted(paths))
    return (
        f"{nodeid} reads documentation on the docs-only lane's allowlist {when} "
        f"({listed}) but is not marked `{MARKER}`. A pull request that changes "
        f"only docs runs nothing but `pytest -m {MARKER}`, so this test would "
        f"never see that change. Add `@pytest.mark.{MARKER}` (or "
        f"`pytestmark = pytest.mark.{MARKER}` for the module). See "
        f"backend/tests/_docs_lane_guard.py and bead enhancedchannelmanager-wf6dq.29."
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{MARKER}: reads files on the docs-only CI lane's allowlist; runs in that lane",
    )
    _guard()


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    if not isinstance(collector, pytest.Module):
        return (yield)
    guard = _guard()
    guard.begin(_module_key(collector.nodeid))
    try:
        return (yield)
    finally:
        guard.end()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    guard = _guard()
    module = item.getparent(pytest.Module)
    imported = guard.reads.get(_module_key(module.nodeid)) if module is not None else None
    if imported and item.get_closest_marker(MARKER) is None:
        pytest.fail(_message(item.nodeid, imported, "when its module is imported"),
                    pytrace=False)
    guard.begin(item.nodeid)
    try:
        return (yield)
    finally:
        guard.end()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    guard = _guard()
    guard.begin(item.nodeid)
    try:
        return (yield)
    finally:
        guard.end()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    guard = _guard()
    guard.begin(item.nodeid)
    try:
        result = yield
    finally:
        guard.end()
    touched = guard.reads.pop(item.nodeid, None)
    if touched and item.get_closest_marker(MARKER) is None:
        pytest.fail(_message(item.nodeid, touched, "while it runs"), pytrace=False)
    return result
