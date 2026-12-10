#!/usr/bin/env python3
"""Verify delivered owned APK evidence against a live image, not full clearance.

Run trusted checkout code read-only inside the immutable candidate. Never execute
delivered recipes, import their Python, install packages or change runtime trust.
Compiler/static/language/advisory and complete runtime acceptance remain separate.
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import stat
import subprocess
from pathlib import Path

from alpine_owned_apk_v3 import verify_owned_apk
from alpine_owned_native import (
    reviewed_package_basename,
    COMPONENTS,
    PROVENANCE,
    bind_components,
    bind_live_paths,
    verify_sources,
)
from alpine_source_inputs import InputError, require
from alpine_source_inventory import InventoryError, payload_record, source_plan
from build_native_runtime import BuildError, owned_artifacts
from verify_alpine_external_sources import read_json, sha256, unique

NAMESPACE = "usr/share/ecm/provenance/owned-signatures"
# BusyBox is Alpine's signed package since bead enhancedchannelmanager-zazmk.1,
# and su-exec replaces the owned gosu since bead enhancedchannelmanager-zazmk.2:
# their sources travel with the external APK delivery. Only the owned native
# package (resdet) keeps owned evidence.
OWNED = {"ecm-owned-native": "ecm-owned-native"}


def regular(path: Path, maximum: int = 512 * 1024**2) -> None:
    require(
        path.absolute() == path.resolve() and path.is_file() and not path.is_symlink(),
        "canonical regular owned evidence file required",
    )
    require(0 < path.stat().st_size <= maximum, "bounded owned evidence file required")


def read_namespace(root: Path, architecture: str) -> dict:
    """Closed transport integrity only; signatures are checked by verify()."""
    try:
        require(
            architecture in {"amd64", "arm64"}, "reviewed owned architecture required"
        )
        proof = root / NAMESPACE
        require(
            proof.is_dir() and proof.absolute() == proof.resolve(),
            "canonical owned evidence directory required",
        )
        regular(proof / "index.json", 32 * 1024**2)
        index = read_json(proof / "index.json")
        require(
            isinstance(index, dict)
            and set(index)
            == {
                "schema_version",
                "status",
                "architecture",
                "selected_packages",
                "files",
                "helper_sha256",
                "signature_verification_required",
                "full_runtime_source_acceptance",
                "scope",
            },
            "exact owned evidence index fields required",
        )
        require(
            type(index["schema_version"]) is int
            and index["schema_version"] == 1
            and type(index["selected_packages"]) is int
            and index["selected_packages"] == 1,
            "owned evidence schema/package count differs",
        )
        require(
            index["architecture"] == architecture
            and index["status"] == "SELECTED_ORIGINAL_OWNED_APK_EVIDENCE_COPIED_ONLY"
            and index["signature_verification_required"] is True
            and index["full_runtime_source_acceptance"] is False
            and isinstance(index["scope"], str)
            and bool(index["scope"]),
            "owned evidence scope/architecture differs",
        )
        regular(proof / "native/package-output.json", 32 * 1024**2)
        native = read_json(proof / "native/package-output.json")
        require(isinstance(native, dict), "owned receipt object required")
        require(
            native["architecture"] == architecture, "owned receipt architecture differs"
        )
        require(
            native["public_key"]["file"] == "ecm-build.pub",
            "original public key basenames required",
        )
        reviewed_package_basename(native)
        expected = {
            "index.json",
            "native/ecm-build.pub",
            "native/package-output.json",
            "native/" + native["package"]["file"],
            "recipe/retain_alpine_owned_evidence.py",
        }
        bound = [
            ("native/" + native["package"]["file"], native["package"]["sha256"]),
            ("native/ecm-build.pub", native["public_key"]["sha256"]),
        ]
        directories = {"native", "recipe"}
        actual_files, actual_dirs = set(), set()
        for path in proof.rglob("*"):
            require(not path.is_symlink(), "owned evidence aliases forbidden")
            name = path.relative_to(proof).as_posix()
            if path.is_dir():
                actual_dirs.add(name)
            else:
                regular(path)
                require(
                    stat.S_IMODE(path.stat().st_mode) == 0o644,
                    "owned evidence file mode differs",
                )
                actual_files.add(name)
        require(
            actual_files == expected and actual_dirs == directories,
            "closed owned evidence layout differs",
        )
        require(
            isinstance(index["files"], list)
            and len(index["files"]) == 4
            and [row for row in owned_artifacts(proof) if row["path"] != "index.json"]
            == index["files"],
            "complete owned evidence inventory differs",
        )
        helper = Path(__file__).with_name("retain_alpine_owned_evidence.py")
        require(
            index["helper_sha256"]
            == sha256(helper)
            == sha256(proof / "recipe/retain_alpine_owned_evidence.py"),
            "trusted copier identity differs",
        )
        for name, digest in bound:
            require(
                sha256(proof / name) == digest, "owned receipt file binding differs"
            )
        for name in ["native/ecm-build.pub"]:
            regular(proof / name, 16 * 1024)
            require(
                re.fullmatch(
                    rb"-----BEGIN PUBLIC KEY-----\n(?:[A-Za-z0-9+/=]+\n)+-----END PUBLIC KEY-----\n",
                    (proof / name).read_bytes(),
                )
                is not None,
                "only public PEM envelopes allowed in owned evidence",
            )
        return {"index": index, "native": native}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        BuildError,
    ) as exc:
        raise InputError("invalid owned evidence namespace: " + str(exc)) from exc


def owned_records(capture: dict, machine: str) -> dict:
    """Join the COMPLETE query/database first; preserve unresolved partition."""
    try:
        plan = source_plan(capture, machine)
        packages = {row["name"]: row for row in plan["packages"]}
        require(set(OWNED) <= packages.keys(), "missing owned installed package")
        cohort = {
            name
            for name, row in packages.items()
            if row["fields"].get("o") in set(OWNED.values())
        }
        require(cohort == set(OWNED), "unexpected owned origin cohort")
        for name, origin in OWNED.items():
            require(packages[name]["fields"].get("o") == origin, "owned origin differs")
        blocks = {}
        for block in capture["installed_database"].strip("\n").split("\n\n"):
            name = next(
                line[2:] for line in block.splitlines() if line.startswith("P:")
            )
            if name in OWNED:
                blocks[name] = block
        require(
            set(blocks) == set(OWNED), "complete raw owned installed records required"
        )
        return {"blocks": blocks, "plan": plan}
    except (InventoryError, KeyError, TypeError, ValueError, StopIteration) as exc:
        raise InputError("invalid owned installed cohort: " + str(exc)) from exc


def verify(root: Path, capture: dict, architecture: str) -> dict:
    """Compose the owned native APK signature/DB/live/source joins."""
    namespace = read_namespace(root, architecture)
    machine = {"amd64": "x86_64", "arm64": "aarch64"}[architecture]
    cohort = owned_records(capture, machine)
    blocks = cohort["blocks"]
    proof = root / NAMESPACE
    trust_paths = [root / "etc/apk/keys", root / "lib/apk/keys"]
    trust = {str(path): owned_artifacts(path) for path in trust_paths}
    repositories = (root / "etc/apk/repositories").read_bytes()
    native_record = namespace["native"]
    parsed = payload_record(blocks["ecm-owned-native"], machine)
    native_package = proof / "native" / native_record["package"]["file"]
    native = verify_owned_apk(
        native_package,
        proof / "native/ecm-build.pub",
        native_record,
        parsed["record"]["fields"],
        architecture,
        database_record=blocks["ecm-owned-native"],
    )
    native_live = bind_live_paths(
        root, native["installed_artifacts"], parsed["directories"]
    )
    raw_receipts = {}
    for name in COMPONENTS:
        path = root / PROVENANCE / (name + ".json")
        regular(path, 32 * 1024**2)
        raw_receipts[name] = path.read_bytes()
    components = bind_components(native_record, raw_receipts, architecture)
    native_sources = verify_sources(root, components["components"])
    result = subprocess.run(
        ["/sbin/apk", "verify", "--network=no", str(native_package)],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    require(
        result.returncode != 0 and "UNTRUSTED signature" in result.stdout + result.stderr,
        "owned APK unexpectedly trusted by default runtime keys",
    )
    denials = [
        {
            "package": native_package.name,
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    ]
    require(
        trust == {str(path): owned_artifacts(path) for path in trust_paths}
        and (root / "etc/apk/repositories").read_bytes() == repositories,
        "owned verification changed runtime trust/repositories",
    )
    # Recheck transport after subprocesses, not just before authentication.
    require(
        read_namespace(root, architecture) == namespace,
        "owned public evidence changed during verification",
    )
    return {
        "status": "OWNED_NATIVE_SIGNATURE_DATABASE_LIVE_CONTROL_AND_ORIGINAL_SOURCE_JOINS_ONLY",
        "architecture": architecture,
        "namespace": namespace["index"],
        "native": native,
        "native_live": native_live,
        "native_component_sources": native_sources,
        "default_runtime_trust_denials": denials,
        "runtime_keys_and_repositories_unchanged": True,
        "source_plan": cohort["plan"],
        "full_runtime_source_acceptance": False,
        "historical_compiler_linkage_established": False,
        "scope": "The original delivered ecm-owned-native APK independently verified with separate public evidence and its full actual installed record, live bytes/identities/modes and resdet component sources. BusyBox (bead enhancedchannelmanager-zazmk.1) and su-exec (bead enhancedchannelmanager-zazmk.2) are Alpine's signed packages, joined by the external APK source delivery instead. No package installation or delivered code execution. Compiler/language/static features, GNU wheels, frontend/MCP and independent unsuppressed advisories/aggregate acceptance remain separate. The complete source plan and unresolved partition are preserved, not waived.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=("amd64", "arm64"), required=True)
    options = parser.parse_args()
    try:
        require(
            platform.machine() == {"amd64": "x86_64", "arm64": "aarch64"}[options.arch],
            "native owned verifier architecture differs",
        )
        result = subprocess.run(
            [
                "/sbin/apk",
                "query",
                "--from",
                "installed",
                "--format",
                "json",
                "--all-matches",
                "*",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        require(
            len(result.stdout.encode()) <= 32 * 1024**2,
            "bounded installed query required",
        )
        capture = {
            "packages": json.loads(result.stdout, object_pairs_hook=unique),
            "installed_database": Path("/lib/apk/db/installed").read_text(),
        }
        report = verify(Path("/"), capture, options.arch)
    except (
        InputError,
        BuildError,
        InventoryError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, "owned source verification failed: " + str(exc) + "\n")
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
