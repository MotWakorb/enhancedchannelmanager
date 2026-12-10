"""The Alpine gosu path keeps the reviewed gosu source; Go is the fixed patch."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "build_alpine_gosu", ROOT / "scripts/build_alpine_gosu.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_alpine_descriptor_retains_the_existing_gosu_source_and_modules(builder):
    recipe = builder.load_recipe(ROOT / "docker/alpine-native/gosu.json")
    old = json.loads((ROOT / "docker/native/manifest.json").read_text())
    # Same gosu commit, archive and modules as the reviewed historical recipe.
    # Only the Go toolchain moved (patch release, CVE-2026-97054).
    assert {k: v for k, v in recipe["gosu"].items() if k != "go_version"} == {
        k: v for k, v in old["gosu"].items() if k != "go_version"
    }


# enhancedchannelmanager-udo2d: CVE-2026-97054 / GO-2026-6859 (net/http
# MaxBytesReader header race) is fixed in Go 1.26.11, so gosu left 1.26.10.
# enhancedchannelmanager-zazmk.5: Go 1.26.12 (2026-12-08) fixes the mime,
# mime/multipart and net/http advisories CVE-2026-97044, -97047, -97048,
# -97049 and -97053 that Trivy reports on go1.26.11, so the static gosu
# binary's embedded stdlib must come from 1.26.12. CVE-2026-97050
# (encoding/json) is fixed only on the 1.27 line (1.27.5) and stays open.
# Source pin is go.dev/dl's published sha256/size for go1.26.12.src.tar.gz
# (Alpine v3.24 go-1.26.12-r0 APKBUILD carries the matching sha512); the
# builder is the official golang:1.26.12-alpine3.24 multi-arch index.
FIXED_GO = "1.26.12"
FIXED_GO_SOURCE = {
    "url": "https://go.dev/dl/go1.26.12.src.tar.gz",
    "sha256": "7ba849c2d7d0c485c79be44670a3693106e6c16adb373d8d50f92f5bd1003c01",
    "size": 34253464,
}
FIXED_BUILDER = (
    "golang:1.26.12-alpine3.24@sha256:"
    "f473c015711368d851c672cbbffac9492ca04923772cac4ca142e41a1c18f183"
)


def test_alpine_gosu_is_built_with_the_go_release_that_fixes_the_stdlib_cves(builder):
    recipe = builder.load_recipe(ROOT / "docker/alpine-native/gosu.json")
    assert recipe["gosu"]["go_version"] == FIXED_GO
    assert recipe["go_source"] == FIXED_GO_SOURCE
    assert recipe["builder_image"] == FIXED_BUILDER
    dockerfile = (ROOT / "docker/alpine-native/Dockerfile.gosu").read_text()
    assert dockerfile.splitlines()[0] == f"FROM {FIXED_BUILDER} AS gosu-builder"
    assert f"FROM {FIXED_BUILDER} AS gosu-builder" in (ROOT / "Dockerfile").read_text()
    assert "1.26.10" not in dockerfile and "1.26.11" not in dockerfile


@pytest.mark.parametrize(
    "version",
    [
        "go version go1.26.10 linux/amd64",
        "go version go1.26.9 linux/amd64",
        "go version go1.26.11 linux/amd64",
        "go version go1.27.2 linux/amd64",
        "go version go1.26.12 linux/arm64",
    ],
)
def test_alpine_gosu_compiler_must_be_the_recipe_go_release(builder, version):
    recipe = builder.load_recipe(ROOT / "docker/alpine-native/gosu.json")
    with pytest.raises(builder.BuildError, match="Go compiler version"):
        builder.validate_go_version(
            version, "amd64", go_version=recipe["gosu"]["go_version"]
        )
    builder.validate_go_version(
        f"go version go{FIXED_GO} linux/amd64",
        "amd64",
        go_version=recipe["gosu"]["go_version"],
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("builder_image", "golang:1.26.11-alpine3.24@sha256:" + "0" * 64),
        ("go_source", {**FIXED_GO_SOURCE, "url": "https://go.dev/dl/go1.26.11.src.tar.gz"}),
    ],
)
def test_incoherent_go_toolchain_and_source_are_refused(builder, field, value):
    recipe = json.loads((ROOT / "docker/alpine-native/gosu.json").read_text())
    recipe[field] = value
    with pytest.raises(builder.BuildError, match="Go toolchain/source"):
        builder.validate_go_coherence(recipe)
    builder.validate_go_coherence(
        builder.load_recipe(ROOT / "docker/alpine-native/gosu.json")
    )


@pytest.mark.parametrize("key", ["builder_image", "gosu", "go_source"])
def test_changed_owned_go_source_or_compiler_is_not_an_operator_override(
    builder, tmp_path, key
):
    recipe = json.loads((ROOT / "docker/alpine-native/gosu.json").read_text())
    recipe[key] = "unreviewed"
    p = tmp_path / "gosu.json"
    p.write_text(json.dumps(recipe))
    with pytest.raises(builder.BuildError, match="recipe identity"):
        builder.load_recipe(p)
