"""Alpine equivalents for distribution-specific runtime metadata assertions.

The shared behavioral suite and its separate source-integrity gate remain
required. This module does not provide source or advisory clearance.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import stat
import subprocess
from pathlib import Path, PurePosixPath

SECURITY_RECIPE_SHA256 = (
    "4e7f78e4f13350dced668f3a1dc35ee94745aa7571fd7deab4d70b0d1deabab2"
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


def verify_owned(root: Path, rows: list[dict]) -> None:
    assert rows and len({row["path"] for row in rows}) == len(rows), (
        "incomplete owned security inventory"
    )
    for row in rows:
        relative = PurePosixPath(row["path"])
        assert not relative.is_absolute() and ".." not in relative.parts, (
            "unsafe owned inventory path"
        )
        path = root / relative
        assert path.resolve().is_relative_to(root.resolve()), (
            "owned artifact escapes root"
        )
        info = path.lstat()
        if row["type"] == "file":
            assert (
                stat.S_ISREG(info.st_mode)
                and info.st_size == row["size"]
                and stat.S_IMODE(info.st_mode) == row["mode"]
                and sha256(path) == row["sha256"]
            ), "owned file bytes/mode differ: " + row["path"]
        else:
            assert (
                row["type"] == "symlink"
                and stat.S_ISLNK(info.st_mode)
                and str(path.readlink()) == row["target"]
                and sha256(path) == row["target_sha256"]
            ), "owned library link differs: " + row["path"]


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
    security = package["components"]["security"]
    assert security["recipe_sha256"] == SECURITY_RECIPE_SHA256, (
        "owned security source recipe differs"
    )
    path = root / "usr/share/ecm/provenance/owned/security.json"
    assert (
        path.is_file()
        and not path.is_symlink()
        and sha256(path) == security["receipt_sha256"]
    ), "owned security receipt differs from exact package"
    receipt = json.loads(path.read_text())
    assert (
        receipt["status"] == "BUILT_SECURITY_API_ONLY"
        and receipt["recipe_sha256"] == SECURITY_RECIPE_SHA256
    ), "owned security receipt subject differs"
    assert (
        receipt["architecture"]
        == {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    ), "owned security architecture differs"
    expected = {
        "speex": ("1.2.1", "libspeex.so.1"),
        "librsvg": ("2.63.4", "librsvg-2.so.2"),
    }
    assert {
        row["name"]: (row["version"], row["soname"]) for row in receipt["libraries"]
    } == expected, "security provider version/ABI set differs"
    verify_owned(root, receipt["owned_artifacts"])
    paths = ["/" + row["path"] for row in receipt["owned_artifacts"]]
    ownership = command("/sbin/apk", "info", "--who-owns", *paths).splitlines()
    assert len(ownership) == len(paths) and set(ownership) == {
        p + " is owned by ecm-owned-native-" + package["package"]["version"]
        for p in paths
    }, "owned native APK file ownership differs"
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
    assert not any(
        PurePosixPath(row["path"]).name.startswith("libxml2.")
        for row in receipt["owned_artifacts"]
    ), "owned libxml2 provider must not be packaged"
    library = "/usr/lib/libxml2.so.2"
    assert command("/sbin/apk", "info", "--who-owns", library).strip() == (
        library + " is owned by libxml2-" + by_name["libxml2"]["version"]
    ), "libxml2.so.2 is not the official Alpine package's file"
    vendor_ffmpeg = ffmpeg_runtime_packages(command, root)
    return {
        "distribution": "alpine",
        "release": release,
        "vendor_ffmpeg": vendor_ffmpeg,
        "owned_security_recipe_sha256": SECURITY_RECIPE_SHA256,
        "owned_security_libraries": {
            name: {"version": version, "soname": soname}
            for name, (version, soname) in expected.items()
        },
        "official_runtime_packages": {
            name: by_name[name]
            for name in [
                "ca-certificates",
                "ca-certificates-bundle",
                "brotli-libs",
                "libxml2",
            ]
        },
        "scope": "Actual installed owned-library bytes/links/APK ownership and official package origins only; complete source and advisory gates remain separate.",
    }
