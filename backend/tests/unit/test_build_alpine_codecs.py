"""Shared stable-Alpine builder helpers; the owned codec build is retired.

Bead enhancedchannelmanager-fvbx4 moved FFmpeg to Alpine's ``ffmpeg`` package,
so ECM no longer builds Codec2, TwoLAME or Shine. ``build_alpine_codecs.py``
keeps only the platform/location/patch helpers that the remaining owned
builder (resdet) and the packager import; the owned gosu builder is gone
(bead enhancedchannelmanager-zazmk.2).
"""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ASSETS = ROOT / "docker/alpine-native"


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "build_alpine_codecs", ROOT / "scripts/build_alpine_codecs.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_owned_codec2_twolame_shine_build_is_retired(builder):
    for name in ["build", "load_recipe", "main", "parser", "RECIPE_SHA256"]:
        assert not hasattr(builder, name), name
    for relative in [
        "codecs.json",
        "codec-smoke.c",
        "codec2-exports.txt",
        "codec2_numeric.c",
        "Dockerfile.codecs",
        "patches/codec2-1.2.0-install-binaries.patch",
        "patches/codec2-initialize-quantizer-error.patch",
        "patches/codec2-portable-numeric.patch",
        "patches/libshine-gcc15-fixes.patch",
    ]:
        assert not (ASSETS / relative).exists(), relative


@pytest.mark.parametrize(
    "release,machine,arch",
    [("3.24.4", "x86_64", "amd64"), ("3.24.4", "aarch64", "arm64")],
)
def test_matching_stable_alpine_platform(builder, release, machine, arch):
    builder.validate_platform(release, machine, arch)


@pytest.mark.parametrize(
    "release,machine,arch",
    [
        ("3.25.0", "x86_64", "amd64"),
        ("3.24.0_alpha1", "x86_64", "amd64"),
        ("3.24.4", "x86_64", "arm64"),
        ("3.24.4", "aarch64", "amd64"),
        ("20261105", "x86_64", "amd64"),
        ("3.24.4", "x86_64", "ppc64le"),
    ],
)
def test_wrong_release_or_target_cannot_build(builder, release, machine, arch):
    with pytest.raises(builder.BuildError, match="platform"):
        builder.validate_platform(release, machine, arch)


@pytest.mark.parametrize("arrangement", ["same", "nested", "exists", "symlink"])
def test_locations_are_new_disjoint_and_not_symlinks(builder, tmp_path, arrangement):
    work, output = tmp_path / "work", tmp_path / "output"
    if arrangement == "same":
        output = work
    elif arrangement == "nested":
        output = work / "output"
    elif arrangement == "exists":
        output.mkdir()
        (output / "user-work").write_text("preserve")
    else:
        output.symlink_to(tmp_path / "absent")
    with pytest.raises(builder.BuildError, match="locations"):
        builder.create_locations(work, output)
    if arrangement == "exists":
        assert (output / "user-work").read_text() == "preserve"
    assert not work.exists()


def _patch_record(tmp_path):
    patch = tmp_path / "change.patch"
    patch.write_text("retained patch input")
    return {
        "file": patch.name,
        "sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
        "witnesses": [
            {
                "path": "member.c",
                "before_sha256": hashlib.sha256(b"before").hexdigest(),
                "after_sha256": hashlib.sha256(b"approved after").hexdigest(),
            }
        ],
    }


def test_missing_patch_preimage_cannot_invoke_patch(builder, tmp_path, monkeypatch):
    record = _patch_record(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(
        builder, "run", lambda *a, **kw: pytest.fail("patch ran without witnesses")
    )
    with pytest.raises(builder.BuildError, match="preimage"):
        builder.apply_patch(record, tmp_path, source, {})


def test_tampered_patch_bytes_fail_before_patch_runs(builder, tmp_path, monkeypatch):
    record = _patch_record(tmp_path)
    (tmp_path / record["file"]).write_text("changed patch input")
    monkeypatch.setattr(
        builder, "run", lambda *a, **kw: pytest.fail("patch ran with changed bytes")
    )
    with pytest.raises(builder.BuildError, match="checksum"):
        builder.apply_patch(record, tmp_path, tmp_path, {})


def test_patch_must_produce_the_exact_bound_postimage(builder, tmp_path, monkeypatch):
    record = _patch_record(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    member = source / "member.c"
    member.write_bytes(b"before")

    def wrong_patch(*args, **kwargs):
        member.write_bytes(b"unapproved after")
        return "patch command exited successfully"

    monkeypatch.setattr(builder, "run", wrong_patch)
    with pytest.raises(builder.BuildError, match="postimage"):
        builder.apply_patch(record, tmp_path, source, {})
