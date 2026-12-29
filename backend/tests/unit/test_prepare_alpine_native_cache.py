"""CI source cache is a location, never a source/flag/security override."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def prepare(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "prepare_alpine_native_cache", ROOT / "scripts/prepare_alpine_native_cache.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cache_plan_covers_only_the_original_resdet(prepare):
    """The owned librsvg (bead zazmk.3) and libxml2 (m8m42) are not fetched."""
    plan = prepare.inputs()
    assert plan == [prepare.resdet_input(ROOT / "sbom/native-dependencies.json")]
    assert all(p["url"].startswith("https://") for p in plan)
    for word in ["libxml2", "librsvg", "rsvg"]:
        assert not any(word in p["url"] for p in plan), word
    # The librsvg 2.63.4 archive.
    assert "31f07d9350dad3f8964fd613c31309ac160fdef13dfac59df6fd082de78d6e8f" not in {
        p["sha256"] for p in plan
    }
    assert not hasattr(prepare, "security_recipe")


def test_cache_plan_no_longer_fetches_the_retired_owned_ffmpeg_chain(prepare):
    """Bead fvbx4: FFmpeg, its codecs and JPEG XL come from Alpine packages."""
    plan = prepare.inputs()
    retired = {
        # FFmpeg 8.1.3 archive and detached signature.
        "7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3",
        "5f2880c7fea01f8694d30cb9d06362f77241ee67ce5926b157a226b18f08a538",
    }
    assert not retired & {p["sha256"] for p in plan}
    for word in ["ffmpeg", "codec2", "twolame", "shine", "libjxl"]:
        assert not any(word in p["url"].lower() for p in plan), word
    for name in ["ffmpeg_recipe", "codecs_recipe", "jxl_recipe"]:
        assert not hasattr(prepare, name), name


def test_preparation_never_overwrites_existing_operator_or_evidence_files(
    prepare, tmp_path, monkeypatch
):
    output = tmp_path / "cache"
    output.mkdir()
    (output / "preserve").write_text("existing")
    monkeypatch.setattr(
        prepare,
        "fetch_input",
        lambda *a: pytest.fail("fetched before location validation"),
    )
    with pytest.raises(prepare.BuildError, match="fresh"):
        prepare.prepare(output)
    assert (output / "preserve").read_text() == "existing"
