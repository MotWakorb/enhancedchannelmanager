"""Replay the real source-to-lock transition without executing patch or Cargo."""

import base64
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def inputs(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "alpine_rust_source_inputs", ROOT / "scripts/alpine_rust_source_inputs.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def recorded():
    fixture = json.loads(
        gzip.decompress(
            (
                ROOT / "backend/tests/fixtures/alpine/rust-original-lock-patch.json.gz"
            ).read_bytes()
        )
    )
    files = {name: base64.b64decode(data) for name, data in fixture["files"].items()}
    assert all(
        hashlib.sha256(data).hexdigest() == fixture["sha256"][name]
        for name, data in files.items()
    )
    return files


def test_real_original_rav1e_lock_is_the_reviewed_lock_without_a_patch(
    inputs, recorded
):
    original = recorded["rav1e-original-Cargo.lock"]
    result = inputs.derive_lock("rav1e", original, None)
    assert hashlib.sha256(result).hexdigest() == inputs.LOCKS["rav1e"]
    assert result == original


def test_retired_glycin_locks_are_no_longer_reviewed(inputs, recorded):
    """Bead zazmk.3: glycin was in the image only because the owned librsvg
    pulled gdk-pixbuf (and so libglycin and glycin-svg) in. With librsvg gone,
    rav1e is the only reviewed Rust origin, built with Rust 1.95.0."""
    assert set(inputs.LOCKS) == {"rav1e"}
    assert set(inputs.COMPILERS) == {"1.95.0"}
    assert not hasattr(inputs, "NIX_PATCH_SHA256")
    assert not hasattr(inputs, "GLYCIN_ORIGINAL_LOCK_SHA256")
    for origin in ["glycin", "libglycin"]:
        with pytest.raises(inputs.InputError):
            inputs.derive_lock(
                origin,
                recorded["glycin-original-Cargo.lock"],
                recorded["bump-nix.patch"],
            )


@pytest.mark.parametrize(
    "mutation", ["source", "unneeded-patch", "retired-origin", "other-origin"]
)
def test_lock_replay_never_ignores_changed_source_or_an_unreviewed_patch(
    inputs, recorded, mutation
):
    original = recorded["rav1e-original-Cargo.lock"]
    patch = None
    origin = "rav1e"
    if mutation == "source":
        original += b"\n"
    elif mutation == "unneeded-patch":
        patch = recorded["bump-nix.patch"]
    elif mutation == "retired-origin":
        origin = "glycin"
    else:
        origin = "other"
    with pytest.raises(inputs.InputError):
        inputs.derive_lock(origin, original, patch)
