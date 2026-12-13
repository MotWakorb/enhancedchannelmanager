#!/usr/bin/env python3
"""Fetch the complete reviewed native inputs before networkless compilation.

FFmpeg, its codec libraries and JPEG XL are Alpine packages (bead
enhancedchannelmanager-fvbx4): they arrive signed from the stable feed in the
image stages, not as owned source inputs here. The owned librsvg build is
removed (bead enhancedchannelmanager-zazmk.3), so only resdet is fetched.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from build_alpine_resdet import source_input as resdet_input
from build_native_runtime import BuildError, _require, fetch_input
from source_cache import SourceCacheError, host_arch, resolve

ROOT = Path(__file__).resolve().parents[1]


def inputs() -> list[dict]:
    return [resdet_input(ROOT / "sbom/native-dependencies.json")]


def prepare(output: Path, cache: Path | None = None) -> None:
    _require(
        not output.exists() and not output.is_symlink(), "source cache must be fresh"
    )
    plan = inputs()
    if cache is not None:
        # An explicit cache is complete or refused: a missing entry never
        # falls back to the network (bead bt3p3). fetch_input rehashes the
        # entries that are present.
        for item in plan:
            cached = cache / item["sha256"]
            _require(
                cached.is_file() and not cached.is_symlink(),
                f"cached input missing: {item['url']}",
            )
    output.mkdir(parents=True)
    for item in plan:
        fetch_input(item, output / item["sha256"], cache)
    (output / "input-plan.json").write_text(json.dumps(plan, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--source-cache",
        type=Path,
        help="verified CI source cache root (scripts/source_cache.py); empty means fetch",
    )
    args = parser.parse_args()
    try:
        cache = None
        if args.source_cache is not None:
            # resdet's inputs are architecture-independent, but the marker
            # binds the whole per-arch plan, so resolve against this host's.
            cache = resolve(args.source_cache, "native", host_arch())
        prepare(args.output_dir, cache)
    except (BuildError, SourceCacheError, OSError, ValueError) as exc:
        raise SystemExit(f"Alpine input preparation failed: {exc}") from exc


if __name__ == "__main__":
    main()
