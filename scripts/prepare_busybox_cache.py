#!/usr/bin/env python3
"""Acquire the approved BusyBox source before offline compilation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from build_busybox_provider import load_manifest
from build_native_runtime import BuildError, _require, fetch_input

ROOT = Path(__file__).resolve().parents[1]
# The manifest's own source URL (busybox.net) is always the first route. These
# mirrors serve the byte-identical archive; every route is held to the
# manifest's pinned sha256 and size, so a mirror can only supply the reviewed
# bytes. Checked 2026-11-28: Alpine distfiles v3.24 and v3.23 both serve
# busybox-1.37.0.tar.bz2 with the manifest sha256 and 2565764 bytes.
MIRRORS = (
    "https://distfiles.alpinelinux.org/distfiles/v3.24/busybox-1.37.0.tar.bz2",
)


def routes(source: dict) -> list[str]:
    urls = [source["url"], *MIRRORS]
    _require(len(set(urls)) == len(urls), "BusyBox source routes must be distinct")
    _require(
        all(url.rsplit("/", 1)[1] == source["filename"] for url in urls),
        "BusyBox source routes must serve the pinned filename",
    )
    return urls


def fetch_pinned(source: dict, target: Path) -> str:
    """Fetch the pinned source from its ordered routes; return the route used.

    Only a failed fetch (network or HTTP error, after the shared per-route
    retries) moves on to the next route. A fetch that completes but does not
    match the pinned sha256 and size is fatal: it is never skipped in favour of
    another route. Mirrors scripts/prepare_musllinux_gnu_sources.fetch_pinned.
    """
    failures = []
    for url in routes(source):
        try:
            fetch_input(
                {"sha256": source["sha256"], "size": source["size"], "url": url},
                target,
                None,
            )
        except BuildError as exc:
            # A failed fetch leaves no destination behind; anything else,
            # including an identity mismatch on downloaded bytes, is fatal.
            if not str(exc).startswith("fetch failed: ") or target.exists():
                raise
            failures.append(str(exc))
            print(f"route unavailable, trying next pinned route: {exc}", flush=True)
            continue
        print(f"fetched {source['sha256']} from {url}", flush=True)
        return url
    raise BuildError(
        f"fetch failed on all {len(failures)} pinned routes: " + "; ".join(failures)
    )


def prepare(output: Path) -> None:
    _require(
        not output.exists() and not output.is_symlink(),
        "BusyBox source cache must be fresh",
    )
    recipe = load_manifest(ROOT / "docker/alpine-busybox/manifest.json")
    output.mkdir(parents=True)
    fetch_pinned(recipe["source"], output / recipe["source"]["sha256"])
    (output / "input-plan.json").write_text(
        json.dumps(recipe["source"], sort_keys=True, indent=2) + "\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.output_dir)


if __name__ == "__main__":
    main()
