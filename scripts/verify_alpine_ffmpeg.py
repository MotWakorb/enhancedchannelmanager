#!/usr/bin/env python3
"""Check Alpine's installed ffmpeg package against the recorded FFmpeg corpus.

Policy (bead enhancedchannelmanager-fvbx4): ECM installs
Alpine v3.24's signed ``ffmpeg`` package, 8.1.4-r0 or later, instead of its own
FFmpeg build. The reference keeps every capability the original owned build
registered, except the documented accepted losses, and still compares decoded
frames exactly. Only the ``#software:`` line, which names the libavformat
build, is left out of the frame comparison.

One input is the bounded exception. libjxl picks a SIMD path at run time, and
its decoded JPEG XL frame differs by one 8-bit step in a few samples between
paths (FMA x86 against non-FMA x86 and aarch64). That frame must keep the exact
framemd5 header and frame size, and its pixels may differ from the recorded
reference only within the recorded bound. Every other frame stays exact.

Capabilities Alpine's build adds beyond the owned one (QSV, VA-API, Vulkan and
V4L2 codecs, capture devices, SRT/RIST/SFTP/ZeroMQ/Blu-ray protocols) are pinned
per category (bead enhancedchannelmanager-zazmk.4). Anything outside required,
accepted losses and the pinned additions fails until it is reviewed, because ECM
runs ffmpeg on untrusted input. The installed versions of the libraries that
decode the compared frames (libjxl, libopenmpt) are recorded for diagnosis.

This supplements, never replaces, the existing native-image/application gates.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "docker/alpine-native/ffmpeg-baseline.json"
REFERENCE_SHA256 = "35db09aa725abe8b1a6e8a1cbd98d7a323a6839c13518fe6cb3b854b9e3c0dda"
FIXTURE_HASHES = {
    "runtime_checks.py": "bd4af3a41ca5e67bbd5f5d310dd03f374ba53080d976dfacd12ceb559578a11a",
    "rare_inputs.json": "7be7374b29e2c4ac43871b2fb1dff27eaa599a8ef434c2c914c53ca9981c0071",
    "alpine_runtime_metadata.py": "708b842e3220d8a6a9bfd59058a9bba1810c5d6ec3345b09ecc6e5136f46a52a",
}
EXECUTABLES = {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
CATEGORIES = ("encoders", "decoders", "demuxers", "muxers", "filters", "protocols")
OWNED_FFMPEG = re.compile(
    r"(?:ff(?:mpeg|probe|play)"
    r"|lib(?:av(?:codec|device|filter|format|util)|sw(?:resample|scale)|postproc)"
    r"\.so(?:\..*)?)"
)
SEPARATOR = re.compile(r"\s*-{3,}\s*")
# Alpine packages whose bytes decide the compared synthetic.jxl/synthetic.mod
# frames; their installed versions are recorded, never compared.
FRAME_LIBRARIES = ("libjxl", "libopenmpt")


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
        pinned = set(reference["pinned_capability_additions"][kind])
        unreviewed = sorted(available - required - lost - pinned)
        if unreviewed:
            raise VerificationError(
                "unreviewed FFmpeg " + kind + ": " + ", ".join(unreviewed)
            )
        result[kind] = {
            "required": len(required),
            "additional": sorted(available & pinned),
            "pinned_additions_absent": sorted(pinned - available),
            "accepted_losses_absent": sorted(lost - available),
            "no_longer_required_present": sorted(lost & available),
        }
    return result


def frame_library_versions(command) -> dict:
    """Installed Alpine libraries that decode the compared frames.

    Exactly one installed package per library; its version and origin are
    recorded for diagnosis, never compared.
    """
    rows = json.loads(
        command(
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            *FRAME_LIBRARIES,
        )
    )
    result = {}
    for name in FRAME_LIBRARIES:
        found = [row for row in rows if isinstance(row, dict) and row.get("name") == name]
        if len(found) != 1 or not found[0].get("version"):
            raise VerificationError("expected exactly one installed " + name + " package")
        result[name] = {key: found[0].get(key) for key in ("version", "origin")}
    return result


def normalize_frames(text: str) -> str:
    return "".join(
        line
        for line in text.splitlines(keepends=True)
        if not line.startswith("#software:")
    )


def validate_frames(frames: dict, reference: dict, names) -> dict:
    """Exact comparison; reports every mismatching input, not just the first."""
    result = {}
    mismatched = []
    for name in names:
        actual = digest(normalize_frames(frames[name]).encode())
        if actual != reference["frames"][name]:
            mismatched.append(name)
        result[name] = actual
    if mismatched:
        raise VerificationError(
            "exact FFmpeg decoded frames mismatch: " + ", ".join(mismatched)
        )
    return result


def validate_bounded_frame(name: str, framemd5: str, raw: bytes, spec: dict) -> dict:
    """One decoded frame: exact header and size, pixels within the bound.

    ``raw`` is the same frame decoded to ``spec["pix_fmt"]`` rawvideo; its MD5
    must be the framemd5 frame hash, so both decodes are the one frame.
    """
    normalized = normalize_frames(framemd5)
    lines = normalized.splitlines()
    header = "".join(line + "\n" for line in lines if line.startswith("#"))
    data = [line for line in lines if line and not line.startswith("#")]
    observed = {
        "sha256": digest(normalized.encode()),
        "known_output": spec["observed_outputs"].get(digest(normalized.encode())),
    }

    def refuse(reason: str) -> VerificationError:
        return VerificationError(
            "bounded FFmpeg decoded frames mismatch: " + name + " (" + reason + ")"
        )

    if digest(header.encode()) != spec["header_sha256"]:
        raise refuse("framemd5 header differs")
    if len(data) != 1:
        raise refuse("expected exactly one frame")
    fields = [field.strip() for field in data[0].split(",")]
    expected_size = spec["width"] * spec["height"] * spec["bytes_per_pixel"]
    if len(fields) != 6 or fields[4] != str(expected_size) or len(raw) != expected_size:
        raise refuse("frame size differs")
    if hashlib.md5(raw, usedforsecurity=False).hexdigest() != fields[5]:
        raise refuse("raw frame is not the framemd5 frame")
    pixels = base64.b64decode(spec["reference_base64"], validate=True)
    if digest(pixels) != spec["reference_sha256"] or len(pixels) != expected_size:
        raise VerificationError("bounded FFmpeg frame reference identity mismatch")
    differences = [abs(left - right) for left, right in zip(raw, pixels)]
    observed["max_sample_difference"] = max(differences)
    observed["differing_samples"] = sum(1 for value in differences if value)
    if observed["max_sample_difference"] > spec["max_sample_difference"]:
        raise refuse(
            "sample difference "
            + str(observed["max_sample_difference"])
            + " exceeds "
            + str(spec["max_sample_difference"])
        )
    if observed["differing_samples"] > spec["max_differing_samples"]:
        raise refuse(
            str(observed["differing_samples"])
            + " differing samples exceed "
            + str(spec["max_differing_samples"])
        )
    return observed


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
        record["frame_libraries"] = frame_library_versions(checks.command)
        listings = {
            kind: checks.command(EXECUTABLES["ffmpeg"], "-hide_banner", "-" + kind)
            for kind in CATEGORIES
        }
        record["capabilities"] = validate_capabilities(listings, reference)
        record["existing_gate"] = checks.synthetic_rare_input_decode()
        bounded = reference["bounded_frames"]
        frames = {}
        raw = {}
        with tempfile.TemporaryDirectory(prefix="ecm-ffmpeg-fixtures-") as temporary:
            for name, fixture in checks.load_rare_inputs().items():
                if name not in reference["frames"] and name not in bounded:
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
                if name in bounded:
                    raw[name] = checks.command(
                        EXECUTABLES["ffmpeg"],
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(path),
                        "-frames:v",
                        "1",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        bounded[name]["pix_fmt"],
                        "-",
                        binary=True,
                    )
        record["frames"] = {
            "framemd5": frames,
            "observed_sha256": {
                name: digest(normalize_frames(text).encode())
                for name, text in sorted(frames.items())
            },
        }
        record["frames"]["bounded"] = {
            name: validate_bounded_frame(name, frames[name], raw[name], bounded[name])
            for name in sorted(bounded)
        }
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
        # The build log is the only place a failed image build leaves evidence.
        print(
            json.dumps(
                {
                    "machine": record["machine"],
                    "frame_libraries": record.get("frame_libraries"),
                    "frames": record.get("frames", {}).get("observed_sha256"),
                    "framemd5": record.get("frames", {}).get("framemd5"),
                    "failures": record["failures"],
                },
                indent=2,
            ),
            file=sys.stderr,
        )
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
