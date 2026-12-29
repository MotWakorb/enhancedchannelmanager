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
    # Bead zazmk.2: gosu was the image's only Go binary; an Alpine image has
    # none now, so Go inventory is no longer required (its presence fails).
    assert "missing Go package detection inventory" not in failures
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
    # These images predate beads m8m42, fvbx4, zazmk.3, zazmk.1 and zazmk.2:
    # they carried the owned libxml2, FFmpeg, librsvg, BusyBox and gosu builds,
    # so the vendor-package requirements and the no-librsvg rule refuse them.
    # Their glib 2.88.1-r1 and sqlite-libs 3.53.4-r0 are below the vendor-fixed
    # floors (beads 4izbc.3 and 4izbc), so those refuse them too.
    # The base report never detected gosu's Go binary (bead zazmk.2 makes Go
    # absence the Alpine expectation, so that is no longer a failure).
    assert failures == [
        "complete Alpine scan/query/database identity or source/checksum mismatch",
        "missing required Alpine ECM runtime providers",
        "missing/outdated vendor Alpine ffmpeg 8.1.4-r0 package set",
        "missing/outdated vendor Alpine busybox 1.37.0-r35 package set",
        "missing/outdated vendor Alpine su-exec 0.3-r0 package",
        "librsvg present in the image without review (bead zazmk.3)",
        "missing/outdated expected Alpine package glib",
        "missing/outdated expected Alpine package libxml2",
        "missing/outdated expected Alpine package sqlite-libs",
    ]
    if architecture == "amd64":
        comprehensive = recorded["comprehensive_report"]
        go = [r for r in comprehensive["Results"] if r.get("Type") == "gobinary"]
        assert len(go) == 1 and go[0]["Target"] == "usr/local/bin/gosu"
        assert len(go[0]["Packages"]) == 4
        # Broader analysis detects the owned gosu Go binary. Since bead
        # zazmk.2 any Go binary in an Alpine image is refused, and it must
        # NOT paper over the invalid original APK version either.
        assert scan.check_report(
            comprehensive,
            recorded["identity"],
            recorded["scanner"],
            architecture,
            recorded["runtime_inventory"],
        ) == [*failures, GO_BINARY_FAILURE + "usr/local/bin/gosu"]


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



@pytest.mark.parametrize(
    "name,version,failure",
    [
        # glib: 2.88.4-r1 carries CVE-2026-58016.patch (bead 4izbc.3).
        ("glib", None, "missing/outdated expected Alpine package glib"),
        ("glib", "2.88.1-r1", "missing/outdated expected Alpine package glib"),
        ("glib", "2.88.4-r0", "missing vendor-fixed Alpine glib revision"),
        ("glib", "2.88.4-r1", None),
        ("glib", "2.88.4-r2", None),
        ("glib", "2.88.5-r0", None),
        ("glib", "2.90.0-r0", None),
        ("glib", "unparsable", "missing/outdated expected Alpine package glib"),
        # sqlite-libs: 3.54.1-r0 fixes the ten library CVEs (bead 4izbc.1);
        # 3.54.1-r1 is the release whose secfixes list CVE-2026-119586 (bead
        # 4izbc). That patch changes only the CLI's shell.c, so the library is
        # unchanged, but the floor is the vendor's fixed release.
        ("sqlite-libs", None, "missing/outdated expected Alpine package sqlite-libs"),
        ("sqlite-libs", "3.53.4-r0", "missing/outdated expected Alpine package sqlite-libs"),
        ("sqlite-libs", "3.54.1-r0", "missing vendor-fixed Alpine sqlite-libs revision"),
        ("sqlite-libs", "3.54.1-r1", None),
        ("sqlite-libs", "3.54.1-r2", None),
        ("sqlite-libs", "3.54.2-r0", None),
        ("sqlite-libs", "3.55.0-r0", None),
    ],
)
def test_vendor_glib_and_sqlite_libs_must_be_at_the_vendor_fixed_revision(
    scan, name, version, failure
):
    """GLib and SQLite come from the base image; the scan holds their floors."""
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    row = next(p for p in packages if p["Name"] == name)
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
    found = [f for f in failures if f.endswith(" " + name) or f" {name} " in f]
    assert found == ([] if failure is None else [failure])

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


LIBRSVG_FAILURE = "librsvg present in the image without review (bead zazmk.3)"


def _without_owned_librsvg(capture):
    """The recorded live database minus the retired owned librsvg (zazmk.3).

    The recorded image predates bead enhancedchannelmanager-zazmk.3: its owned
    package declared ``librsvg``/``so:librsvg-2.so.2`` provides and shipped
    ``usr/lib/librsvg-2.so*``. Strip exactly those so a case below can add
    back one route at a time.
    """
    kept = []
    for line in capture["installed_database"].split("\n"):
        if line.startswith("p:"):
            tokens = [t for t in line[2:].split() if "rsvg" not in t]
            line = "p:" + " ".join(tokens)
        elif line.startswith("R:") and "rsvg" in line:
            continue
        kept.append(line)
    capture["installed_database"] = "\n".join(kept)


@pytest.mark.parametrize(
    "route",
    [
        None,
        "alpine-librsvg-package",
        "alpine-rsvg-convert-package",
        "owned-provides-librsvg",
        "owned-provides-soname",
        "owned-ships-library-file",
    ],
)
def test_librsvg_must_not_return_owned_or_alpine_without_review(scan, route):
    """Nothing in the image needs librsvg since FFmpeg is Alpine's (zazmk.3).

    It must not come back by any route: an Alpine package, an owned provides
    entry (invisible to Trivy's package names), or an owned library file.
    """
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    capture = recorded["runtime_inventory"]["capture"]
    # The recorded image still had the owned librsvg: proved refused first.
    assert LIBRSVG_FAILURE in scan.check_report(
        copy.deepcopy(report),
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        copy.deepcopy(recorded["runtime_inventory"]),
    )
    _without_owned_librsvg(capture)
    assert not any(
        line[:2] in {"P:", "p:", "R:"} and "rsvg" in line
        for line in capture["installed_database"].split("\n")
    )
    packages = report["Results"][0]["Packages"]
    if route == "alpine-librsvg-package":
        packages.append({"Name": "librsvg", "Version": "2.62.3-r0"})
    elif route == "alpine-rsvg-convert-package":
        packages.append({"Name": "rsvg-convert", "Version": "2.62.3-r0"})
    elif route is not None:
        line = {
            "owned-provides-librsvg": "p:librsvg=2.63.4-r0",
            "owned-provides-soname": "p:so:librsvg-2.so.2=0",
            "owned-ships-library-file": "R:librsvg-2.so.2.63.4",
        }[route]
        database = capture["installed_database"]
        marker = "P:ecm-owned-native\n"
        assert database.count(marker) == 1
        capture["installed_database"] = database.replace(marker, marker + line + "\n")
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )
    librsvg = [f for f in failures if "librsvg" in f]
    assert librsvg == ([] if route is None else [LIBRSVG_FAILURE])


BUSYBOX_PACKAGES = ["busybox", "busybox-binsh", "ssl_client"]
BUSYBOX_FAILURE = "missing/outdated vendor Alpine busybox 1.37.0-r35 package set"


@pytest.mark.parametrize(
    "versions,fixed",
    [
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r35"), True),
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r36"), True),
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.38.0-r0"), True),
        # The retired owned build (bead zazmk.1); apk orders it above r35.
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0_p20261109-r0"), False),
        # r32 to r34 are Alpine's own releases without the CVE-2025-60876 fix.
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r34"), False),
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r32"), False),
        (dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r31"), False),
        (dict.fromkeys(BUSYBOX_PACKAGES[:-1], "1.37.0-r35"), False),
        ({**dict.fromkeys(BUSYBOX_PACKAGES, "1.37.0-r35"), "ssl_client": "1.37.0-r36"}, False),
    ],
)
def test_vendor_busybox_must_be_alpine_at_the_r35_floor(scan, versions, fixed):
    """BusyBox is Alpine's package since bead zazmk.1; 1.37.0-r35 is the floor.

    Bead yoq8i raised it from r32: r35 is the first Alpine v3.24 release whose
    secfixes list CVE-2025-60876.
    """
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    recorded = json.loads(gzip.decompress(path.read_bytes()))
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    # The recorded image carried the owned build; replace those rows.
    packages[:] = [p for p in packages if p["Name"] not in BUSYBOX_PACKAGES]
    packages.extend({"Name": name, "Version": v} for name, v in versions.items())
    failures = scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )
    busybox = [f for f in failures if "busybox" in f]
    assert busybox == ([] if fixed else [BUSYBOX_FAILURE])


# Bead enhancedchannelmanager-zazmk.2 (PO decision 2026-12-10): Alpine's signed
# su-exec replaces gosu, so ECM's owned Go build leaves the image.
SU_EXEC_FAILURE = "missing/outdated vendor Alpine su-exec 0.3-r0 package"
GOSU_FAILURE = "gosu present in the image without review (bead zazmk.2)"
GO_BINARY_FAILURE = "Go binary in the Alpine image without review (bead zazmk.2): "


def _recorded_amd64():
    path = ROOT / "backend/tests/fixtures/native_scan/alpine-ecm-20261110-amd64.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))


def _failures(scan, recorded, report):
    return scan.check_report(
        report,
        recorded["identity"],
        recorded["scanner"],
        "amd64",
        recorded["runtime_inventory"],
    )


@pytest.mark.parametrize(
    "version,fixed",
    [
        (None, False),
        ("0.2-r3", False),
        ("0.3", False),
        ("0.3-r0", True),
        ("0.3-r1", True),
        ("0.4-r0", True),
    ],
)
def test_vendor_su_exec_must_be_alpine_at_the_0_3_r0_floor(scan, version, fixed):
    recorded = _recorded_amd64()
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    if version is not None:
        packages.append({"Name": "su-exec", "Version": version})
    su_exec = [f for f in _failures(scan, recorded, report) if "su-exec" in f]
    assert su_exec == ([] if fixed else [SU_EXEC_FAILURE])


def test_su_exec_is_a_required_alpine_runtime_provider(scan):
    """The provider set alone refuses an image without su-exec."""
    recorded = _recorded_amd64()
    report = recorded["report"]
    packages = report["Results"][0]["Packages"]
    required = {
        "bash", "coreutils", "shadow", "ca-certificates", "musl", "libcrypto3",
        "libssl3", "ecm-owned-native", "busybox", "busybox-binsh", "ssl_client",
    }
    present = {p["Name"] for p in packages}
    packages.extend({"Name": n, "Version": "1.0-r0"} for n in required - present)
    without = _failures(scan, recorded, report)
    assert "missing required Alpine ECM runtime providers" in without
    packages.append({"Name": "su-exec", "Version": "0.3-r0"})
    assert "missing required Alpine ECM runtime providers" not in _failures(
        scan, recorded, report
    )


@pytest.mark.parametrize("name", [None, "gosu", "gosu-doc"])
def test_gosu_apk_must_not_return_without_review(scan, name):
    recorded = _recorded_amd64()
    report = recorded["report"]
    report["Results"][0]["Packages"].append({"Name": "su-exec", "Version": "0.3-r0"})
    if name is not None:
        report["Results"][0]["Packages"].append({"Name": name, "Version": "1.19-r6"})
    gosu = [f for f in _failures(scan, recorded, report) if "gosu" in f]
    assert gosu == ([] if name is None else [GOSU_FAILURE])


def test_any_go_binary_in_an_alpine_image_is_refused(scan):
    """No Go remains after bead zazmk.2; a new Go binary needs review."""
    recorded = _recorded_amd64()
    report = recorded["report"]
    assert not any(r.get("Type") == "gobinary" for r in report["Results"])
    assert not any("Go" in f for f in _failures(scan, recorded, report))
    report["Results"].append(
        {
            "Target": "usr/bin/some-tool",
            "Class": "lang-pkgs",
            "Type": "gobinary",
            "Packages": [
                {"Name": "stdlib", "Version": "v1.26.12", "AnalyzedBy": "gobinary"}
            ],
        }
    )
    assert GO_BINARY_FAILURE + "usr/bin/some-tool" in _failures(scan, recorded, report)


def test_historical_suse_reports_still_require_go_inventory(scan):
    """The RPM contract is unchanged: its recorded gosu is its Go inventory."""
    source = (ROOT / "scripts/check_native_image_scan.py").read_text()
    assert '("gobinary", "Go")' in source
    report = json.loads(
        (ROOT / "backend/tests/fixtures/native_scan/opensuse-tumbleweed.json").read_text()
    )
    report["Results"] = [r for r in report["Results"] if r.get("Type") != "gobinary"]
    identity = {
        "ConfigDigest": report["Metadata"].get("ImageID"),
        "RootFSDiffIDs": report["Metadata"].get("DiffIDs"),
        "Architecture": "amd64",
    }
    failures = scan.check_report(report, identity, {}, "amd64")
    assert "missing Go package detection inventory" in failures
