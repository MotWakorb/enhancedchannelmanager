#!/usr/bin/env python3
"""Check Alpine's installed ffmpeg package against the recorded FFmpeg corpus.

PO decision 2026-12-09 (bead enhancedchannelmanager-fvbx4): ECM installs
Alpine v3.24's signed ``ffmpeg`` package, 8.1.4-r0 or later, instead of its own
FFmpeg build. The reference keeps every capability the original owned build
registered, except the documented accepted losses, and still compares decoded
frames exactly. Only the ``#software:`` line, which names the libavformat
build, is left out of the frame comparison.

This supplements, never replaces, the existing native-image/application gates.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "docker/alpine-native/ffmpeg-baseline.json"
REFERENCE_SHA256 = "cdcab0b0ca5ceb27479dd5f42376c0e039f30e3f83875964f5fe5889df066d4c"
FIXTURE_HASHES = {
    "runtime_checks.py": "4aab5e4c0bdba8494e01cf6f5e5650a652d96b5367ecbe40f63ff6bbc5d34708",
    "rare_inputs.json": "7be7374b29e2c4ac43871b2fb1dff27eaa599a8ef434c2c914c53ca9981c0071",
    "alpine_runtime_metadata.py": "698f265e4785671d21fe4761293f2f4ec30a02e4b23a1741f1b59d81bcc4f7f9",
}
EXECUTABLES = {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
CATEGORIES = ("encoders", "decoders", "demuxers", "muxers", "filters", "protocols")
OWNED_FFMPEG = re.compile(
    r"(?:ff(?:mpeg|probe|play)"
    r"|lib(?:av(?:codec|device|filter|format|util)|sw(?:resample|scale)|postproc)"
    r"\.so(?:\..*)?)"
)
SEPARATOR = re.compile(r"\s*-{3,}\s*")


class VerificationError(RuntimeError):
    """A bounded real-media or capability output differs from its reference."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_reference() -> dict:
    data = REFERENCE.read_bytes()
    if digest(data) != REFERENCE_SHA256:
        raise VerificationError("FFmpeg reference identity mismatch")
    return json.loads(data)


def listing_names(kind: str, text: str) -> set[str]:
    """Registered names of one ``ffmpeg -<kind>`` listing, never legend lines."""
    if kind == "protocols":
        if "\nInput:\n" not in text or "\nOutput:\n" not in text:
            raise VerificationError("malformed FFmpeg protocols listing")
        inputs, outputs = text.split("\nInput:\n", 1)[1].split("\nOutput:\n", 1)
        return {
            direction + ":" + line.strip()
            for direction, block in (("input", inputs), ("output", outputs))
            for line in block.splitlines()
            if line.strip()
        }
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if SEPARATOR.fullmatch(line)]
    if len(starts) != 1:
        raise VerificationError("malformed FFmpeg " + kind + " listing")
    names = set()
    for line in lines[starts[0] + 1 :]:
        if not line.strip():
            continue
        # Format listings keep three flag columns; codec and filter listings
        # lead with one flag token.
        fields = line[4:].split() if kind in {"demuxers", "muxers"} else line.split()[1:]
        if not fields:
            raise VerificationError("malformed FFmpeg " + kind + " listing")
        names.add(fields[0])
    return names


def validate_capabilities(listings: dict, reference: dict) -> dict:
    result = {}
    for kind in CATEGORIES:
        if kind not in listings:
            raise VerificationError("missing FFmpeg " + kind + " listing")
        available = listing_names(kind, listings[kind])
        required = set(reference["required_capabilities"][kind])
        missing = sorted(required - available)
        if missing:
            raise VerificationError(
                "missing required FFmpeg " + kind + ": " + ", ".join(missing)
            )
        lost = set(reference["accepted_capability_losses"][kind])
        result[kind] = {
            "required": len(required),
            "additional": sorted(available - required - lost),
            "accepted_losses_absent": sorted(lost - available),
            "no_longer_required_present": sorted(lost & available),
        }
    return result


def normalize_frames(text: str) -> str:
    return "".join(
        line
        for line in text.splitlines(keepends=True)
        if not line.startswith("#software:")
    )


def validate_frames(frames: dict, reference: dict, names) -> dict:
    result = {}
    for name in names:
        actual = digest(normalize_frames(frames[name]).encode())
        if actual != reference["frames"][name]:
            raise VerificationError("exact FFmpeg decoded frames mismatch: " + name)
        result[name] = actual
    return result


def vendor_executables(root: Path, which=shutil.which) -> dict:
    found = {name: which(name) for name in EXECUTABLES}
    if found != EXECUTABLES:
        raise VerificationError("Alpine ffmpeg executables required on PATH")
    copies = sorted(
        str(path.relative_to(root))
        for directory in ("usr/local/bin", "usr/local/lib", "usr/local/lib64")
        if (root / directory).is_dir()
        for path in (root / directory).iterdir()
        if OWNED_FFMPEG.fullmatch(path.name)
    )
    if copies:
        raise VerificationError(
            "owned FFmpeg copy shadows Alpine ffmpeg: " + ", ".join(copies)
        )
    return found


def verify(fixtures: Path, output: Path) -> None:
    if output.exists() or output.is_symlink():
        raise VerificationError("FFmpeg evidence must be fresh")
    reference = load_reference()
    for name, expected in FIXTURE_HASHES.items():
        if digest((fixtures / name).read_bytes()) != expected:
            raise VerificationError("existing FFmpeg fixture/check identity changed")
    spec = importlib.util.spec_from_file_location(
        "runtime_checks", fixtures / "runtime_checks.py"
    )
    if spec is None or spec.loader is None:
        raise VerificationError("existing native checks unavailable")
    checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checks)
    record = {
        "scope": reference["scope"],
        "reference_sha256": REFERENCE_SHA256,
        "machine": platform.machine(),
        "failures": [],
    }
    try:
        record["executables"] = vendor_executables(Path("/"))
        record["package"] = checks.alpine_metadata_adapter().ffmpeg_runtime_packages(
            checks.command
        )
        listings = {
            kind: checks.command(EXECUTABLES["ffmpeg"], "-hide_banner", "-" + kind)
            for kind in CATEGORIES
        }
        record["capabilities"] = validate_capabilities(listings, reference)
        record["existing_gate"] = checks.synthetic_rare_input_decode()
        frames = {}
        with tempfile.TemporaryDirectory(prefix="ecm-ffmpeg-fixtures-") as temporary:
            for name, fixture in checks.load_rare_inputs().items():
                if name not in reference["frames"]:
                    continue
                path = Path(temporary) / name
                path.write_bytes(fixture["data"])
                frames[name] = checks.command(
                    EXECUTABLES["ffmpeg"],
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(path),
                    "-t",
                    "0.2",
                    "-f",
                    "framemd5",
                    "-",
                )
        record["frames"] = {"framemd5": frames}
        record["frames"]["normalized_sha256"] = validate_frames(
            frames, reference, sorted(reference["frames"])
        )
        record["accepted_frame_losses"] = reference["accepted_frame_losses"]
    except (
        AssertionError,
        VerificationError,
        OSError,
        KeyError,
        subprocess.TimeoutExpired,
    ) as exc:
        record["failures"].append(str(exc))
    record["status"] = (
        "FAILED" if record["failures"] else "MATCHED_ALPINE_FFMPEG_REFERENCE_CORPUS"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(record, indent=2) + "\n")
    if record["failures"]:
        raise VerificationError("; ".join(record["failures"]))
    print(record["status"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures-dir", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    args = parser.parse_args()
    verify(args.fixtures_dir, args.output_file)


if __name__ == "__main__":
    main()
