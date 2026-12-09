"""APK scan contracts against real Trivy output, not invented RPM-shaped rows."""

import copy
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def scan(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "alpine_scan_gate", ROOT / "scripts/check_native_image_scan.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def recorded():
    return json.loads(
        gzip.decompress(
            (
                ROOT / "backend/tests/fixtures/native_scan/alpine-mcp-20261110.json.gz"
            ).read_bytes()
        )
    )


def test_recorded_apk_versions_arch_checksums_and_complete_virtual_inventory(
    scan, recorded
):
    result = next(r for r in recorded["report"]["Results"] if r["Class"] == "os-pkgs")
    assert len(result["Packages"]) == 38
    assert {p["AnalyzedBy"] for p in result["Packages"]} == {"apk"}
    assert scan.validate_alpine_inventory(result, recorded["capture"], "amd64") == []


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "duplicate",
        "version",
        "arch",
        "checksum",
        "source",
        "analyzer",
        "query",
        "database",
        "virtual-omission",
        "other-architecture",
    ],
)
def test_incomplete_or_substituted_apk_scan_inventory_fails(scan, recorded, defect):
    result = next(r for r in recorded["report"]["Results"] if r["Class"] == "os-pkgs")
    capture = recorded["capture"]
    row = next(p for p in result["Packages"] if p["Name"] == "musl")
    arch = "amd64"
    if defect == "missing":
        result["Packages"].remove(row)
    elif defect == "duplicate":
        result["Packages"].append(copy.deepcopy(row))
    elif defect in {"version", "arch", "checksum", "source", "analyzer"}:
        field = {
            "version": "Version",
            "arch": "Arch",
            "checksum": "Digest",
            "source": "SrcName",
            "analyzer": "AnalyzedBy",
        }[defect]
        row[field] = "substituted"
    elif defect == "query":
        capture["packages"][0]["version"] = "changed"
    elif defect == "database":
        capture["installed_database"] = ""
    elif defect == "virtual-omission":
        result["Packages"] = [
            p for p in result["Packages"] if p["Name"] != ".python-rundeps"
        ]
    else:
        arch = "arm64"
    assert scan.validate_alpine_inventory(result, capture, arch)


def test_missing_live_inventory_is_not_accepted_as_a_smaller_alpine_floor(
    scan, recorded
):
    result = next(r for r in recorded["report"]["Results"] if r["Class"] == "os-pkgs")
    assert scan.validate_alpine_inventory(result, None, "amd64")


def test_alpine_scan_requires_immutable_live_binding_and_full_ecm_not_a_sidecar(
    scan, recorded
):
    report = recorded["report"]
    identity = {
        "ManifestDigest": "sha256:" + "f" * 64,  # unit-only manifest witness
        "ConfigDigest": recorded["image_id"],
        "RootFSDiffIDs": report["Metadata"]["DiffIDs"],
        "Architecture": "amd64",
        "OS": "linux",
    }
    timestamp = report["CreatedAt"]
    scanner = {
        "Version": report["Trivy"]["Version"],
        "VulnerabilityDB": {
            "Version": 2,
            "UpdatedAt": timestamp,
            "NextUpdate": timestamp,
            "DownloadedAt": timestamp,
        },
    }
    missing = scan.check_report(report, identity, scanner, "amd64")
    assert any("immutable Alpine live inventory binding" in r for r in missing)
    bound = {**identity, "capture": recorded["capture"]}
    failures = scan.check_report(report, identity, scanner, "amd64", bound)
    assert not any("immutable Alpine live inventory binding" in r for r in failures)
    assert "missing required Alpine ECM runtime providers" in failures
    assert "missing Go package detection inventory" in failures
    bound["ConfigDigest"] = "sha256:" + "0" * 64
    assert any(
        "immutable Alpine live inventory binding" in r
        for r in scan.check_report(report, identity, scanner, "amd64", bound)
    )


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_real_final_scans_refuse_the_original_scanner_invisible_owned_package(
    scan, architecture
):
    path = (
        ROOT
        / f"backend/tests/fixtures/native_scan/alpine-ecm-20261110-{architecture}.json.gz"
    )
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    assert len(report["Results"][0]["Packages"]) == 121
    assert len(recorded["runtime_inventory"]["capture"]["packages"]) == 122
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        architecture,
        recorded["runtime_inventory"],
    )
    # These images predate beads m8m42 and fvbx4: they carried the owned
    # libxml2 and FFmpeg builds, so the vendor-package requirements for both
    # now also refuse them.
    assert failures == [
        "complete Alpine scan/query/database identity or source/checksum mismatch",
        "missing required Alpine ECM runtime providers",
        "missing/outdated vendor Alpine ffmpeg 8.1.4-r0 package set",
        "missing/outdated expected Alpine package libxml2",
        "missing Go package detection inventory",
    ]
    if architecture == "amd64":
        comprehensive = recorded["comprehensive_report"]
        go = [r for r in comprehensive["Results"] if r.get("Type") == "gobinary"]
        assert len(go) == 1 and go[0]["Target"] == "usr/local/bin/gosu"
        assert len(go[0]["Packages"]) == 4
        # Broader analysis restores Go detection; it must NOT paper over the
        # invalid original APK version or turn the 121-row report into a pass.
        assert (
            scan.check_report(
                comprehensive,
                recorded["identity"],
                recorded["scanner"],
                architecture,
                recorded["runtime_inventory"],
            )
            == failures[:4]
        )


@pytest.mark.parametrize(
    "version,fixed",
    [
        (None, False),
        ("2.13.9-r3", False),
        ("2.13.9-r4", False),
        ("2.13.9-r5", True),
        ("2.13.9-r6", True),
        ("2.13.10-r0", True),
    ],
)
def test_vendor_libxml2_must_be_present_at_the_vendor_fixed_revision(
    scan, version, fixed
):
    """libxml2 is Alpine's package since bead m8m42; r5 is the fixed floor."""
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    assert not any(p["Name"] == "libxml2" for p in packages)
    if version is not None:
        packages.append({"Name": "libxml2", "Version": version})
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )
    libxml2 = [f for f in failures if "libxml2" in f]
    if fixed:
        assert libxml2 == []
    elif version is None:
        assert libxml2 == ["missing/outdated expected Alpine package libxml2"]
    else:
        assert libxml2 == ["missing vendor-fixed Alpine libxml2 revision"]


FFMPEG_PACKAGES = [
    "ffmpeg",
    "ffmpeg-libavcodec",
    "ffmpeg-libavdevice",
    "ffmpeg-libavfilter",
    "ffmpeg-libavformat",
    "ffmpeg-libavutil",
    "ffmpeg-libswresample",
    "ffmpeg-libswscale",
]


@pytest.mark.parametrize(
    "versions,fixed",
    [
        (dict.fromkeys(FFMPEG_PACKAGES, "8.1.4-r0"), True),
        (dict.fromkeys(FFMPEG_PACKAGES, "8.1.4-r1"), True),
        (dict.fromkeys(FFMPEG_PACKAGES, "8.2.1-r0"), True),
        ({}, False),
        (dict.fromkeys(FFMPEG_PACKAGES, "8.1.3-r0"), False),
        (dict.fromkeys(FFMPEG_PACKAGES[:-1], "8.1.4-r0"), False),
        (
            {**dict.fromkeys(FFMPEG_PACKAGES, "8.1.4-r0"), "ffmpeg-libavcodec": "8.1.3-r2"},
            False,
        ),
        (
            {**dict.fromkeys(FFMPEG_PACKAGES, "8.1.4-r0"), "ffmpeg-libavutil": "8.1.4-r1"},
            False,
        ),
    ],
)
def test_vendor_ffmpeg_must_be_present_at_the_vendor_fixed_release(
    scan, versions, fixed
):
    """FFmpeg is Alpine's package since bead fvbx4; 8.1.4-r0 is the floor."""
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    assert not any(p["Name"].startswith("ffmpeg") for p in packages)
    packages.extend({"Name": name, "Version": v} for name, v in versions.items())
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )
    ffmpeg = [f for f in failures if "ffmpeg" in f]
    if fixed:
        assert ffmpeg == []
    else:
        assert ffmpeg == ["missing/outdated vendor Alpine ffmpeg 8.1.4-r0 package set"]


@pytest.mark.parametrize(
    "version,failure",
    [
        (None, None),
        ("2.5.4-r0", None),
        ("2.5.4-r2", None),
        ("2.6.0-r0", None),
        ("2.5.3-r1", "outdated Alpine package openjpeg"),
        ("2.4.0-r9", "outdated Alpine package openjpeg"),
        ("unparsable", "outdated Alpine package openjpeg"),
    ],
)
def test_openjpeg_floor_applies_only_when_openjpeg_is_installed(scan, version, failure):
    """OpenJPEG was linked only by the retired owned FFmpeg build (bead fvbx4).

    Alpine's ffmpeg does not link it, so it is no longer required; but if any
    package brings it back, it must still be at the fixed 2.5.4 floor (bead
    enhancedchannelmanager-zazmk.4).
    """
    assert "openjpeg" not in scan.ALPINE_PACKAGE_FLOORS
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    row = next(p for p in packages if p["Name"] == "openjpeg")
    if version is None:
        packages.remove(row)
    else:
        row["Version"] = version
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )
    openjpeg = [f for f in failures if "openjpeg" in f]
    assert openjpeg == ([] if failure is None else [failure])
