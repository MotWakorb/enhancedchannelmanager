"""Every dependency the frontend lockfile names has a package entry.

npm 11 on a developer host once wrote a ``frontend/package-lock.json`` that
omitted ``@emnapi/core`` and ``@emnapi/runtime``, the dependencies of
rolldown's optional wasm32 binding (and peers of ``@napi-rs/wasm-runtime``).
npm 11 accepted its own file; CI's npm 10 (Node 22) refused it in ``npm ci``
with EUSAGE "Missing ... from lock file", and the drift was found only in CI.

This test walks the lockfile (``lockfileVersion`` 3) the way npm resolves a
package: a dependency of the package at ``<path>`` is found at
``<path>/node_modules/<name>``, then in each ancestor's ``node_modules``, then
at the root ``node_modules/<name>``. For every package entry, each name in
``dependencies`` and ``optionalDependencies`` must resolve, and so must each
peer in ``peerDependencies`` unless ``peerDependenciesMeta`` marks it
optional, as npm 10 requires. The root entry's ``devDependencies`` must
resolve too. It checks presence only; version ranges are npm's business.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
# Overridable so an older or hand-edited lockfile can be run against this test.
LOCKFILE = Path(
    os.environ.get("FRONTEND_LOCKFILE", ROOT / "frontend" / "package-lock.json")
)


def _parent(path: str) -> str | None:
    """The next directory npm searches after ``path``, or None after the root.

    ``node_modules/a/node_modules/b`` -> ``node_modules/a`` -> ``""`` (root).
    Scoped names (``@scope/name``) stay whole because the split is on
    ``/node_modules/``.
    """
    if path == "":
        return None
    index = path.rfind("/node_modules/")
    if index != -1:
        return path[:index]
    return ""


def resolve(packages: dict, path: str, name: str) -> str | None:
    """The lockfile key ``name`` resolves to from the package at ``path``."""
    base: str | None = path
    while base is not None:
        candidate = f"{base}/node_modules/{name}" if base else f"node_modules/{name}"
        if candidate in packages:
            return candidate
        base = _parent(base)
    return None


def _required_names(path: str, entry: dict) -> list[tuple[str, str]]:
    fields = ["dependencies", "optionalDependencies"]
    if path == "":
        fields.append("devDependencies")
    required = [(field, name) for field in fields for name in entry.get(field, {})]
    meta = entry.get("peerDependenciesMeta", {})
    for name in entry.get("peerDependencies", {}):
        if not meta.get(name, {}).get("optional", False):
            required.append(("peerDependencies", name))
    return required


def unresolved(lock: dict) -> list[str]:
    """Every dependency named in ``lock`` that has no package entry."""
    packages = lock["packages"]
    missing = []
    for path, entry in packages.items():
        if entry.get("link"):
            # A workspace symlink; its target is its own entry.
            continue
        for field, name in _required_names(path, entry):
            if resolve(packages, path, name) is None:
                missing.append(f"{path or '<root>'} {field} {name}")
    return missing


@pytest.fixture(scope="module")
def lock() -> dict:
    return json.loads(LOCKFILE.read_text(encoding="utf-8"))


def test_lockfile_is_version_3(lock):
    assert lock["lockfileVersion"] == 3


def test_every_named_dependency_has_a_package_entry(lock):
    assert unresolved(lock) == []


# ─── The walk itself ─────────────────────────────────────────────────────────


def test_removing_the_emnapi_entries_is_caught(lock):
    """The exact drift npm 10 refused: both entries gone, both named."""
    broken = copy.deepcopy(lock)
    del broken["packages"]["node_modules/@emnapi/core"]
    del broken["packages"]["node_modules/@emnapi/runtime"]
    missing = unresolved(broken)
    assert missing
    assert {line.rsplit(" ", 1)[1] for line in missing} == {
        "@emnapi/core",
        "@emnapi/runtime",
    }
    # Named from both the binding's dependencies and the runtime's peers.
    assert any(
        line.startswith("node_modules/@rolldown/binding-wasm32-wasi dependencies ")
        for line in missing
    ), missing
    assert any(
        line.startswith("node_modules/@napi-rs/wasm-runtime peerDependencies ")
        for line in missing
    ), missing


def _lock(packages: dict) -> dict:
    return {"lockfileVersion": 3, "packages": {"": {}, **packages}}


def test_nested_copy_resolves_before_the_root():
    lock = _lock(
        {
            "node_modules/a": {"dependencies": {"b": "1"}},
            "node_modules/a/node_modules/b": {},
        }
    )
    assert resolve(lock["packages"], "node_modules/a", "b") == "node_modules/a/node_modules/b"
    assert unresolved(lock) == []


def test_ancestor_node_modules_resolves():
    lock = _lock(
        {
            "node_modules/a": {},
            "node_modules/a/node_modules/b": {"dependencies": {"c": "1"}},
            "node_modules/a/node_modules/c": {},
        }
    )
    assert unresolved(lock) == []


def test_sibling_nested_copy_does_not_resolve():
    """``b`` nested under ``x`` is not visible from ``a``."""
    lock = _lock(
        {
            "node_modules/a": {"dependencies": {"b": "1"}},
            "node_modules/x": {},
            "node_modules/x/node_modules/b": {},
        }
    )
    assert unresolved(lock) == ["node_modules/a dependencies b"]


def test_missing_optional_dependency_is_caught():
    lock = _lock({"node_modules/a": {"optionalDependencies": {"@s/b": "1"}}})
    assert unresolved(lock) == ["node_modules/a optionalDependencies @s/b"]


def test_required_peer_must_resolve_and_optional_peer_is_skipped():
    lock = _lock(
        {
            "node_modules/a": {
                "peerDependencies": {"p": "1", "q": "1"},
                "peerDependenciesMeta": {"q": {"optional": True}},
            }
        }
    )
    assert unresolved(lock) == ["node_modules/a peerDependencies p"]


def test_root_dev_dependencies_must_resolve():
    lock = {
        "lockfileVersion": 3,
        "packages": {"": {"devDependencies": {"vite": "1"}}, "node_modules/other": {}},
    }
    assert unresolved(lock) == ["<root> devDependencies vite"]


def test_scoped_parent_path_is_split_on_node_modules():
    assert _parent("node_modules/@s/a/node_modules/@t/b") == "node_modules/@s/a"
    assert _parent("node_modules/@s/a") == ""
    assert _parent("") is None
