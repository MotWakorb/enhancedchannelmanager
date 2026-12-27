"""Alpine retains the original resdet recipe and source, not a new reader set."""

import importlib.util
import os
import shutil
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "build_alpine_resdet", ROOT / "scripts/build_alpine_resdet.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_source_input_is_the_original_manifest_pinned_commit(builder):
    source = builder.source_input(ROOT / "sbom/native-dependencies.json")
    assert (
        source["sha256"]
        == "7c818aae4131b1fb4b36c20d3d8e4009e6ace209468ed8272747e5a42657be3d"
    )
    assert source["url"].endswith("/89d078b932eeb259d8e78d07d875af2623734cf4")
    assert source["size"] == 6685870


def test_changed_resdet_manifest_is_not_an_accepted_recipe_override(builder, tmp_path):
    path = tmp_path / "recipe.json"
    path.write_text("{}")
    with pytest.raises(builder.BuildError, match="recipe identity"):
        builder.source_input(path)


def _collect_under_umask(builder, tmp_path: Path, umask: int) -> Path:
    """Collect resdet evidence as a checkout and build made under ``umask``.

    Docker COPY keeps the checkout's modes, so under umask 002 the retained
    recipe scripts arrive group-writable (bead enhancedchannelmanager-wmdcl).
    """
    previous = os.umask(umask)
    try:
        base = tmp_path / f"umask-{umask:03o}"
        scripts = base / "checkout"
        scripts.mkdir(parents=True)
        for name, executable in [
            ("build_alpine_resdet.py", True),
            ("build_resdet.py", True),
            ("generate_sbom.py", False),
        ]:
            target = scripts / name
            shutil.copyfile(ROOT / "scripts" / name, target)
            target.chmod((0o777 if executable else 0o666) & ~umask)
        manifest = base / "native-dependencies.json"
        shutil.copyfile(ROOT / "sbom/native-dependencies.json", manifest)
        work = base / "work"
        (work / "product/licenses/kissfft").mkdir(parents=True)
        (work / "product/resdet").write_bytes(b"resdet executable bytes")
        (work / "product/resdet").chmod(0o777 & ~umask)
        (work / "product/licenses/COPYING").write_bytes(b"resdet notice")
        (work / "product/licenses/kissfft/COPYING").write_bytes(b"kiss notice")
        (work / "build").mkdir()
        (work / "build/resdet.tar.gz").write_bytes(b"opaque source archive")
        output = base / "output"
        output.mkdir()
        builder.collect_outputs(manifest, work, output, scripts)
        return output
    finally:
        os.umask(previous)


def test_resdet_evidence_is_identical_under_group_writable_and_default_umask(
    builder, tmp_path
):
    """The receipt's recorded modes, hence its bytes and the owned APK version,
    never depend on the builder's umask (bead enhancedchannelmanager-wmdcl)."""
    loose = _collect_under_umask(builder, tmp_path, 0o002)
    strict = _collect_under_umask(builder, tmp_path, 0o022)
    for name in ["root", "sources"]:
        loose_rows = builder.owned_artifacts(loose / name)
        assert loose_rows == builder.owned_artifacts(strict / name)
        assert {row["mode"] for row in loose_rows} <= {0o644, 0o755}
        modes = {
            path.relative_to(loose).as_posix(): stat.S_IMODE(path.lstat().st_mode)
            for path in [loose / name, *(loose / name).rglob("*")]
        }
        assert modes == {
            path.relative_to(strict).as_posix(): stat.S_IMODE(path.lstat().st_mode)
            for path in [strict / name, *(strict / name).rglob("*")]
        }
    rows = {row["path"]: row["mode"] for row in builder.owned_artifacts(loose / "root")}
    assert rows["usr/local/bin/resdet"] == 0o755
    sources = {
        row["path"]: row["mode"] for row in builder.owned_artifacts(loose / "sources")
    }
    assert sources["build_resdet.py"] == 0o755
    assert sources["generate_sbom.py"] == 0o644
    assert sources["native-dependencies.json"] == 0o644
