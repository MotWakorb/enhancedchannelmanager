"""Alpine metadata checks retain identity behavior and exact owned library bytes."""

import ast
import hashlib
import importlib.util
import json
import platform
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def metadata():
    spec = importlib.util.spec_from_file_location(
        "alpine_runtime_metadata",
        ROOT / "tests/native_image/alpine_runtime_metadata.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_identity_checks_require_equal_named_and_numeric_records(metadata, monkeypatch):
    user = ["appuser", "x", "1000", "1000", "", "/home/appuser", "/bin/bash"]
    group = ["appuser", "x", "1000", ""]

    def command(*args):
        if args == ("getent", "passwd", "1000"):
            return ":".join(user) + "\n"
        if args == ("getent", "group", "1000"):
            return ":".join(group) + "\n"
        return "/usr/bin/getent is owned by musl-utils-1.2.6-r3\n"

    monkeypatch.setattr(
        metadata, "missing_identity", lambda: {"exit": 2, "stdout": "", "stderr": ""}
    )
    result = metadata.getent_metadata(command, user, group)
    assert result["getent_backend"] == "musl-utils"
    with pytest.raises(AssertionError, match="numeric"):
        metadata.getent_metadata(lambda *args: "different identity\n", user, group)


def test_missing_identity_is_a_real_failure_contract_not_a_version_banner(
    metadata, monkeypatch
):
    user = ["appuser", "x", "1000", "1000", "", "/home/appuser", "/bin/bash"]
    group = ["appuser", "x", "1000", ""]

    def command(*args):
        if args[0] == "getent":
            return ":".join(user if args[1] == "passwd" else group) + "\n"
        return "/usr/bin/getent is owned by musl-utils-1.2.6-r3\n"

    monkeypatch.setattr(
        metadata,
        "missing_identity",
        lambda: {"exit": 0, "stdout": "unexpected record", "stderr": ""},
    )
    with pytest.raises(AssertionError, match="missing identity"):
        metadata.getent_metadata(command, user, group)


def test_recorded_actual_getent_contract_drives_the_alpine_adapter(
    metadata, monkeypatch
):
    fixture = json.loads(
        (ROOT / "backend/tests/fixtures/alpine/getent-contract.json").read_text()
    )
    cases = {tuple(row["args"]): row for row in fixture["cases"]}
    user = cases["passwd", "appuser"]["stdout"].strip().split(":")
    group = cases["group", "appuser"]["stdout"].strip().split(":")

    def command(*args):
        if args[0] == "getent":
            return cases[tuple(args[1:])]["stdout"]
        return fixture["owner"]

    missing = cases["passwd", "ecm-missing-user-for-port-check"]
    monkeypatch.setattr(
        metadata,
        "missing_identity",
        lambda: {key: missing[key] for key in ["exit", "stdout", "stderr"]},
    )
    assert (
        metadata.getent_metadata(command, user, group)["getent_backend"] == "musl-utils"
    )
    assert cases["--version",]["exit"] == 1


def test_all_shared_behavioral_checks_and_source_gate_remain_unchanged():
    recorded = json.loads(
        (ROOT / "backend/tests/fixtures/alpine/runtime-function-ast.json").read_text()
    )["functions"]
    tree = ast.parse((ROOT / "tests/native_image/runtime_checks.py").read_text())
    functions = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert set(functions) == set(recorded) | {"alpine_metadata_adapter"}
    platform_test = ast.dump(
        ast.parse("if Path('/etc/alpine-release').is_file(): pass").body[0].test,
        include_attributes=False,
    )
    for name, node in functions.items():
        if name == "alpine_metadata_adapter":
            continue
        if name in {"getent_checks", "security_runtime_packages"}:
            node.body = [
                part
                for part in node.body
                if not isinstance(part, ast.If)
                or ast.dump(part.test, include_attributes=False) != platform_test
            ]
        assert (
            hashlib.sha256(
                ast.dump(node, include_attributes=False).encode()
            ).hexdigest()
            == recorded[name]
        ), name


def test_shared_runtime_loads_only_the_pinned_read_only_platform_adapter():
    path = ROOT / "tests/native_image/runtime_checks.py"
    spec = importlib.util.spec_from_file_location("shared_runtime_checks", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    adapter = module.alpine_metadata_adapter()
    # Bead zazmk.3: the owned security component (librsvg) is removed.
    # Bead zazmk.2: gosu is replaced by Alpine's su-exec; only resdet is owned.
    assert adapter.OWNED_COMPONENTS == ("resdet",)
    assert not hasattr(adapter, "SECURITY_RECIPE_SHA256")


@pytest.mark.parametrize("check", ["getent_checks", "security_runtime_packages"])
@pytest.mark.parametrize("reject", [False, True])
def test_shared_runtime_selects_alpine_metadata_explicitly_and_preserves_failures(
    monkeypatch, check, reject
):
    path = ROOT / "tests/native_image/runtime_checks.py"
    spec = importlib.util.spec_from_file_location("alpine_runtime_dispatch", path)
    assert spec and spec.loader
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path: True if str(path) == "/etc/alpine-release" else real_is_file(path),
    )
    outputs = {
        (
            "getent",
            "passwd",
            "appuser",
        ): "appuser:x:1000:1000::/home/appuser:/bin/bash\n",
        ("getent", "group", "appuser"): "appuser:x:1000:\n",
    }

    def command(*args):
        return outputs[args]

    monkeypatch.setattr(runtime, "command", command)
    calls = []

    def adapted(*args):
        calls.append(args)
        assert args[0] is command
        if check == "getent_checks":
            assert args[1:] == (
                ["appuser", "x", "1000", "1000", "", "/home/appuser", "/bin/bash"],
                ["appuser", "x", "1000", ""],
            )
        else:
            assert len(args) == 1
        if reject:
            raise AssertionError("actual Alpine metadata mismatch")
        return {"selected": "alpine-exact-metadata"}

    monkeypatch.setattr(
        runtime,
        "alpine_metadata_adapter",
        lambda: SimpleNamespace(
            getent_metadata=adapted, security_runtime_packages=adapted
        ),
    )
    if reject:
        with pytest.raises(AssertionError, match="actual Alpine metadata mismatch"):
            getattr(runtime, check)()
    else:
        assert getattr(runtime, check)() == {"selected": "alpine-exact-metadata"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "version,current",
    [
        ("2.13.9-r5", True),
        ("2.13.9-r6", True),
        ("2.13.10-r0", True),
        ("2.14.0-r0", True),
        ("2.13.9-r4", False),
        ("2.13.9-r3", False),
        ("2.13.8-r9", False),
        ("2.13.9", False),
        ("garbage", False),
    ],
)
def test_vendor_libxml2_floor_requires_the_vendor_fixed_revision(
    metadata, version, current
):
    assert metadata.vendor_libxml2_current(version) is current


def _security_root(tmp_path, *, components=("resdet",), provides=()):
    """A minimal installed tree: owned resdet package, vendor libxml2.

    Since bead enhancedchannelmanager-zazmk.3 the owned package has no
    security component and nothing in the image provides librsvg. Since bead
    zazmk.2 it has no gosu component either: Alpine's su-exec drops privileges.
    """
    (tmp_path / "etc/apk").mkdir(parents=True)
    (tmp_path / "etc/alpine-release").write_text("3.24.4\n")
    (tmp_path / "etc/apk/repositories").write_text(
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/main\n"
        "https://dl-cdn.alpinelinux.org/alpine/v3.24/community\n"
    )
    # Alpine's signed BusyBox (bead zazmk.1) and su-exec (bead zazmk.2) are
    # part of every runtime.
    _busybox_database(tmp_path, _busybox_installed() + _su_exec_installed())
    provenance = tmp_path / "usr/share/ecm/provenance"
    (provenance / "owned").mkdir(parents=True)
    for name in components:
        (provenance / "owned" / (name + ".json")).write_text("{}")
    (provenance / "native-package.json").write_text(
        json.dumps(
            {
                "status": "SIGNED_OWNED_APK_ONLY",
                "package": {"name": "ecm-owned-native", "version": "1.0.1-r0"},
                "components": {
                    name: {"recipe_sha256": "a" * 64, "receipt_sha256": "b" * 64}
                    for name in components
                },
                "provides": list(provides),
            }
        )
    )


def _installed(libxml2_version="2.13.9-r5", libxml2_origin="libxml2", extra=()):
    rows = _ffmpeg_installed() + _busybox_installed() + _su_exec_installed() + [
        {"name": "ca-certificates", "origin": "ca-certificates", "version": "1-r0"},
        {
            "name": "ca-certificates-bundle",
            "origin": "ca-certificates",
            "version": "1-r0",
        },
        {"name": "brotli-libs", "origin": "brotli", "version": "1.2.1-r0"},
        *extra,
    ]
    if libxml2_version is not None:
        rows.append(
            {
                "name": "libxml2",
                "origin": libxml2_origin,
                "version": libxml2_version,
            }
        )
    return rows


def _command(installed, libxml2_owner):
    def command(*args):
        if args[:3] == ("/sbin/apk", "info", "--who-owns"):
            lines = []
            for path in args[3:]:
                if path == "/usr/lib/libxml2.so.2":
                    lines.append(path + " is owned by " + libxml2_owner)
                elif any(path in files for files in FFMPEG_FILES.values()):
                    package = next(
                        n for n, files in FFMPEG_FILES.items() if path in files
                    )
                    lines.append(path + " is owned by " + package + "-8.1.4-r0")
                elif any(path in files for files in BUSYBOX_FILES.values()):
                    package = next(
                        n for n, files in BUSYBOX_FILES.items() if path in files
                    )
                    lines.append(path + " is owned by " + package + "-1.37.0-r35")
                elif path == SU_EXEC_FILE:
                    lines.append(path + " is owned by su-exec-0.3-r0")
                else:
                    lines.append(path + " is owned by ecm-owned-native-1.0.1-r0")
            return "\n".join(lines) + "\n"
        assert args[:3] == ("/sbin/apk", "query", "--from")
        return json.dumps(installed)

    return command


def test_security_runtime_requires_the_vendor_libxml2_package(metadata, tmp_path):
    _security_root(tmp_path)
    result = metadata.security_runtime_packages(
        _command(_installed(), "libxml2-2.13.9-r5"), tmp_path
    )
    assert result["owned_components"] == ["resdet"]
    assert result["librsvg"] == "absent"
    assert result["vendor_su_exec"]["version"] == "0.3-r0"
    assert result["vendor_su_exec"]["gosu_paths"] == []
    assert result["official_runtime_packages"]["libxml2"]["version"] == "2.13.9-r5"


@pytest.mark.parametrize(
    "defect,message",
    [
        ("absent", "missing official runtime security provider: libxml2"),
        ("foreign-origin", "missing official runtime security provider: libxml2"),
        ("old-revision", "vendor-fixed 2.13.9-r5 floor"),
        ("file-owner", "not the official Alpine package"),
    ],
)
def test_security_runtime_rejects_missing_old_or_substituted_libxml2(
    metadata, tmp_path, defect, message
):
    _security_root(tmp_path)
    installed = {
        "absent": _installed(libxml2_version=None),
        "foreign-origin": _installed(libxml2_origin="ecm-owned-native"),
        "old-revision": _installed(libxml2_version="2.13.9-r4"),
    }.get(defect, _installed())
    owner = (
        "ecm-owned-native-1.0.1-r0" if defect == "file-owner" else "libxml2-2.13.9-r5"
    )
    with pytest.raises(AssertionError, match=message):
        metadata.security_runtime_packages(_command(installed, owner), tmp_path)


@pytest.mark.parametrize(
    "route,message",
    [
        ("owned-security-component", "owned native component set differs"),
        ("owned-security-receipt", "retired owned security receipt"),
        ("owned-provides-librsvg", "librsvg present"),
        ("owned-provides-soname", "librsvg present"),
        ("usr-lib-library", "librsvg present"),
        ("usr-local-lib-library", "librsvg present"),
        ("rsvg-convert", "librsvg present"),
        ("alpine-librsvg-package", "librsvg present"),
        ("alpine-rsvg-convert-package", "librsvg present"),
    ],
)
def test_librsvg_must_not_return_owned_or_alpine_without_review(
    metadata, tmp_path, route, message
):
    """Bead zazmk.3: nothing needs librsvg; no route may bring it back."""
    components = ("resdet",)
    provides = ()
    extra = ()
    if route == "owned-security-component":
        components = ("resdet", "security")
    elif route == "owned-provides-librsvg":
        provides = ("librsvg=2.63.4-r0",)
    elif route == "owned-provides-soname":
        provides = ("so:librsvg-2.so.2=0",)
    elif route == "alpine-librsvg-package":
        extra = ({"name": "librsvg", "origin": "librsvg", "version": "2.62.3-r0"},)
    elif route == "alpine-rsvg-convert-package":
        extra = (
            {"name": "rsvg-convert", "origin": "librsvg", "version": "2.62.3-r0"},
        )
    _security_root(tmp_path, components=components, provides=provides)
    files = {
        "owned-security-receipt": "usr/share/ecm/provenance/owned/security.json",
        "usr-lib-library": "usr/lib/librsvg-2.so.2",
        "usr-local-lib-library": "usr/local/lib/librsvg-2.so.2.63.4",
        "rsvg-convert": "usr/bin/rsvg-convert",
    }
    if route in files:
        path = tmp_path / files[route]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"returned")
    command = _command(_installed(extra=extra), "libxml2-2.13.9-r5")
    with pytest.raises(AssertionError, match=message):
        metadata.security_runtime_packages(command, tmp_path)


# Bead enhancedchannelmanager-fvbx4: FFmpeg is Alpine's signed ffmpeg package.
FFMPEG_FILES = {
    "ffmpeg": ["/usr/bin/ffmpeg", "/usr/bin/ffprobe"],
    "ffmpeg-libavcodec": ["/usr/lib/libavcodec.so.62"],
    "ffmpeg-libavdevice": ["/usr/lib/libavdevice.so.62"],
    "ffmpeg-libavfilter": ["/usr/lib/libavfilter.so.11"],
    "ffmpeg-libavformat": ["/usr/lib/libavformat.so.62"],
    "ffmpeg-libavutil": ["/usr/lib/libavutil.so.60"],
    "ffmpeg-libswresample": ["/usr/lib/libswresample.so.6"],
    "ffmpeg-libswscale": ["/usr/lib/libswscale.so.9"],
}


@pytest.mark.parametrize(
    "version,current",
    [
        ("8.1.4-r0", True),
        ("8.1.4-r1", True),
        ("8.1.5-r0", True),
        ("8.2-r0", True),
        ("9.0-r0", True),
        ("8.1.3-r9", False),
        ("8.1.3-r0", False),
        ("8.1-r5", False),
        ("8.1.4", False),
        ("8.1.4-r", False),
        ("garbage", False),
    ],
)
def test_vendor_ffmpeg_floor_is_the_8_1_4_r0_fixed_release(metadata, version, current):
    assert metadata.vendor_ffmpeg_current(version) is current


def _ffmpeg_installed(version="8.1.4-r0", origin="ffmpeg", skip=None, versions=None):
    rows = []
    for name in FFMPEG_FILES:
        if name == skip:
            continue
        rows.append(
            {
                "name": name,
                "origin": origin,
                "version": (versions or {}).get(name, version),
            }
        )
    return rows


def _ffmpeg_command(installed, owners=None):
    def command(*args):
        if args[:3] == ("/sbin/apk", "info", "--who-owns"):
            by_name = {row["name"]: row["version"] for row in installed}
            lines = []
            for path in args[3:]:
                package = next(n for n, files in FFMPEG_FILES.items() if path in files)
                owner = (owners or {}).get(path, package + "-" + by_name.get(package, "?"))
                lines.append(path + " is owned by " + owner)
            return "\n".join(lines) + "\n"
        assert args[:3] == ("/sbin/apk", "query", "--from")
        return json.dumps(installed)

    return command


def test_vendor_ffmpeg_runtime_binds_every_split_package_and_file(metadata, tmp_path):
    result = metadata.ffmpeg_runtime_packages(
        _ffmpeg_command(_ffmpeg_installed()), tmp_path
    )
    assert result["package"] == "ffmpeg" and result["version"] == "8.1.4-r0"
    assert set(result["packages"]) == set(FFMPEG_FILES)
    assert result["owned_ffmpeg_copies"] == []


@pytest.mark.parametrize(
    "defect,message",
    [
        ("absent-libavformat", "missing official Alpine FFmpeg package"),
        ("foreign-origin", "missing official Alpine FFmpeg package"),
        ("old-release", "8.1.4-r0 floor"),
        ("mixed-versions", "one Alpine ffmpeg release"),
        ("file-owner", "not the official Alpine package"),
        ("owned-usr-local-ffmpeg", "owned FFmpeg copy"),
        ("owned-usr-local-lib64-libavcodec", "owned FFmpeg copy"),
    ],
)
def test_vendor_ffmpeg_runtime_rejects_missing_old_mixed_or_owned_copies(
    metadata, tmp_path, defect, message
):
    installed = {
        "absent-libavformat": _ffmpeg_installed(skip="ffmpeg-libavformat"),
        "foreign-origin": _ffmpeg_installed(origin="ecm-owned-native"),
        "old-release": _ffmpeg_installed(version="8.1.3-r0"),
        "mixed-versions": _ffmpeg_installed(
            versions={"ffmpeg-libavcodec": "8.1.4-r1"}
        ),
    }.get(defect, _ffmpeg_installed())
    owners = (
        {"/usr/bin/ffprobe": "ecm-owned-native-1.0.1-r0"}
        if defect == "file-owner"
        else None
    )
    if defect == "owned-usr-local-ffmpeg":
        (tmp_path / "usr/local/bin").mkdir(parents=True)
        (tmp_path / "usr/local/bin/ffmpeg").write_bytes(b"owned build")
    elif defect == "owned-usr-local-lib64-libavcodec":
        (tmp_path / "usr/local/lib64").mkdir(parents=True)
        (tmp_path / "usr/local/lib64/libavcodec.so.62.28.100").write_bytes(b"owned")
    with pytest.raises(AssertionError, match=message):
        metadata.ffmpeg_runtime_packages(_ffmpeg_command(installed, owners), tmp_path)


def test_security_runtime_reports_the_vendor_ffmpeg_package(metadata, monkeypatch):
    """The final-image runtime gate runs the vendor check, not only a unit seam."""
    source = (ROOT / "tests/native_image/alpine_runtime_metadata.py").read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "security_runtime_packages"
    )
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "ffmpeg_runtime_packages" in calls


# Bead enhancedchannelmanager-zazmk.1: BusyBox is Alpine's signed package. The
# retired owned build was 1.37.0_p20261109-r0, which apk orders ABOVE 1.37.0-r35,
# so a plain version comparison would wrongly accept it. Bead yoq8i raised the
# floor from r32 to r35, the first Alpine release that fixes CVE-2025-60876.
BUSYBOX_FILES = {
    "busybox": ["/bin/busybox"],
    "busybox-binsh": ["/bin/sh"],
    "ssl_client": ["/usr/bin/ssl_client"],
}
OWNED_BUSYBOX_VERSION = "1.37.0_p20261109-r0"
ALPINE_COMMIT = "c3ef5d10e6ef6528852c51f0564963e2f8c1be19"


@pytest.mark.parametrize(
    "version,current",
    [
        ("1.37.0-r35", True),
        ("1.37.0-r36", True),
        ("1.37.1-r0", True),
        ("1.38.0-r0", True),
        ("1.37.0-r34", False),
        ("1.37.0-r32", False),
        ("1.37.0-r31", False),
        ("1.36.1-r40", False),
        (OWNED_BUSYBOX_VERSION, False),
        ("1.37.0", False),
        ("garbage", False),
    ],
)
def test_vendor_busybox_floor_is_alpine_1_37_0_r35_not_an_owned_suffix(
    metadata, version, current
):
    assert metadata.vendor_busybox_current(version) is current


def _busybox_installed(version="1.37.0-r35", origin="busybox", skip=None, versions=None):
    return [
        {
            "name": name,
            "origin": origin,
            "version": (versions or {}).get(name, version),
        }
        for name in BUSYBOX_FILES
        if name != skip
    ]


def _busybox_database(root, installed, commit=ALPINE_COMMIT):
    """Installed-database records; Alpine's builder stamps the aports commit."""
    path = root / "lib/apk/db/installed"
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = []
    for row in installed:
        lines = ["P:" + row["name"], "V:" + row["version"], "o:" + row["origin"]]
        if commit is not None:
            lines.append("c:" + commit)
        blocks.append("\n".join(lines))
    path.write_text("\n\n".join(blocks) + "\n\n")


def _busybox_command(installed, owners=None):
    def command(*args):
        if args[:3] == ("/sbin/apk", "info", "--who-owns"):
            by_name = {row["name"]: row["version"] for row in installed}
            lines = []
            for path in args[3:]:
                package = next(n for n, files in BUSYBOX_FILES.items() if path in files)
                owner = (owners or {}).get(path, package + "-" + by_name.get(package, "?"))
                lines.append(path + " is owned by " + owner)
            return "\n".join(lines) + "\n"
        assert args[:3] == ("/sbin/apk", "query", "--from")
        return json.dumps(installed)

    return command


def test_vendor_busybox_runtime_binds_alpine_packages_and_shell(metadata, tmp_path):
    installed = _busybox_installed()
    _busybox_database(tmp_path, installed)
    result = metadata.busybox_runtime_packages(_busybox_command(installed), tmp_path)
    assert result["package"] == "busybox" and result["version"] == "1.37.0-r35"
    assert set(result["packages"]) == set(BUSYBOX_FILES)
    assert result["file_owners"] == [
        "/bin/busybox is owned by busybox-1.37.0-r35",
        "/bin/sh is owned by busybox-binsh-1.37.0-r35",
        "/usr/bin/ssl_client is owned by ssl_client-1.37.0-r35",
    ]
    assert result["owned_busybox_copies"] == []


@pytest.mark.parametrize(
    "defect,message",
    [
        ("absent-binsh", "missing official Alpine BusyBox package"),
        ("foreign-origin", "missing official Alpine BusyBox package"),
        ("old-release", "1.37.0-r35 floor"),
        ("owned-version", "1.37.0-r35 floor"),
        ("mixed-versions", "one Alpine busybox release"),
        ("no-aports-commit", "not an Alpine-built package"),
        ("shell-owner", "not the official Alpine package"),
        ("busybox-owner", "not the official Alpine package"),
        ("owned-usr-local-busybox", "owned BusyBox copy"),
        ("owned-provenance-receipt", "owned BusyBox copy"),
        ("owned-sources", "owned BusyBox copy"),
        ("owned-signature-evidence", "owned BusyBox copy"),
        ("owned-signing-key", "owned BusyBox copy"),
    ],
)
def test_vendor_busybox_runtime_rejects_missing_old_owned_or_substituted(
    metadata, tmp_path, defect, message
):
    installed = {
        "absent-binsh": _busybox_installed(skip="busybox-binsh"),
        "foreign-origin": _busybox_installed(origin="ecm-owned-busybox"),
        "old-release": _busybox_installed(version="1.37.0-r34"),
        "owned-version": _busybox_installed(version=OWNED_BUSYBOX_VERSION),
        "mixed-versions": _busybox_installed(versions={"ssl_client": "1.37.0-r36"}),
    }.get(defect, _busybox_installed())
    _busybox_database(
        tmp_path, installed, commit=None if defect == "no-aports-commit" else ALPINE_COMMIT
    )
    owners = {
        "shell-owner": {"/bin/sh": "bash-5.3.3-r1"},
        "busybox-owner": {"/bin/busybox": "ecm-owned-native-1.0.1-r0"},
    }.get(defect)
    files = {
        "owned-usr-local-busybox": "usr/local/bin/busybox",
        "owned-provenance-receipt": "usr/share/ecm/provenance/busybox-installed.json",
        "owned-sources": "usr/share/ecm/sources/busybox/owned-recipe/manifest.json",
        "owned-signature-evidence": (
            "usr/share/ecm/provenance/owned-signatures/busybox/build-output.json"
        ),
        "owned-signing-key": "etc/apk/keys/ecm-busybox.rsa.pub",
    }
    if defect in files:
        path = tmp_path / files[defect]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owned")
    with pytest.raises(AssertionError, match=message):
        metadata.busybox_runtime_packages(_busybox_command(installed, owners), tmp_path)


def test_security_runtime_reports_the_vendor_busybox_package():
    """The final-image runtime gate runs the BusyBox check, not only a unit seam."""
    source = (ROOT / "tests/native_image/alpine_runtime_metadata.py").read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "security_runtime_packages"
    )
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "busybox_runtime_packages" in calls


# Bead enhancedchannelmanager-zazmk.2 (PO decision 2026-12-10): gosu is replaced
# by Alpine's signed su-exec package; ECM's owned gosu build, its Go toolchain
# and its sources leave the image. su-exec-0.3-r0 is the v3.24 stable release.
SU_EXEC_FILE = "/sbin/su-exec"


def _su_exec_installed(version="0.3-r0", origin="su-exec", name="su-exec"):
    return [{"name": name, "origin": origin, "version": version}]


def _su_exec_command(installed, owner=None):
    def command(*args):
        if args[:3] == ("/sbin/apk", "info", "--who-owns"):
            assert args[3:] == (SU_EXEC_FILE,)
            by_name = {row["name"]: row["version"] for row in installed}
            return (
                SU_EXEC_FILE
                + " is owned by "
                + (owner or "su-exec-" + by_name.get("su-exec", "?"))
                + "\n"
            )
        assert args[:3] == ("/sbin/apk", "query", "--from")
        return json.dumps(installed)

    return command


@pytest.mark.parametrize(
    "version,current",
    [
        ("0.3-r0", True),
        ("0.3-r1", True),
        ("0.3.1-r0", True),
        ("0.4-r0", True),
        ("1.0-r0", True),
        ("0.2-r3", False),
        ("0.2.9-r9", False),
        ("0.3", False),
        ("0.3_p1-r0", False),
        ("garbage", False),
    ],
)
def test_vendor_su_exec_floor_is_the_alpine_0_3_r0_release(metadata, version, current):
    assert metadata.vendor_su_exec_current(version) is current


def test_vendor_su_exec_runtime_binds_the_alpine_package_and_file(metadata, tmp_path):
    installed = _su_exec_installed()
    _busybox_database(tmp_path, installed)
    result = metadata.su_exec_runtime_packages(_su_exec_command(installed), tmp_path)
    assert result["package"] == "su-exec" and result["version"] == "0.3-r0"
    assert result["file_owner"] == "/sbin/su-exec is owned by su-exec-0.3-r0"
    assert result["gosu_paths"] == []


@pytest.mark.parametrize(
    "defect,message",
    [
        ("absent", "missing official Alpine su-exec package"),
        ("foreign-origin", "missing official Alpine su-exec package"),
        ("old-release", "0.3-r0 floor"),
        ("no-aports-commit", "not an Alpine-built package"),
        ("file-owner", "not the official Alpine package"),
        ("alpine-gosu-package", "gosu in the image"),
        ("owned-gosu-binary", "gosu in the image"),
        ("gosu-on-another-path", "gosu in the image"),
        ("owned-gosu-receipt", "gosu in the image"),
        ("owned-gosu-sources", "gosu in the image"),
        ("owned-gosu-notices", "gosu in the image"),
    ],
)
def test_vendor_su_exec_runtime_rejects_missing_old_substituted_or_gosu(
    metadata, tmp_path, defect, message
):
    installed = {
        "absent": [],
        "foreign-origin": _su_exec_installed(origin="ecm-owned-native"),
        "old-release": _su_exec_installed(version="0.2-r3"),
        "alpine-gosu-package": _su_exec_installed()
        + [{"name": "gosu", "origin": "gosu", "version": "1.19-r6"}],
    }.get(defect, _su_exec_installed())
    _busybox_database(
        tmp_path, installed, commit=None if defect == "no-aports-commit" else ALPINE_COMMIT
    )
    owner = "ecm-owned-native-1.0.1-r0" if defect == "file-owner" else None
    files = {
        "owned-gosu-binary": "usr/local/bin/gosu",
        "gosu-on-another-path": "opt/tools/bin/gosu",
        "owned-gosu-receipt": "usr/share/ecm/provenance/owned/gosu.json",
        "owned-gosu-sources": "usr/share/ecm/sources/owned/gosu/gosu.json",
        "owned-gosu-notices": "usr/local/share/licenses/gosu/LICENSE",
    }
    if defect in files:
        path = tmp_path / files[defect]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owned")
    with pytest.raises(AssertionError, match=message):
        metadata.su_exec_runtime_packages(_su_exec_command(installed, owner), tmp_path)


def test_owned_gosu_component_is_refused_by_the_security_runtime(metadata, tmp_path):
    """A native package still binding the owned gosu component fails (zazmk.2)."""
    _security_root(tmp_path, components=("gosu", "resdet"))
    command = _command(_installed(), "libxml2-2.13.9-r5")
    with pytest.raises(AssertionError, match="owned native component set differs"):
        metadata.security_runtime_packages(command, tmp_path)


def test_security_runtime_reports_the_vendor_su_exec_package():
    """The final-image runtime gate runs the su-exec check, not only a unit seam."""
    source = (ROOT / "tests/native_image/alpine_runtime_metadata.py").read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "security_runtime_packages"
    )
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "su_exec_runtime_packages" in calls
