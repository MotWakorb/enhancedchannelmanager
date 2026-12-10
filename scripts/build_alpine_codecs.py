#!/usr/bin/env python3
"""Shared helpers for ECM's remaining owned stable-Alpine builders.

The file name is historical. It used to build ECM's own Codec2/TwoLAME/Shine
for ECM's own FFmpeg. Policy: FFmpeg is Alpine's signed ``ffmpeg`` package
(bead enhancedchannelmanager-fvbx4), so that build and its recipe are gone,
the owned security-library (librsvg) builder is gone (bead
enhancedchannelmanager-zazmk.3) and so is the owned BusyBox builder (bead
enhancedchannelmanager-zazmk.1), and so is the owned gosu builder (bead
enhancedchannelmanager-zazmk.2; Alpine's su-exec replaces it). The resdet
builder and the packager still import the platform and location helpers below,
so the file keeps its name.

Never invoke on a host or application runtime.
"""

from __future__ import annotations

import re
from pathlib import Path

from build_native_runtime import ARCHES, BuildError, _require, run, sha256

__all__ = ["BuildError", "apply_patch", "create_locations", "validate_platform"]


def validate_platform(release: str, machine: str, arch: str) -> None:
    _require(
        re.fullmatch(r"3\.24\.\d+", release.strip()) is not None
        and arch in ARCHES
        and machine == ARCHES[arch][0],
        "stable Alpine native platform mismatch",
    )


def create_locations(work: Path, output: Path) -> None:
    paths = [work, output]
    _require(
        all(not p.exists() and not p.is_symlink() for p in paths)
        and work.resolve() != output.resolve()
        and not work.resolve().is_relative_to(output.resolve())
        and not output.resolve().is_relative_to(work.resolve()),
        "build locations must be new and disjoint",
    )
    work.mkdir(parents=True)
    output.mkdir(parents=True)


def apply_patch(record: dict, assets: Path, source: Path, env: dict) -> dict:
    patch = assets / record["file"]
    _require(sha256(patch) == record["sha256"], "codec patch checksum mismatch")
    for witness in record["witnesses"]:
        path = source / witness["path"]
        _require(
            path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(source.resolve())
            and sha256(path) == witness["before_sha256"],
            "codec patch preimage mismatch",
        )
    status = run(
        ["/usr/bin/patch", "--batch", "--fuzz=0", "-p1", "--input", str(patch)],
        cwd=source,
        env=env,
    )
    for witness in record["witnesses"]:
        _require(
            sha256(source / witness["path"]) == witness["after_sha256"],
            "codec patch postimage mismatch",
        )
    return {**record, "apply_output": status}
