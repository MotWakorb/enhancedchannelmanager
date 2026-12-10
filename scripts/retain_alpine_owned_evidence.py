#!/usr/bin/env python3
"""Retain selected original public APK evidence, not source/signature clearance.

Used after the existing candidate installer authenticates and installs the owned
native package. Copies the original archive/receipt/public key only;
never copies private keys or changes runtime repositories/trusted key stores.
Independent native signature/installed DB/live/source checks remain mandatory.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

from alpine_owned_native import reviewed_package_basename
from build_native_runtime import BuildError, _require, owned_artifacts, sha256
from install_alpine_native import load_package
from verify_alpine_external_sources import unique


def canonical_directory(path: Path) -> None:
    _require(
        path.is_dir() and not path.is_symlink() and path.absolute() == path.resolve(),
        "regular canonical owned evidence directory required",
    )


def checked_file(
    path: Path, expected: str | None = None, *, maximum: int = 512 * 1024**2
) -> str:
    _require(
        path.is_file()
        and not path.is_symlink()
        and path.absolute() == path.resolve()
        and 0 < path.stat().st_size <= maximum,
        "regular canonical bounded owned evidence file required",
    )
    digest = sha256(path)
    _require(
        expected is None or digest == expected, "owned evidence input hash differs"
    )
    return digest


def retain(native: Path, architecture: str, output: Path) -> dict:
    _require(
        architecture in {"amd64", "arm64"},
        "reviewed owned evidence architecture required",
    )
    for directory in [native, output.parent]:
        canonical_directory(directory)
    _require(
        not output.exists() and not output.is_symlink(),
        "owned evidence output must be fresh",
    )
    receipt = native / "package-output.json"
    receipt_hash = checked_file(receipt, maximum=32 * 1024**2)
    try:
        decoded = json.loads(receipt.read_text(), object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise BuildError("invalid or ambiguous owned public evidence receipt") from exc
    _require(isinstance(decoded, dict), "owned evidence JSON objects required")
    native_record = load_package(native, architecture)
    _require(
        decoded == native_record,
        "original raw owned evidence receipt changed during validation",
    )
    _require(
        native_record["architecture"] == architecture,
        "owned evidence architecture differs",
    )
    _require(
        native_record["public_key"]["file"] == "ecm-build.pub",
        "reviewed owned public-key basenames required",
    )
    reviewed_package_basename(native_record)
    key = native / native_record["public_key"]["file"]
    checked_file(key, native_record["public_key"]["sha256"], maximum=16 * 1024)
    # Public-only PEM envelope, not a cryptographic validity/signature claim.
    # The exact original key is separately hash-bound and natively verified.
    _require(
        re.fullmatch(
            rb"-----BEGIN PUBLIC KEY-----\n(?:[A-Za-z0-9+/=]+\n)+-----END PUBLIC KEY-----\n",
            key.read_bytes(),
        )
        is not None,
        "only original public-key PEM evidence may be delivered",
    )
    selected = [
        (key, "native/" + key.name, native_record["public_key"]["sha256"]),
        (receipt, "native/package-output.json", receipt_hash),
        (
            native / native_record["package"]["file"],
            "native/" + native_record["package"]["file"],
            native_record["package"]["sha256"],
        ),
        (Path(__file__).resolve(), "recipe/retain_alpine_owned_evidence.py", None),
    ]
    bound = [
        (path, name, checked_file(path, expected)) for path, name, expected in selected
    ]
    _require(
        len(bound) == 4 and len({name for _, name, _ in bound}) == 4,
        "complete unique owned evidence selection required",
    )
    output.mkdir(mode=0o755)
    for path, name, digest in bound:
        target = output / name
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        target.chmod(0o644)
        _require(sha256(target) == digest, "copied owned evidence hash differs")
    result = {
        "schema_version": 1,
        "status": "SELECTED_ORIGINAL_OWNED_APK_EVIDENCE_COPIED_ONLY",
        "architecture": architecture,
        "selected_packages": 1,
        "files": owned_artifacts(output),
        "helper_sha256": sha256(Path(__file__)),
        "signature_verification_required": True,
        "full_runtime_source_acceptance": False,
        "scope": "Original signed ecm-owned-native APK archive, its raw receipt, the original-basename public key and trusted copier source. BusyBox is Alpine's signed package since bead enhancedchannelmanager-zazmk.1 and has no owned evidence. No private key or runtime trust/repository change. Public-only evidence transport, not cryptographic authentication, reproduced builds/tests, historical compiler linkage or complete source/advisory/MCP acceptance; independent native signature/DB/live/source composition remains required.",
    }
    with (output / "index.json").open("x") as stream:
        stream.write(json.dumps(result, sort_keys=True, indent=2) + "\n")
    (output / "index.json").chmod(0o644)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-packages", type=Path, required=True)
    parser.add_argument("--arch", choices=("amd64", "arm64"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    options = parser.parse_args()
    try:
        result = retain(options.native_packages, options.arch, options.output_dir)
    except (BuildError, OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, "owned public evidence delivery failed: " + str(exc) + "\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
