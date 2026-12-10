"""Owned APKs must bind actual reviewed products/sources and temporary trust."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def packager(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "package_alpine_native", ROOT / "scripts/package_alpine_native.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_complete_component_set_is_required_not_a_subset_with_the_same_claim(packager):
    # Bead enhancedchannelmanager-fvbx4: FFmpeg is Alpine's ffmpeg package, so
    # the owned codec (Codec2/TwoLAME/Shine), JPEG XL and FFmpeg components are
    # gone. Bead zazmk.3 removed the security component (librsvg), which nothing
    # needed after that. Bead zazmk.2 removed gosu: Alpine's su-exec replaces
    # it. The remaining owned set is still required in full.
    assert set(packager.COMPONENTS) == {"resdet"}
    with pytest.raises(packager.BuildError, match="complete component set"):
        packager.validate_inputs({}, "amd64")


def test_owned_notices_remain_in_their_real_namespace(packager):
    packager.validate_runtime_path("usr/local/share/licenses/resdet/COPYING")


def test_package_version_changes_when_the_packaging_source_changes(packager):
    components = {"resdet": {"recipe_sha256": "a" * 64, "receipt_sha256": "b" * 64}}
    assert packager.package_version(components, "c" * 64) == packager.package_version(
        components, "c" * 64
    )
    assert packager.package_version(components, "c" * 64) != packager.package_version(
        components, "d" * 64
    )


def test_default_package_version_is_apk_scanner_compatible_and_keeps_all_digest_bits(
    packager,
):
    components = {"resdet": {"recipe_sha256": "a" * 64, "receipt_sha256": "b" * 64}}
    digest = hashlib.sha256(
        json.dumps(
            {
                "components": components,
                "packager_sha256": "c" * 64,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    version = packager.package_version(components, "c" * 64)
    assert re.fullmatch(r"1\.0(?:\.\d{1,10}){8}-r0", version)
    words = version.removesuffix("-r0").split(".")[2:]
    assert all(0 <= int(word) <= 0xFFFFFFFF for word in words)
    assert "".join(f"{int(word):08x}" for word in words) == digest
    assert (
        packager.package_version(components, "c" * 64, legacy=True)
        == "1.0~" + digest + "-r0"
    )


def test_packaging_locations_cannot_modify_component_evidence(packager, tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    for work, output in [
        (source / "new-work", tmp_path / "out"),
        (tmp_path / "work", source / "new-output"),
    ]:
        with pytest.raises(packager.BuildError, match="component evidence"):
            packager.validate_locations({"resdet": source}, work, output)
        assert not work.exists() and not output.exists()


@pytest.mark.parametrize(
    "bad", ["../../escape", "/absolute", "usr/../etc/shadow", "usr/file\nname"]
)
def test_package_inventory_paths_cannot_escape_or_ambiguate_ownership(packager, bad):
    with pytest.raises(packager.BuildError, match="package path"):
        packager.checked_path(bad)


def test_dependency_metadata_is_from_real_elf_not_name_aliases(packager):
    libraries = [
        {
            "soname": "libjxl.so.0.12",
            "needed": ["libjxl_cms.so.0.12", "libhwy.so.1", "libc.musl-x86_64.so.1"],
        },
        {
            "soname": "libjxl_cms.so.0.12",
            "needed": ["libhwy.so.1", "libc.musl-x86_64.so.1"],
        },
    ]
    provides, depends = packager.dependency_metadata(libraries)
    assert "so:libjxl.so.0.12=0" in provides
    assert "so:libjxl.so.0.11=0" not in provides
    assert depends == ["so:libc.musl-x86_64.so.1", "so:libhwy.so.1"]
    with pytest.raises(packager.BuildError, match="ELF provider"):
        packager.dependency_metadata(
            [{"soname": "libjxl.so.0.12", "needed": ["libc.so.6"]}]
        )


def test_staging_does_not_overwrite_evidence_and_binds_every_copy(packager, tmp_path):
    source, dest = tmp_path / "source", tmp_path / "stage"
    source.mkdir()
    (source / "file").write_bytes(b"reviewed bytes")
    (source / "link").symlink_to("file")
    inventory = packager.owned_artifacts(source)
    packager.copy_inventory(source, inventory, dest)
    assert packager.owned_artifacts(dest) == inventory
    with pytest.raises(packager.BuildError, match="collision"):
        packager.copy_inventory(source, inventory, dest)
    (source / "file").write_bytes(b"changed bytes")
    with pytest.raises(packager.BuildError, match="inventory"):
        packager.copy_inventory(source, inventory, tmp_path / "other")


def test_source_or_runtime_inventory_cannot_smuggle_a_key_or_setuid_file(
    packager, tmp_path
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"not an executable")
    (source / "file").chmod(0o4755)
    with pytest.raises(packager.BuildError, match="privileged mode"):
        packager.copy_inventory(
            source, packager.owned_artifacts(source), tmp_path / "dest"
        )
    with pytest.raises(packager.BuildError, match="runtime namespace"):
        packager.validate_runtime_path("etc/apk/keys/owned.pub")


def _component_inputs(packager, tmp_path, extra=None):
    directories, records = {}, {}
    for name, (recipe, status) in packager.COMPONENTS.items():
        directory = tmp_path / name
        (directory / "root/usr/local/lib").mkdir(parents=True)
        (directory / "root/usr/local/lib" / (name + ".so")).write_bytes(b"owned bytes")
        for relative in (extra or {}).get(name, []):
            path = directory / "root" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"smuggled owned media bytes")
        (directory / "sources").mkdir()
        (directory / "sources/source.tar").write_bytes(b"opaque source archive")
        records[name] = {
            "recipe_sha256": recipe,
            "status": status,
            "architecture": "amd64",
            "owned_artifacts": packager.owned_artifacts(directory / "root"),
            "source_files": packager.owned_artifacts(directory / "sources"),
        }
        directories[name] = directory
    for name, record in records.items():
        (directories[name] / "build-output.json").write_text(json.dumps(record))
    return directories, records


def test_packaging_binds_exactly_the_remaining_owned_component_receipts(
    packager, tmp_path
):
    directories, records = _component_inputs(packager, tmp_path)
    assert packager.validate_inputs(directories, "amd64") == records
    records["resdet"]["status"] = "BUILT_FFMPEG_ONLY"
    (directories["resdet"] / "build-output.json").write_text(
        json.dumps(records["resdet"])
    )
    with pytest.raises(packager.BuildError, match="recipe/status"):
        packager.validate_inputs(directories, "amd64")


def test_retired_owned_ffmpeg_component_cannot_be_packaged(packager, tmp_path):
    directories, _records = _component_inputs(packager, tmp_path)
    retired = tmp_path / "ffmpeg"
    retired.mkdir()
    directories["ffmpeg"] = retired
    with pytest.raises(packager.BuildError, match="complete component set"):
        packager.validate_inputs(directories, "amd64")


@pytest.mark.parametrize(
    "relative",
    [
        "usr/local/bin/ffmpeg",
        "usr/local/bin/ffprobe",
        "usr/local/lib64/libavcodec.so.62.28.100",
        "usr/local/lib64/libavformat.so.62",
        "usr/local/lib64/libswscale.so.9",
        "usr/local/lib64/libswresample.so.6",
        "usr/local/lib/libpostproc.so.59",
        "usr/lib/libjxl.so.0.12.0",
        "usr/lib/libjxl_threads.so.0.12",
        "usr/lib/libcodec2.so.1.2",
        "usr/lib/libtwolame.so.0",
        "usr/lib/libshine.so.3",
        "usr/local/share/licenses/ffmpeg/COPYING.GPLv3",
    ],
)
def test_owned_package_rejects_reentry_of_retired_ffmpeg_providers(
    packager, tmp_path, relative
):
    """FFmpeg and its retired owned providers come only from Alpine (fvbx4)."""
    directories, _records = _component_inputs(
        packager, tmp_path, {"resdet": [relative]}
    )
    with pytest.raises(packager.BuildError, match="Alpine's ffmpeg package"):
        packager.validate_inputs(directories, "amd64")


def test_owned_package_no_longer_claims_libjxl_or_an_ffmpeg_loader_purpose(packager):
    source = Path(packager.__file__).read_text()
    assert "libjxl=" not in source
    assert "FFMPEG" not in source and "build_alpine_ffmpeg" not in source


def test_existing_resdet_is_part_of_the_required_signed_component_set(packager):
    assert packager.COMPONENTS["resdet"] == (
        "530f7498262e5c38541513e01ca12b4f6964b61b80273f75ec8956ff5e17a82a",
        "BUILT_RESDET_ONLY",
    )


def test_retired_owned_security_component_cannot_be_packaged(packager, tmp_path):
    """Bead zazmk.3: the owned security (librsvg) component is refused outright."""
    directories, _records = _component_inputs(packager, tmp_path)
    retired = tmp_path / "security"
    retired.mkdir()
    directories["security"] = retired
    with pytest.raises(packager.BuildError, match="complete component set"):
        packager.validate_inputs(directories, "amd64")
    parser_source = Path(packager.__file__).read_text()
    assert "--security-dir" not in parser_source
    assert "build_alpine_security_libraries" not in parser_source


@pytest.mark.parametrize("component", ["resdet"])
@pytest.mark.parametrize(
    "relative",
    [
        "usr/lib/librsvg-2.so.2.63.4",
        "usr/lib/librsvg-2.so.2",
        "usr/lib/librsvg-2.so",
        "usr/local/lib/librsvg-2.so.2",
        "usr/local/bin/rsvg-convert",
        "usr/share/doc/ecm/alpine-native/librsvg/COPYING.LIB",
    ],
)
def test_owned_package_rejects_reentry_of_librsvg(
    packager, tmp_path, component, relative
):
    """No owned component may ship librsvg again without review (zazmk.3)."""
    directories, _records = _component_inputs(
        packager, tmp_path, {component: [relative]}
    )
    with pytest.raises(packager.BuildError, match="librsvg"):
        packager.validate_inputs(directories, "amd64")


def test_retired_owned_gosu_component_cannot_be_packaged(packager, tmp_path):
    """Bead zazmk.2: Alpine's su-exec replaces gosu; an owned gosu is refused."""
    directories, _records = _component_inputs(packager, tmp_path)
    retired = tmp_path / "gosu"
    retired.mkdir()
    directories["gosu"] = retired
    with pytest.raises(packager.BuildError, match="complete component set"):
        packager.validate_inputs(directories, "amd64")
    source = Path(packager.__file__).read_text()
    assert "--gosu-dir" not in source and "build_alpine_gosu" not in source


@pytest.mark.parametrize(
    "relative",
    [
        "usr/local/bin/gosu",
        "usr/local/lib/gosu/helper",
        "usr/local/share/licenses/gosu/LICENSE",
        "usr/local/share/licenses/gosu/vendor/golang.org/x/sys/LICENSE",
    ],
)
def test_owned_package_rejects_reentry_of_gosu(packager, tmp_path, relative):
    """No owned component may ship gosu or its notices again (bead zazmk.2)."""
    directories, _records = _component_inputs(
        packager, tmp_path, {"resdet": [relative]}
    )
    with pytest.raises(packager.BuildError, match="gosu"):
        packager.validate_inputs(directories, "amd64")


def test_owned_package_license_metadata_is_resdet_and_kiss_fft_only(packager):
    """gosu's Apache-2.0 and the retired FFmpeg's GPL leave the APK metadata."""
    assert packager.LICENSES == ("BSD-3-Clause", "LGPL-2.1-only", "MIT")
