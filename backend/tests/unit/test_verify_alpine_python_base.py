"""Pinned real OCI metadata and layer bytes must bind every base-installed file."""

import base64
import gzip
import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def verifier(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_python_base", ROOT / "scripts/verify_alpine_python_base.py"
    )
    assert spec and spec.loader
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.fixture
def recorded(tmp_path):
    fixture = json.loads(
        gzip.decompress(
            (
                ROOT / "backend/tests/fixtures/alpine/python-base-oci-metadata.json.gz"
            ).read_bytes()
        )
    )
    root = tmp_path / "bundle"
    root.mkdir()
    for name, content in fixture["files"].items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(content))
    return root


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_real_pinned_official_metadata_selects_only_requested_platform(
    verifier, recorded, architecture
):
    result = verifier.metadata(recorded, architecture)
    assert result["config"]["architecture"] == architecture
    assert (
        len(result["manifest"]["layers"])
        == len(result["config"]["rootfs"]["diff_ids"])
        == 4
    )
    assert result["python_version"] == "3.12.16"
    assert result["source_commit"] == "3d7e95597e56a415d9e4abc0f15877e005d2cb2e"


def test_delivery_root_cannot_be_a_redirecting_symlink(verifier, recorded, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(recorded, target_is_directory=True)
    with pytest.raises(verifier.InputError):
        verifier.metadata(alias, "amd64")


@pytest.mark.parametrize("mutation", ["index", "manifest", "config", "missing-config"])
def test_relabeling_a_top_level_manifest_or_config_is_denied(
    verifier, recorded, mutation
):
    original = verifier.metadata(recorded, "amd64")
    path = recorded / "index.json"
    if mutation == "manifest":
        path = recorded / "blobs" / original["manifest_digest"][7:]
    elif mutation in {"config", "missing-config"}:
        path = recorded / "blobs" / original["manifest"]["config"]["digest"][7:]
    if mutation == "missing-config":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(verifier.InputError):
        verifier.metadata(recorded, "amd64")


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_original_digest_bound_provenance_contains_the_entire_original_recipe(
    verifier, recorded, architecture
):
    meta = verifier.metadata(recorded, architecture)
    recipe = (recorded / "recipe/Dockerfile").read_bytes()
    assert (
        hashlib.sha256(recipe).hexdigest()
        == "a30357f54a3531398414358c869b8bb07ae5aa95f488c20c8481e00238057415"
    )
    verifier.attestations(recorded, meta, recipe)
    assert (
        len(meta["used"]) == 7
    )  # Index, image manifest/config, attestation manifest/config, two predicates.


def test_recipe_cannot_change_under_unchanged_official_provenance(verifier, recorded):
    meta = verifier.metadata(recorded, "amd64")
    with pytest.raises(verifier.InputError, match="recipe"):
        verifier.attestations(
            recorded,
            meta,
            (recorded / "recipe/Dockerfile").read_bytes() + b"RUN unreviewed\n",
        )


def test_missing_original_sbom_is_not_silently_skipped(verifier, recorded):
    meta = verifier.metadata(recorded, "amd64")
    att = next(
        r
        for r in meta["index"]["manifests"]
        if r.get("annotations", {}).get("vnd.docker.reference.digest")
        == meta["manifest_digest"]
    )
    manifest = json.loads((recorded / "blobs" / att["digest"][7:]).read_text())
    sbom = next(
        r
        for r in manifest["layers"]
        if r.get("annotations", {}).get("in-toto.io/predicate-type")
        == "https://spdx.dev/Document"
    )
    (recorded / "blobs" / sbom["digest"][7:]).unlink()
    with pytest.raises(verifier.InputError):
        verifier.attestations(
            recorded, meta, (recorded / "recipe/Dockerfile").read_bytes()
        )


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_real_last_layer_preserves_every_original_python_link(
    verifier, recorded, architecture
):
    meta = verifier.metadata(recorded, architecture)
    layer = meta["manifest"]["layers"][-1]
    rows = verifier.layer_files(
        recorded / "blobs" / layer["digest"][7:],
        layer,
        meta["config"]["rootfs"]["diff_ids"][-1],
    )
    links = {row["path"]: row["linkname"] for row in rows if row["type"] == "symlink"}
    assert links == {
        "usr/local/bin/idle": "idle3",
        "usr/local/bin/pip": "pip3",
        "usr/local/bin/pydoc": "pydoc3",
        "usr/local/bin/python": "python3",
        "usr/local/bin/python-config": "python3-config",
    }


@pytest.mark.parametrize("mutation", ["compressed", "uncompressed"])
def test_both_original_compressed_blob_and_config_diff_id_are_required(
    verifier, recorded, mutation
):
    meta = verifier.metadata(recorded, "amd64")
    layer = meta["manifest"]["layers"][-1].copy()
    path = recorded / "blobs" / layer["digest"][7:]
    diff_id = meta["config"]["rootfs"]["diff_ids"][-1]
    if mutation == "compressed":
        path.write_bytes(path.read_bytes() + b"changed")
    else:
        diff_id = "sha256:" + "0" * 64
    with pytest.raises(verifier.InputError):
        verifier.layer_files(path, layer, diff_id)


def test_observed_tzdata_hardlinks_are_outside_the_python_local_namespace(
    verifier, tmp_path
):
    # Actual original layer metadata: tzdata uses hardlinks outside /usr/local.
    path = tmp_path / "layer.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        item = tarfile.TarInfo("usr/share/zoneinfo/Africa/Accra")
        item.type = tarfile.LNKTYPE
        item.linkname = "usr/share/zoneinfo/Africa/Abidjan"
        archive.addfile(item)
    raw = path.read_bytes()
    descriptor = {
        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
    }
    assert (
        verifier.layer_files(
            path,
            descriptor,
            "sha256:" + hashlib.sha256(gzip.decompress(raw)).hexdigest(),
        )
        == []
    )


@pytest.mark.parametrize(
    "mutation", ["whiteout", "duplicate", "escape", "device", "hardlink"]
)
def test_unsupported_or_unsafe_layer_semantics_cannot_silently_disappear(
    verifier, tmp_path, mutation
):
    path = tmp_path / "layer.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        name = {"whiteout": "usr/local/.wh.python", "escape": "../operator"}.get(
            mutation, "usr/local/file"
        )
        member = tarfile.TarInfo(name)
        if mutation == "device":
            member.type = tarfile.CHRTYPE
        elif mutation == "hardlink":
            member.type = tarfile.LNKTYPE
            member.linkname = "other"
        archive.addfile(member, io.BytesIO())
        if mutation == "duplicate":
            archive.addfile(member, io.BytesIO())
    data = path.read_bytes()
    descriptor = {
        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }
    diff_id = "sha256:" + hashlib.sha256(gzip.decompress(data)).hexdigest()
    with pytest.raises(verifier.InputError):
        verifier.layer_files(path, descriptor, diff_id)


@pytest.fixture
def installed(tmp_path):
    root = tmp_path / "installed"
    root.mkdir()
    file = root / "usr/local/bin/python3.12"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"exact base fixture ELF bytes")
    file.chmod(0o755)
    link = file.with_name("python")
    link.symlink_to("python3.12")
    rows = []
    for path in [file, link]:
        stat = path.lstat()
        row = {
            "path": path.relative_to(root).as_posix(),
            "type": "symlink" if path.is_symlink() else "file",
            "mode": stat.st_mode & 0o7777,
            "uid": stat.st_uid,
            "gid": stat.st_gid,
        }
        if path.is_symlink():
            row["linkname"] = path.readlink().as_posix()
        else:
            row.update(
                size=stat.st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest()
            )
        rows.append(row)
    return root, rows


def test_installed_bytes_and_symlinks_are_checked_not_a_version_banner(
    verifier, installed
):
    root, rows = installed
    assert verifier.installed_files(root, rows)["verified_base_files"] == 2


@pytest.mark.parametrize(
    "mutation",
    ["missing", "changed", "mode", "link", "link-text", "parent-symlink"],
)
def test_actual_base_file_mutations_cannot_hide_behind_correct_oci_evidence(
    verifier, installed, tmp_path, mutation
):
    root, rows = installed
    file = root / "usr/local/bin/python3.12"
    if mutation == "missing":
        file.unlink()
    elif mutation == "changed":
        changed = bytearray(file.read_bytes())
        changed[0] ^= 1
        file.write_bytes(changed)
    elif mutation == "mode":
        file.chmod(0o777)
    elif mutation == "link":
        file.with_name("python").unlink()
        file.with_name("python").symlink_to("/operator/python")
    elif mutation == "link-text":
        # Same referent, different link text. Path.readlink() collapses
        # "./python3.12" to "python3.12", so a normalizing comparison would
        # wave this drift through (bead om12r).
        file.with_name("python").unlink()
        file.with_name("python").symlink_to("./python3.12")
    else:
        target = tmp_path / "unrelated"
        file.parent.rename(target)
        file.parent.symlink_to(target)
    with pytest.raises(verifier.InputError):
        verifier.installed_files(root, rows)


def test_recorded_link_text_is_compared_raw_not_normalized(verifier, installed):
    """The tar linkname is recorded verbatim, so the live text must match verbatim.

    A non-normalized original ("./python3.12") installed as itself must verify;
    comparing a normalized readlink against it would reject the exact original.
    """
    root, rows = installed
    link = root / "usr/local/bin/python"
    link.unlink()
    link.symlink_to("./python3.12")
    rows[1]["linkname"] = "./python3.12"
    assert verifier.installed_files(root, rows)["verified_base_files"] == 2


def test_nonbase_runtime_additions_are_reported_for_the_aggregate_gate_not_accepted(
    verifier, installed
):
    root, rows = installed
    (root / "usr/local/bin/unattributed-helper").write_bytes(b"not part of the base")
    result = verifier.installed_files(root, rows)
    assert result["additional_paths"] == ["usr/local/bin/unattributed-helper"]
    assert result["full_runtime_source_acceptance"] is False


def test_extra_directory_symlinks_are_reported_even_when_their_target_is_a_directory(
    verifier, installed
):
    root, rows = installed
    (root / "usr/local/other-namespace").symlink_to("bin", target_is_directory=True)
    assert verifier.installed_files(root, rows)["additional_paths"] == [
        "usr/local/other-namespace"
    ]


def test_empty_runtime_directory_additions_are_explicit_not_silently_excluded(
    verifier, installed
):
    root, rows = installed
    (root / "usr/local/unattributed-directory").mkdir()
    result = verifier.installed_files(root, rows)
    assert "usr/local/unattributed-directory" in result["additional_directories"]


# --- Bead f88y3.6: the one accepted base deviation is pip's removal. ---

SITE = "usr/local/lib/python3.12/site-packages/"
BUNDLED = "usr/local/lib/python3.12/ensurepip/_bundled/"


def _row(root, path):
    stat = path.lstat()
    row = {
        "path": path.relative_to(root).as_posix(),
        "mode": stat.st_mode & 0o7777,
        "uid": stat.st_uid,
        "gid": stat.st_gid,
    }
    if path.is_symlink():
        row.update(type="symlink", linkname=path.readlink().as_posix())
    elif path.is_dir():
        row["type"] = "directory"
    else:
        row.update(
            type="file",
            size=stat.st_size,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    return row


def _write(root, relative, data, mode=0o644):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)
    return path


@pytest.fixture
def pip_removed(verifier, installed, monkeypatch):
    """A base whose bundled pip was removed exactly as the image recipe does.

    The base rows hold a miniature pip 25.0.1 (symlinked ``pip`` launcher,
    versioned scripts, package, dist-info and the ensurepip seed wheel) next
    to non-pip neighbours that must stay. The installed tree lacks only pip.
    """
    root, rows = installed
    files = [
        _write(root, "usr/local/bin/pip3", b"#!/usr/local/bin/python3.12\n", 0o755),
        _write(root, "usr/local/bin/pip3.12", b"#!/usr/local/bin/python3.12\n", 0o755),
        _write(root, SITE + "pip/__init__.py", b"__version__ = '25.0.1'\n"),
        _write(root, SITE + "pip/_vendor/vendor.txt", b"setuptools==70.3.0\n"),
        _write(root, SITE + "pip-25.0.1.dist-info/RECORD", b"record\n"),
        _write(root, BUNDLED + "pip-25.0.1-py3-none-any.whl", b"seed wheel"),
    ]
    neighbours = [
        _write(root, SITE + "README.txt", b"site-packages readme\n"),
        _write(root, "usr/local/lib/python3.12/ensurepip/__init__.py", b"ensurepip\n"),
    ]
    launcher = root / "usr/local/bin/pip"
    launcher.symlink_to("pip3")
    pip_dirs = [
        root / SITE / "pip",
        root / SITE / "pip/_vendor",
        root / SITE / "pip-25.0.1.dist-info",
    ]
    kept_dirs = [root / SITE.rstrip("/"), root / BUNDLED.rstrip("/")]
    for path in pip_dirs + kept_dirs:
        path.chmod(0o755)
    base = rows + [
        _row(root, path) for path in [launcher, *files, *neighbours, *pip_dirs, *kept_dirs]
    ]
    removed = [row for row in base if verifier.pip_removal(row["path"])]
    monkeypatch.setattr(verifier, "PIP_REMOVED_COUNT", len(removed))
    monkeypatch.setattr(verifier, "PIP_REMOVED_SHA256", verifier.rows_sha256(removed))
    for path in [launcher, *files]:
        path.unlink()
    for path in reversed(pip_dirs):
        path.rmdir()
    return root, base, len(removed)


def test_exact_pip_removal_is_the_one_accepted_deviation(verifier, pip_removed):
    root, base, removed = pip_removed
    assert removed == 10  # 6 files, 3 directories, the launcher symlink.
    result = verifier.installed_files(root, base, pip_removed=True)
    # python3.12, its link and the two non-pip neighbours remain verified.
    assert result["verified_base_files"] == 4
    assert result["removed_pip_entries"] == removed
    assert result["additional_paths"] == []


def test_pip_removal_is_rejected_unless_explicitly_requested(verifier, pip_removed):
    root, base, _removed = pip_removed
    with pytest.raises(verifier.InputError, match="missing original Python base file"):
        verifier.installed_files(root, base)


@pytest.mark.parametrize(
    "leftover",
    [
        "usr/local/bin/pip3",
        SITE + "pip/_vendor/vendor.txt",
        SITE + "pip-25.0.1.dist-info/RECORD",
        BUNDLED + "pip-25.0.1-py3-none-any.whl",
    ],
)
def test_partial_pip_removal_fails(verifier, pip_removed, leftover):
    root, base, _removed = pip_removed
    _write(root, leftover, b"left behind")
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


def test_an_empty_leftover_pip_directory_fails(verifier, pip_removed):
    root, base, _removed = pip_removed
    (root / SITE / "pip").mkdir()
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


@pytest.mark.parametrize(
    "extra",
    [
        SITE + "pip-26.3.dist-info/METADATA",
        SITE + "pip/__pycache__/__init__.cpython-312.pyc",
        BUNDLED + "pip-26.3-py3-none-any.whl",
    ],
)
def test_a_replacement_pip_is_not_an_accepted_removal(verifier, pip_removed, extra):
    root, base, _removed = pip_removed
    _write(root, extra, b"another pip")
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


@pytest.mark.parametrize(
    "shape",
    [
        SITE + "pip.py",
        SITE + "pip.pth",
        SITE + "PIP/__init__.py",
        SITE + "pip-25.0.1.egg-info/PKG-INFO",
        "usr/local/lib/python3.12/pip/__init__.py",
        "usr/local/lib/python3.12/pip.pyc",
        "usr/local/bin/pip3.13",
        "usr/local/bin/Pip",
        "opt/venv/lib/python3.12/site-packages/pip/__init__.py",
        "opt/venv/lib/python3.12/site-packages/pip.py",
        "opt/venv/lib/python3.12/site-packages/pip-25.0.1.dist-info/RECORD",
        "opt/venv/bin/pip",
        BUNDLED + "PIP-26.3-py3-none-any.whl",
    ],
)
def test_a_relocated_or_renamed_pip_is_not_an_accepted_removal(
    verifier, pip_removed, shape
):
    """Security review S1: any importable or launchable pip must fail, not
    merely be reported as an additional path."""
    root, base, _removed = pip_removed
    _write(root, shape, b"pip by another name")
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


def test_a_symlinked_pip_scan_location_fails(verifier, pip_removed, tmp_path):
    root, base, _removed = pip_removed
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "opt/venv/lib/python3.12").mkdir(parents=True)
    (root / "opt/venv/lib/python3.12/site-packages").symlink_to(
        elsewhere, target_is_directory=True
    )
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


def test_non_pip_names_beside_the_scan_locations_are_not_pip(verifier, pip_removed):
    root, base, _removed = pip_removed
    for path in [
        "usr/local/lib/python3.12/pipes.py",
        SITE + "pip_tools/__init__.py",
        SITE + "pipx/__init__.py",
        "opt/venv/lib/python3.12/site-packages/uvicorn/__init__.py",
        "opt/venv/bin/uvicorn",
    ]:
        _write(root, path, b"not pip")
    result = verifier.installed_files(root, base, pip_removed=True)
    assert SITE + "pip_tools/__init__.py" in result["additional_paths"]


@pytest.mark.parametrize(
    "mutation", ["missing", "changed", "mode", "link", "neighbour", "ensurepip"]
)
def test_non_pip_base_mutations_still_fail_alongside_pip_removal(
    verifier, pip_removed, mutation
):
    root, base, _removed = pip_removed
    file = root / "usr/local/bin/python3.12"
    if mutation == "missing":
        file.unlink()
    elif mutation == "changed":
        file.write_bytes(b"Exact base fixture ELF bytes")
    elif mutation == "mode":
        file.chmod(0o777)
    elif mutation == "link":
        file.with_name("python").unlink()
        file.with_name("python").symlink_to("/operator/python")
    elif mutation == "neighbour":
        (root / SITE / "README.txt").unlink()
    else:
        (root / "usr/local/lib/python3.12/ensurepip/__init__.py").write_bytes(b"other\n")
    with pytest.raises(verifier.InputError):
        verifier.installed_files(root, base, pip_removed=True)


def test_the_removed_set_must_be_the_pinned_original_pip(
    verifier, pip_removed, monkeypatch
):
    root, base, removed = pip_removed
    changed = [dict(row) for row in base]
    for row in changed:
        if row["path"] == "usr/local/bin/pip3":
            row["sha256"] = "0" * 64
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, changed, pip_removed=True)
    monkeypatch.setattr(verifier, "PIP_REMOVED_COUNT", removed + 1)
    with pytest.raises(verifier.InputError, match="pip"):
        verifier.installed_files(root, base, pip_removed=True)


def test_pip_removal_namespace_is_exactly_pip_its_launchers_and_seed_wheel(verifier):
    for path in [
        "usr/local/bin/pip",
        "usr/local/bin/pip3",
        "usr/local/bin/pip3.12",
        SITE + "pip",
        SITE + "pip/_internal/cli/main.py",
        SITE + "pip-25.0.1.dist-info",
        SITE + "pip-26.3.dist-info/RECORD",
        BUNDLED + "pip-25.0.1-py3-none-any.whl",
    ]:
        assert verifier.pip_removal(path), path
    for path in [
        "usr/local/bin/pipx",
        "usr/local/bin/pip3.11",
        "usr/local/bin/python3.12",
        SITE,
        SITE + "pipx",
        SITE + "pip_tools/__init__.py",
        SITE + "README.txt",
        BUNDLED.rstrip("/"),
        BUNDLED + "setuptools-80.0.0-py3-none-any.whl",
        "usr/local/lib/python3.12/ensurepip/__init__.py",
        "usr/local/lib/python3.12/pipes.py",
        "opt/venv/lib/python3.12/site-packages/pip/__init__.py",
    ]:
        assert not verifier.pip_removal(path), path


def test_pinned_removal_is_pip_25_0_1_and_its_seed_wheel_only(verifier):
    # 442 files, 103 directories and the bin/pip symlink of the pinned base's
    # pip 25.0.1, identical on both architectures, plus the ensurepip wheel.
    assert verifier.PIP_REMOVED_COUNT == 547
    assert verifier.PIP_REMOVED_SHA256 == (
        "ec10edfd0b774ce7183dd28747093b912eed6b55f07f1d96959ef3bca1857cb6"
    )


def test_an_arbitrary_source_archive_cannot_replace_the_pinned_release(
    verifier, tmp_path
):
    path = tmp_path / "Python.tar.xz"
    path.write_bytes(b"wrong source")
    with pytest.raises(verifier.InputError):
        verifier.source_members(path)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing-signature",
        "changed-signature",
        "missing-public-key",
        "changed-public-key",
    ],
)
def test_release_signature_evidence_cannot_be_substituted(verifier, recorded, mutation):
    name = (
        "source/Python-3.12.16.tar.xz.asc"
        if mutation.endswith("signature")
        else "source/python-release-manager.asc"
    )
    path = recorded / name
    if mutation.startswith("missing"):
        path.unlink()
    else:
        path.write_bytes(b"substituted release evidence")
    with pytest.raises(verifier.InputError):
        verifier.signature_evidence(recorded, set())


def test_entire_original_public_signature_evidence_is_retained(verifier, recorded):
    used = set()
    verifier.signature_evidence(recorded, used)
    assert used == {
        "source/Python-3.12.16.tar.xz.asc",
        "source/python-release-manager.asc",
    }
