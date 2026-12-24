"""Alpine equivalents for distribution-specific runtime metadata assertions.

The shared behavioral suite and its separate source-integrity gate remain
required. This module does not provide source or advisory clearance.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from pathlib import Path

# The owned package binds only resdet. Its security component, last carrying
# only librsvg, is removed (bead enhancedchannelmanager-zazmk.3): after FFmpeg
# became Alpine's package nothing in the image needs librsvg. Its gosu
# component is removed too (bead enhancedchannelmanager-zazmk.2): Alpine's
# signed su-exec package drops privileges instead.
OWNED_COMPONENTS = ("resdet",)
# librsvg must not return by any route (an Alpine package, the owned package's
# provides, or a library/tool file) unless the PO reviews it again; admitting
# it means changing this check and ADR-017, not an allowlist entry.
LIBRSVG_NAME = re.compile(r"(?:so:)?(?:lib)?rsvg[-.a-z0-9_]*")
LIBRSVG_DIRECTORIES = (
    "lib",
    "usr/lib",
    "usr/local/lib",
    "usr/local/lib64",
    "usr/bin",
    "usr/local/bin",
)
# libxml2 is Alpine's signed package, not an owned provider (PO decision
# 2026-12-09, bead enhancedchannelmanager-m8m42). 2.13.9-r5 is the first stable
# revision carrying every backport the retired owned build had (CVE-2026-6732,
# CVE-2026-86137..86144) plus CVE-2026-0989, CVE-2026-11979 and CVE-2026-1757.
VENDOR_LIBXML2_FLOOR = ((2, 13, 9), 5)


def vendor_libxml2_current(version: str) -> bool:
    """True when an Alpine libxml2 version is at least the vendor-fixed floor."""
    upstream, _, release = str(version).partition("-r")
    try:
        numbers = tuple(int(part) for part in upstream.split("."))
        revision = int(release)
    except ValueError:
        return False
    floor, floor_revision = VENDOR_LIBXML2_FLOOR
    return numbers > floor or (numbers == floor and revision >= floor_revision)


# FFmpeg is Alpine's signed ffmpeg package (PO decision 2026-12-09, bead
# enhancedchannelmanager-fvbx4). 8.1.4-r0 is the vendor release that fixes the
# CVE IDs ECM's own 8.1.3 build carried. Every split package must be the same
# official release, own the files ECM loads, and no owned copy may shadow it.
FFMPEG_FLOOR = ((8, 1, 4), 0)
FFMPEG_FILES = {
    "ffmpeg": ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"),
    "ffmpeg-libavcodec": ("/usr/lib/libavcodec.so.62",),
    "ffmpeg-libavdevice": ("/usr/lib/libavdevice.so.62",),
    "ffmpeg-libavfilter": ("/usr/lib/libavfilter.so.11",),
    "ffmpeg-libavformat": ("/usr/lib/libavformat.so.62",),
    "ffmpeg-libavutil": ("/usr/lib/libavutil.so.60",),
    "ffmpeg-libswresample": ("/usr/lib/libswresample.so.6",),
    "ffmpeg-libswscale": ("/usr/lib/libswscale.so.9",),
}
OWNED_FFMPEG = re.compile(
    r"(?:ff(?:mpeg|probe|play)"
    r"|lib(?:av(?:codec|device|filter|format|util)|sw(?:resample|scale)|postproc)"
    r"\.so(?:\..*)?)"
)

# BusyBox is Alpine's signed package (PO decision 2026-12-09, bead
# enhancedchannelmanager-zazmk.1). 1.37.0-r35 is the floor: the first Alpine
# v3.24 release whose secfixes list CVE-2025-60876 (bead yoq8i raised it from
# r32). The retired owned build was 1.37.0_p20261109-r0, which apk orders ABOVE r35,
# so the version must be a plain Alpine release and the installed record must
# carry the aports commit Alpine's builder stamps (the owned build had none).
BUSYBOX_FLOOR = ((1, 37, 0), 35)
BUSYBOX_FILES = {
    "busybox": ("/bin/busybox",),
    "busybox-binsh": ("/bin/sh",),
    "ssl_client": ("/usr/bin/ssl_client",),
}
OWNED_BUSYBOX_PATHS = (
    "usr/share/ecm/sources/busybox",
    "usr/share/ecm/provenance/busybox-installed.json",
    "usr/share/ecm/provenance/busybox-runtime.json",
    "usr/share/ecm/provenance/busybox-package.json",
    "usr/share/ecm/provenance/busybox-signing-public-key.pub",
    "usr/share/ecm/provenance/busybox-source-replay",
    "usr/share/ecm/provenance/owned-signatures/busybox",
)
OWNED_BUSYBOX_DIRECTORIES = ("usr/local/bin", "usr/local/sbin", "etc/apk/keys")

# su-exec is Alpine's signed package (PO decision 2026-12-10, bead
# enhancedchannelmanager-zazmk.2). It replaces gosu: ECM's owned gosu build, its
# Go toolchain, Go source and vendored Go modules leave the image, and so do
# the Go standard-library findings they carried (beads antg0 and pqo4j).
# 0.3-r0 is the v3.24 stable release. The installed record must carry the
# aports commit Alpine's builder stamps. gosu must not return by any route: an
# Alpine package, or any path named for it anywhere in the image.
SU_EXEC_FLOOR = ((0, 3), 0)
SU_EXEC_FILE = "/sbin/su-exec"
GOSU_NAME = re.compile(r"gosu", re.IGNORECASE)
# Kernel and device trees are not image content; the gate never mounts here.
UNSCANNED_TOP_LEVEL = frozenset({"proc", "sys", "dev"})


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def missing_identity() -> dict:
    result = subprocess.run(
        ["getent", "passwd", "ecm-missing-user-for-port-check"],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return {"exit": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def getent_metadata(command, user: list[str], group: list[str]) -> dict:
    assert command("getent", "passwd", user[2]).strip() == ":".join(user), (
        "numeric passwd identity differs"
    )
    assert command("getent", "group", group[2]).strip() == ":".join(group), (
        "numeric group identity differs"
    )
    missing = missing_identity()
    assert missing == {"exit": 2, "stdout": "", "stderr": ""}, (
        "missing identity exit/output contract differs"
    )
    ownership = command("/sbin/apk", "info", "--who-owns", "/usr/bin/getent").strip()
    assert ownership.startswith("/usr/bin/getent is owned by musl-utils-"), (
        "getent is not the official musl identity tool"
    )
    return {
        "getent_backend": "musl-utils",
        "getent_owner": ownership,
        "getent_missing_identity": missing,
    }


def librsvg_absent(root: Path, package: dict, installed: list[dict]) -> None:
    """Fail if librsvg is in the image by any route (bead zazmk.3)."""
    found = sorted(
        {
            str(row.get("name"))
            for row in installed
            if LIBRSVG_NAME.fullmatch(str(row.get("name")))
        }
        | {
            str(token)
            for token in package.get("provides", [])
            if LIBRSVG_NAME.fullmatch(str(token).split("=", 1)[0])
        }
        | {
            str(path.relative_to(root))
            for directory in LIBRSVG_DIRECTORIES
            if (root / directory).is_dir()
            for path in (root / directory).iterdir()
            if LIBRSVG_NAME.fullmatch(path.name)
        }
    )
    assert not found, (
        "librsvg present in the image without review (bead zazmk.3): "
        + ", ".join(found)
    )


def vendor_ffmpeg_current(version: str) -> bool:
    match = re.fullmatch(r"(\d+(?:\.\d+)+)-r(\d+)", str(version))
    return (
        match is not None
        and (tuple(map(int, match[1].split("."))), int(match[2])) >= FFMPEG_FLOOR
    )


def ffmpeg_runtime_packages(command, root: Path = Path("/")) -> dict:
    installed = json.loads(
        command(
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            "--all-matches",
            "ffmpeg*",
        )
    )
    by_name = {row.get("name"): row for row in installed if isinstance(row, dict)}
    for name in FFMPEG_FILES:
        assert name in by_name and by_name[name].get("origin") == "ffmpeg", (
            "missing official Alpine FFmpeg package: " + name
        )
    versions = {by_name[name].get("version") for name in FFMPEG_FILES}
    assert len(versions) == 1, "FFmpeg packages are not one Alpine ffmpeg release"
    version = versions.pop()
    assert vendor_ffmpeg_current(version), (
        "Alpine ffmpeg " + str(version) + " is below the 8.1.4-r0 floor"
    )
    paths = [path for files in FFMPEG_FILES.values() for path in files]
    ownership = command("/sbin/apk", "info", "--who-owns", *paths).splitlines()
    assert ownership == [
        path + " is owned by " + name + "-" + version
        for name, files in FFMPEG_FILES.items()
        for path in files
    ], "FFmpeg files are not the official Alpine package's"
    copies = sorted(
        str(path.relative_to(root))
        for directory in ("usr/local/bin", "usr/local/lib", "usr/local/lib64")
        if (root / directory).is_dir()
        for path in (root / directory).iterdir()
        if OWNED_FFMPEG.fullmatch(path.name)
    )
    assert not copies, "owned FFmpeg copy shadows Alpine's: " + ", ".join(copies)
    return {
        "package": "ffmpeg",
        "origin": "ffmpeg",
        "version": version,
        "packages": {name: by_name[name]["version"] for name in FFMPEG_FILES},
        "file_owners": ownership,
        "owned_ffmpeg_copies": copies,
    }


def vendor_busybox_current(version: str) -> bool:
    match = re.fullmatch(r"(\d+(?:\.\d+)+)-r(\d+)", str(version))
    return (
        match is not None
        and (tuple(map(int, match[1].split("."))), int(match[2])) >= BUSYBOX_FLOOR
    )


def busybox_runtime_packages(command, root: Path = Path("/")) -> dict:
    """Require Alpine's busybox, busybox-binsh and ssl_client (bead zazmk.1)."""
    installed = json.loads(
        command(
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            "--all-matches",
            "*",
        )
    )
    by_name = {row.get("name"): row for row in installed if isinstance(row, dict)}
    for name in BUSYBOX_FILES:
        assert name in by_name and by_name[name].get("origin") == "busybox", (
            "missing official Alpine BusyBox package: " + name
        )
    versions = {by_name[name].get("version") for name in BUSYBOX_FILES}
    assert len(versions) == 1, "BusyBox packages are not one Alpine busybox release"
    version = versions.pop()
    assert vendor_busybox_current(version), (
        "Alpine busybox " + str(version) + " is below the 1.37.0-r35 floor"
    )
    records = {}
    database = (root / "lib/apk/db/installed").read_text()
    for block in database.strip("\n").split("\n\n"):
        lines = block.split("\n")
        name = next((line[2:] for line in lines if line.startswith("P:")), None)
        if name in BUSYBOX_FILES:
            records[name] = lines
    for name in BUSYBOX_FILES:
        lines = records.get(name, [])
        assert "V:" + version in lines and any(
            re.fullmatch(r"c:[0-9a-f]{40}", line) for line in lines
        ), name + " is not an Alpine-built package (no aports commit)"
    paths = [path for files in BUSYBOX_FILES.values() for path in files]
    ownership = command("/sbin/apk", "info", "--who-owns", *paths).splitlines()
    assert ownership == [
        path + " is owned by " + name + "-" + version
        for name, files in BUSYBOX_FILES.items()
        for path in files
    ], "BusyBox files are not the official Alpine package's"
    copies = sorted(
        {path for path in OWNED_BUSYBOX_PATHS if (root / path).exists()}
        | {
            str(path.relative_to(root))
            for directory in OWNED_BUSYBOX_DIRECTORIES
            if (root / directory).is_dir()
            for path in (root / directory).iterdir()
            if "busybox" in path.name
        }
    )
    assert not copies, "owned BusyBox copy in the image: " + ", ".join(copies)
    return {
        "package": "busybox",
        "origin": "busybox",
        "version": version,
        "packages": {name: by_name[name]["version"] for name in BUSYBOX_FILES},
        "file_owners": ownership,
        "owned_busybox_copies": copies,
    }


def vendor_su_exec_current(version: str) -> bool:
    match = re.fullmatch(r"(\d+(?:\.\d+)+)-r(\d+)", str(version))
    return (
        match is not None
        and (tuple(map(int, match[1].split("."))), int(match[2])) >= SU_EXEC_FLOOR
    )


def gosu_paths(root: Path) -> list[str]:
    """Every path in the image whose name contains gosu (bead zazmk.2).

    Walks the whole tree without following links, so a gosu binary, an owned
    receipt, source tree or notice directory is found wherever it is placed.
    """
    found = []
    for directory, subdirectories, files in os.walk(root):
        base = Path(directory)
        if base == root:
            subdirectories[:] = [
                name for name in subdirectories if name not in UNSCANNED_TOP_LEVEL
            ]
        for name in [*subdirectories, *files]:
            if GOSU_NAME.search(name):
                found.append(str((base / name).relative_to(root)))
    return sorted(found)


def su_exec_runtime_packages(command, root: Path = Path("/")) -> dict:
    """Require Alpine's su-exec and no gosu anywhere (bead zazmk.2)."""
    installed = json.loads(
        command(
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            "--all-matches",
            "*",
        )
    )
    by_name = {row.get("name"): row for row in installed if isinstance(row, dict)}
    assert "su-exec" in by_name and by_name["su-exec"].get("origin") == "su-exec", (
        "missing official Alpine su-exec package"
    )
    version = by_name["su-exec"].get("version")
    assert vendor_su_exec_current(version), (
        "Alpine su-exec " + str(version) + " is below the 0.3-r0 floor"
    )
    record = []
    database = (root / "lib/apk/db/installed").read_text()
    for block in database.strip("\n").split("\n\n"):
        lines = block.split("\n")
        if "P:su-exec" in lines:
            record = lines
    assert "V:" + str(version) in record and any(
        re.fullmatch(r"c:[0-9a-f]{40}", line) for line in record
    ), "su-exec is not an Alpine-built package (no aports commit)"
    ownership = command("/sbin/apk", "info", "--who-owns", SU_EXEC_FILE).strip()
    assert ownership == SU_EXEC_FILE + " is owned by su-exec-" + str(version), (
        "su-exec is not the official Alpine package's file"
    )
    found = sorted(
        {"apk:" + str(name) for name in by_name if GOSU_NAME.search(str(name))}
        | set(gosu_paths(root))
    )
    assert not found, "gosu in the image (bead zazmk.2): " + ", ".join(found)
    return {
        "package": "su-exec",
        "origin": "su-exec",
        "version": version,
        "file_owner": ownership,
        "gosu_paths": found,
    }


def security_runtime_packages(command, root: Path = Path("/")) -> dict:
    release = (root / "etc/alpine-release").read_text().strip()
    assert release.startswith("3.24."), "unexpected Alpine runtime branch"
    repos = [
        line.strip()
        for line in (root / "etc/apk/repositories").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert repos == [
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/main",
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/community",
    ], "non-stable runtime repositories"
    package = json.loads(
        (root / "usr/share/ecm/provenance/native-package.json").read_text()
    )
    assert (
        package["status"] == "SIGNED_OWNED_APK_ONLY"
        and package["package"]["name"] == "ecm-owned-native"
    ), "unexpected native package identity"
    assert sorted(package["components"]) == list(OWNED_COMPONENTS), (
        "owned native component set differs"
    )
    assert not (root / "usr/share/ecm/provenance/owned/security.json").exists(), (
        "retired owned security receipt is installed"
    )
    installed = json.loads(
        command(
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            "--all-matches",
            "*",
        )
    )
    by_name = {row["name"]: row for row in installed}
    assert len(by_name) == len(installed), "duplicate installed APK identity"
    librsvg_absent(root, package, installed)
    for name, origin in [
        ("ca-certificates", "ca-certificates"),
        ("ca-certificates-bundle", "ca-certificates"),
        ("brotli-libs", "brotli"),
        ("libxml2", "libxml2"),
    ]:
        assert name in by_name and by_name[name].get("origin") == origin, (
            "missing official runtime security provider: " + name
        )
    assert by_name["brotli-libs"]["version"].split("-r")[0] == "1.2.1", (
        "Brotli upstream version differs"
    )
    assert vendor_libxml2_current(by_name["libxml2"]["version"]), (
        "vendor libxml2 older than the vendor-fixed 2.13.9-r5 floor"
    )
    library = "/usr/lib/libxml2.so.2"
    assert command("/sbin/apk", "info", "--who-owns", library).strip() == (
        library + " is owned by libxml2-" + by_name["libxml2"]["version"]
    ), "libxml2.so.2 is not the official Alpine package's file"
    vendor_ffmpeg = ffmpeg_runtime_packages(command, root)
    vendor_busybox = busybox_runtime_packages(command, root)
    vendor_su_exec = su_exec_runtime_packages(command, root)
    return {
        "distribution": "alpine",
        "release": release,
        "vendor_ffmpeg": vendor_ffmpeg,
        "vendor_busybox": vendor_busybox,
        "vendor_su_exec": vendor_su_exec,
        "owned_components": list(OWNED_COMPONENTS),
        "librsvg": "absent",
        "official_runtime_packages": {
            name: by_name[name]
            for name in [
                "ca-certificates",
                "ca-certificates-bundle",
                "brotli-libs",
                "libxml2",
            ]
        },
        "scope": "Owned component set, librsvg absence, official package origins (FFmpeg, BusyBox, su-exec, libxml2), gosu absence and file ownership only; owned live bytes, complete source and advisory gates remain separate.",
    }
