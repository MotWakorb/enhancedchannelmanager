#!/usr/bin/env python3
"""Verified CI cache of the pinned pre-build source inputs (bead bt3p3).

Build AMD64 and Build ARM64 fetched the same pinned inputs from upstream on
every run: resdet, the 77 musllinux wheels for the architecture and the GNU
source closure. This module keeps a copy between runs without ever widening
what the build trusts:

* The plan is read from the same pinned manifests the build's preparers read,
  and the cache key is the hash of that plan. Any pin change is a new key, so
  a cache for other pins is never restored (there are no restore-keys).
* ``prime`` runs on the CI runner before the build. It rehashes every restored
  entry against the plan, discards anything that does not match (a poisoned or
  truncated entry, a symlink, a file the plan does not name), fetches what is
  missing with the preparers' own verified fetchers, and only then writes the
  plan marker. A failed prime leaves no marker.
* ``resolve`` runs inside the build. The build context is either empty (no
  cache: the preparers fetch exactly as before) or carries a marker that must
  equal this build's own plan; anything else fails closed. The preparers then
  use their existing strict cache modes, which rehash every entry again and
  never fall back to the network for a missing or wrong one.

The cache is acceleration only. The preparers write the same delivered bytes
either way; only their build-time receipts record that an entry was a rehashed
cache copy rather than a download.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 1
MARKER = "source-cache.json"
GNU_PLAN = "input-plan.json"
COMPONENTS = ("native", "wheels", "gnu")
ARCHES = ("amd64", "arm64")
HOST_ARCHES = {"x86_64": "amd64", "aarch64": "arm64"}


class SourceCacheError(RuntimeError):
    """The source cache cannot be trusted for this build."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SourceCacheError(message)


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def host_arch() -> str:
    """The build's architecture, for preparers whose inputs are arch-neutral."""
    machine = platform.machine()
    _require(machine in HOST_ARCHES, f"unsupported build architecture: {machine}")
    return HOST_ARCHES[machine]


# The three manifest readers are the preparers' own, imported lazily so the
# preparers can import ``resolve`` from here without an import cycle.
def _native_inputs() -> list[dict]:
    from prepare_alpine_native_cache import inputs

    return inputs()


def _wheel_rows(arch: str) -> list[dict]:
    from prepare_musllinux_wheels import selection

    return selection(arch)


def _gnu_inputs() -> list[dict]:
    from prepare_musllinux_gnu_sources import source_inputs

    return source_inputs()[1]


def plan(arch: str) -> dict:
    _require(arch in ARCHES, "unknown source cache architecture")
    return {
        "schema": SCHEMA,
        "arch": arch,
        "native": [dict(item) for item in _native_inputs()],
        "wheels": [
            {
                "filename": row["filename"],
                "sha256": row["sha256"],
                "url": row["pypi_artifact"]["url"],
            }
            for row in _wheel_rows(arch)
        ],
        "gnu": [dict(row) for row in _gnu_inputs()],
    }


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def key(arch: str) -> str:
    digest = hashlib.sha256(_canonical(plan(arch))).hexdigest()
    return f"ecm-source-inputs-v{SCHEMA}-{arch}-{digest}"


def _marker(arch: str) -> dict:
    return {"key": key(arch), "plan": plan(arch)}


def _gnu_plan_text(rows: list[dict]) -> str:
    # Exactly what prepare_musllinux_gnu_sources requires of an explicit cache.
    return json.dumps(rows, sort_keys=True, indent=2) + "\n"


def _expected(current: dict) -> dict[str, dict]:
    """Relative path -> what must be there, for every entry the plan names."""
    expected = {}
    for item in current["native"]:
        expected[f"native/{item['sha256']}"] = {"component": "native", "item": item}
    for row in current["wheels"]:
        _require(
            Path(row["filename"]).name == row["filename"]
            and row["filename"] not in {"", ".", ".."},
            "unsafe pinned wheel filename",
        )
        expected[f"wheels/{row['filename']}"] = {"component": "wheels", "item": row}
    for row in current["gnu"]:
        expected[f"gnu/{row['sha256']}"] = {"component": "gnu", "item": row}
    for name in expected:
        digest = expected[name]["item"]["sha256"]
        _require(
            len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
            "unsafe pinned input digest",
        )
    return expected


def _fetch_upstream(component: str, item: dict, target: Path) -> None:
    """Fetch one pinned input with the preparer's own verified fetcher."""
    if component == "native":
        from build_native_runtime import fetch_input

        fetch_input(item, target, None)
    elif component == "wheels":
        from prepare_musllinux_wheels import acquire

        acquire(
            {
                "filename": item["filename"],
                "sha256": item["sha256"],
                "pypi_artifact": {"url": item["url"]},
            },
            target,
            None,
        )
    elif component == "gnu":
        from prepare_musllinux_gnu_sources import fetch_pinned

        fetch_pinned(item, target)
    else:  # pragma: no cover - guarded by _expected
        raise SourceCacheError("unknown source cache component")


def _matches(path: Path, item: dict) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    if "size" in item and path.stat().st_size != item["size"]:
        return False
    return _sha256(path) == item["sha256"]


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _prune(root: Path, allowed: set[str]) -> list[str]:
    """Remove every entry the plan does not name; return what was removed."""
    pruned = []
    for child in sorted(root.iterdir()):
        name = child.name
        if name == MARKER:
            continue
        if name not in COMPONENTS or child.is_symlink() or not child.is_dir():
            _remove(child)
            pruned.append(name)
            continue
        for entry in sorted(child.iterdir()):
            relative = f"{name}/{entry.name}"
            if relative in allowed:
                continue
            _remove(entry)
            pruned.append(relative)
    return pruned


def prime(arch: str, root: Path, *, fetch: bool = True) -> dict:
    """Make ``root`` hold exactly this plan's verified inputs, then mark it."""
    current = plan(arch)
    expected = _expected(current)
    _require(not root.is_symlink(), "source cache root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    _require(root.is_dir(), "source cache root must be a directory")
    marker = root / MARKER
    if marker.exists() or marker.is_symlink():
        marker.unlink()
    gnu_plan = f"gnu/{GNU_PLAN}"
    report = {
        "key": key(arch),
        "pruned": _prune(root, set(expected) | {gnu_plan}),
        "rejected": [],
        "reused": 0,
        "copied": 0,
        "fetched": 0,
    }
    for component in COMPONENTS:
        (root / component).mkdir(exist_ok=True)
    for relative, entry in sorted(expected.items()):
        path = root / relative
        item = entry["item"]
        if path.exists() or path.is_symlink():
            if _matches(path, item):
                report["reused"] += 1
                continue
            path.unlink()
            report["rejected"].append(relative)
        if entry["component"] == "gnu" and "local" in item:
            source = ROOT / item["local"]
            _require(_matches(source, item), f"retained GNU asset differs: {relative}")
            shutil.copyfile(source, path)
            report["copied"] += 1
        else:
            _require(
                fetch,
                f"source cache entry missing or failed identity check: {relative}",
            )
            _fetch_upstream(entry["component"], item, path)
            report["fetched"] += 1
        if not _matches(path, item):
            path.unlink(missing_ok=True)
            raise SourceCacheError(f"fetched input failed its pinned identity: {relative}")
    (root / gnu_plan).write_text(_gnu_plan_text(current["gnu"]))
    marker.write_text(json.dumps(_marker(arch), sort_keys=True, indent=2) + "\n")
    return report


def resolve(root: Path, component: str, arch: str) -> Path | None:
    """Return the component's cache directory for this build, or None to fetch.

    An empty build context means no cache. A non-empty one must carry the
    marker of exactly this build's plan; any other state fails closed.
    """
    _require(component in COMPONENTS, f"unknown source cache component: {component}")
    _require(
        root.is_dir() and not root.is_symlink(),
        "source cache root must be a directory",
    )
    if not any(root.iterdir()):
        return None
    marker = root / MARKER
    _require(
        marker.is_file() and not marker.is_symlink(),
        "non-empty source cache has no plan marker",
    )
    try:
        recorded = json.loads(marker.read_text())
    except ValueError as exc:
        raise SourceCacheError("unreadable source cache plan marker") from exc
    _require(
        recorded == _marker(arch),
        "source cache was primed for other pinned manifests than this build's",
    )
    path = root / component
    _require(
        path.is_dir() and not path.is_symlink(),
        f"source cache component directory missing: {component}",
    )
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    key_parser = commands.add_parser("key", help="print the cache key for an arch")
    key_parser.add_argument("--arch", choices=ARCHES, required=True)
    prime_parser = commands.add_parser("prime", help="verify and complete a cache")
    prime_parser.add_argument("--arch", choices=ARCHES, required=True)
    prime_parser.add_argument("--cache-dir", type=Path, required=True)
    prime_parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="fail instead of fetching a missing or rejected entry",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "key":
            print(key(args.arch))
            return 0
        report = prime(args.arch, args.cache_dir, fetch=not args.no_fetch)
    except Exception as exc:  # noqa: BLE001 - every failure must fail the step
        print(f"source cache failed closed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for relative in report["rejected"]:
        # A restored entry that fails its pinned identity is never used, but it
        # should never happen either: say so where the run summary shows it.
        print(
            f"::warning::Source cache entry {relative} failed its pinned identity"
            " check; it was discarded and refetched."
        )
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
