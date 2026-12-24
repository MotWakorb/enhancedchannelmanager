"""The Alpine image must build from a checkout without external named contexts."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def composition():
    spec = importlib.util.spec_from_file_location(
        "compose_alpine_dockerfile", ROOT / "scripts/compose_alpine_dockerfile.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_standalone_recipe_is_exact_component_composition(composition):
    assert (ROOT / composition.OUTPUT).read_text() == composition.render(ROOT)


def test_standard_dockerfile_uses_the_self_contained_alpine_graph(composition):
    assert (ROOT / "Dockerfile").read_text() == composition.render(ROOT)


def test_all_component_contexts_are_internal_previous_stages(composition):
    text = composition.render(ROOT)
    completed = set()
    for line in text.splitlines():
        if line.startswith("FROM "):
            base, alias = line.split()[1::2]
            assert base in completed or "@sha256:" in base or base == "scratch"
            assert alias not in completed
            completed.add(alias)
        for source in re.findall(r"(?:--from=|,from=)([a-z0-9-]+)", line):
            assert source in completed, f"unresolved external context: {source}"
    assert {
        "resdet-cache",
        "proof-wheels",
        "gnu-sources",
        "native-packages",
        "application-candidate",
    } <= completed


def test_original_builder_recipes_and_checks_are_not_reimplemented(composition):
    text = composition.render(ROOT)
    for relative in composition.COMPONENTS:
        assert (ROOT / relative).read_text().strip() in text
    assert "verify_alpine_ffmpeg.py" in text
    assert "--allow-untrusted" not in text
    assert "zypper" not in text and "tumbleweed" not in text


def test_source_acquisition_is_separate_from_networkless_builds(composition):
    text = composition.render(ROOT)
    for script in (
        "prepare_alpine_native_cache.py",
        "prepare_musllinux_wheels.py",
        "prepare_musllinux_gnu_sources.py",
    ):
        assert script in text
    candidate = (ROOT / "docker/alpine-native/Dockerfile.candidate").read_text()
    assert candidate in text
    assert text.endswith("COPY Dockerfile /usr/share/ecm/sources/trust/Dockerfile\n")
    assert "--require-hashes" in text and "--network=none" in text


def test_production_contract_rejects_historical_suse_fallback(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from generate_sbom import SbomError, validate_native_runtime_docker_contract

    with pytest.raises(SbomError, match="exact reviewed Alpine recipe"):
        validate_native_runtime_docker_contract(
            (ROOT / "docker/native/Dockerfile.suse").read_text(), "historical fixture"
        )


def test_source_sbom_includes_all_owned_alpine_provider_identities(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from generate_sbom import _alpine_runtime_native_inputs

    sources = {}
    packages = _alpine_runtime_native_inputs(ROOT, sources)
    # The owned librsvg (bead zazmk.3), BusyBox (bead zazmk.1) and gosu (bead
    # zazmk.2) builds are removed; BusyBox's and su-exec's source identities
    # are the external APK source delivery. resdet's comes from
    # sbom/native-dependencies.json, not from this owned-provider projection.
    assert packages == []
    assert not any("gosu" in path for path in sources)
    assert not any(path.startswith("docker/alpine-busybox/") for path in sources)
    assert "docker/alpine-native/Dockerfile.inputs" in sources
    assert "scripts/compose_alpine_dockerfile.py" in sources
    # libxml2 is Alpine's packaged library (bead m8m42): its source identity is
    # the external APK source delivery, never an owned generic SBOM row.
    assert "libxml2" not in {p["name"] for p in packages}
    # FFmpeg and the libraries only it needed are Alpine packages (bead fvbx4):
    # their source identity is the external APK source delivery, never an
    # owned generic SBOM row, and the retired recipes are not build inputs.
    assert not {"ffmpeg", "codec2", "twolame", "shine", "libjxl", "speex"} & {
        p["id"] for p in packages
    }
    assert not any(path.startswith("docker/native/") for path in sources)


RETIRED_STAGES = {
    "owned-cache",
    "jxl-cache",
    "ffmpeg-cache",
    "codec-builder",
    "codec-evidence",
    "jxl-builder",
    "jxl-evidence",
    "ffmpeg-builder",
    "ffmpeg-evidence",
}


def test_owned_ffmpeg_codec_and_jxl_builders_are_gone(composition):
    text = composition.render(ROOT)
    aliases = {
        line.split()[3] for line in text.splitlines() if line.startswith("FROM ")
    }
    assert not RETIRED_STAGES & aliases
    for retired in [
        "build_alpine_ffmpeg.py",
        "build_alpine_jxl.py",
        "ffmpeg.json",
        "libjxl.json",
        "codecs.json",
        "--codecs-dir",
        "--jxl-dir",
        "--ffmpeg-dir",
        "docker/native/",
        "/usr/local/bin/ffmpeg",
    ]:
        assert retired not in text, retired
    for relative in [
        "docker/alpine-native/Dockerfile.codecs",
        "docker/alpine-native/Dockerfile.libjxl",
        "docker/alpine-native/Dockerfile.ffmpeg",
    ]:
        assert relative not in composition.COMPONENTS
        assert not (ROOT / relative).exists()


def _stage(text, alias):
    return text.split(" AS " + alias + "\n", 1)[1].split("\nFROM ", 1)[0]


def test_runtime_and_installation_proof_install_alpines_signed_ffmpeg_package(
    composition,
):
    """FFmpeg comes from the signed stable feed, at or above the fixed 8.1.4-r0."""
    text = composition.render(ROOT)
    requirement = "'ffmpeg>=8.1.4-r0'"
    for alias in ["runtime-base", "installation-proof"]:
        stage = _stage(text, alias)
        assert stage.count(requirement) == 1, alias
        install = next(
            line for line in stage.splitlines() if requirement in line
        )
        assert "apk add --no-cache" in install and "--allow-untrusted" not in install
        # The stable-feed policy runs before the package is fetched.
        assert stage.index("alpine_repository_policy.py") < stage.index(requirement)
    assert "--network=none" not in next(
        line for line in _stage(text, "runtime-base").splitlines() if requirement in line
    )


RETIRED_SECURITY_STAGES = {"security-cache", "security-builder", "security-evidence"}
RETIRED_SECURITY_FILES = [
    "docker/alpine-native/Dockerfile.security-libraries",
    "docker/alpine-native/security-libraries.json",
    "docker/alpine-native/security-smoke.c",
    "docker/alpine-native/retained/librsvg-upstream-equivalence.json",
    "docker/alpine-native/retained/librsvg-vendor-origin.json",
    # The 352-crate vendored librsvg dependency archive.
    "docker/alpine-native/retained/d5fd9570af2fa9c586f2f34bd4163ee3a3869a5942be70897bfb4aa8270cfc50",
    "scripts/build_alpine_security_libraries.py",
]


def test_owned_librsvg_security_builder_is_gone(composition):
    """Bead zazmk.3: nothing in the image needs librsvg after the FFmpeg move.

    The owned security component (last carrying only librsvg) is removed with
    its builder, recipe, vendored crates and stages. Neither an owned build nor
    Alpine's librsvg may come back without a reviewed decision.
    """
    text = composition.render(ROOT)
    aliases = {
        line.split()[3] for line in text.splitlines() if line.startswith("FROM ")
    }
    assert not RETIRED_SECURITY_STAGES & aliases
    for retired in [
        "build_alpine_security_libraries.py",
        "security-libraries.json",
        "--security-dir",
        "/proof/components/security",
        "rsvg",
        "pango-dev",
        "gdk-pixbuf-dev",
        "cairo-dev",
    ]:
        assert retired not in text, retired
    for relative in RETIRED_SECURITY_FILES:
        assert relative not in composition.COMPONENTS
        assert not (ROOT / relative).exists(), relative
    assert not (ROOT / "docker/alpine-native/patches/security").exists()
    workflow = (ROOT / ".github/workflows/alpine-native.yml").read_text()
    for retired in [
        "Dockerfile.security-libraries",
        "security-cache",
        "security-evidence",
        "alpine-evidence/security",
    ]:
        assert retired not in workflow, retired


RETIRED_BUSYBOX_STAGES = {
    "busybox-input-preparer",
    "busybox-cache",
    "busybox-builder",
    "busybox-evidence",
    "busybox-packages",
}
RETIRED_BUSYBOX_FILES = [
    "docker/alpine-busybox",
    ".github/workflows/alpine-busybox.yml",
    "scripts/alpine_owned_busybox.py",
    "scripts/alpine_source_patch.py",
    "scripts/build_busybox_provider.py",
    "scripts/busybox_static_sources.py",
    "scripts/install_busybox_provider.py",
    "scripts/prepare_busybox_cache.py",
    "scripts/probe_busybox_runtime.py",
]
BUSYBOX_REQUIREMENT = "'busybox>=1.37.0-r35' busybox-binsh ssl_client"


def test_owned_busybox_builder_is_gone_and_alpines_package_is_installed(composition):
    """Bead zazmk.1: BusyBox is Alpine's signed package, not an owned build.

    The owned 1.37.0 build (44 Alpine patches plus ECM's CVE-2025-60876 and
    numeric-timezone patches) is removed with its stages, sources and scripts.
    The runtime installs busybox, busybox-binsh and ssl_client from the signed
    stable feed at or above 1.37.0-r35, the first Alpine release that fixes
    CVE-2025-60876 (bead yoq8i raised the floor from r32).
    """
    text = composition.render(ROOT)
    aliases = {
        line.split()[3] for line in text.splitlines() if line.startswith("FROM ")
    }
    assert not RETIRED_BUSYBOX_STAGES & aliases
    for retired in [
        "alpine-busybox",
        "busybox_provider",
        "busybox-cache",
        "busybox-packages",
        "busybox-signing-public-key",
        "busybox-source-replay",
        "/usr/share/ecm/sources/busybox",
        "--busybox-packages",
        "probe_busybox_runtime",
    ]:
        assert retired not in text, retired
    for relative in RETIRED_BUSYBOX_FILES:
        assert relative not in composition.COMPONENTS
        assert not (ROOT / relative).exists(), relative
    stage = _stage(text, "runtime-base")
    assert stage.count(BUSYBOX_REQUIREMENT) == 1
    install = next(line for line in stage.splitlines() if BUSYBOX_REQUIREMENT in line)
    assert "apk add --no-cache" in install and "--allow-untrusted" not in install
    assert stage.index("alpine_repository_policy.py") < stage.index(BUSYBOX_REQUIREMENT)
    workflow = (ROOT / ".github/workflows/alpine-native.yml").read_text()
    for retired in ["alpine-busybox", "busybox-packages", "prepare_busybox_cache"]:
        assert retired not in workflow, retired


RETIRED_GOSU_STAGES = {"gosu-builder", "gosu-evidence"}
RETIRED_GOSU_FILES = [
    "docker/alpine-native/Dockerfile.gosu",
    "docker/alpine-native/gosu.json",
    "scripts/build_alpine_gosu.py",
    "backend/tests/unit/test_build_alpine_gosu.py",
]
SU_EXEC_REQUIREMENT = "'su-exec>=0.3-r0'"


def test_owned_gosu_builder_is_gone_and_alpines_su_exec_is_installed(composition):
    """Bead zazmk.2: privileges drop through Alpine's signed su-exec package.

    ECM's owned gosu build is removed with its Go builder image, Go source
    tarball, vendored Go modules, recipe and stages; nothing else in the graph
    needs Go. The runtime installs su-exec from the signed stable feed at or
    above 0.3-r0 and proves the numeric identity drop offline.
    """
    text = composition.render(ROOT)
    aliases = {
        line.split()[3] for line in text.splitlines() if line.startswith("FROM ")
    }
    assert not RETIRED_GOSU_STAGES & aliases
    # The one remaining mention is the build-time proof that no gosu is left.
    assert [line.strip() for line in text.splitlines() if "gosu" in line] == [
        "&& ! command -v gosu"
    ]
    for retired in ["golang", "go.dev/dl", "GOFLAGS", "GOTOOLCHAIN"]:
        assert retired not in text, retired
    for relative in RETIRED_GOSU_FILES:
        assert relative not in composition.COMPONENTS
        assert not (ROOT / relative).exists(), relative
    stage = _stage(text, "runtime-base")
    assert stage.count(SU_EXEC_REQUIREMENT) == 1
    install = next(line for line in stage.splitlines() if SU_EXEC_REQUIREMENT in line)
    assert "apk add --no-cache" in install and "--allow-untrusted" not in install
    assert stage.index("alpine_repository_policy.py") < stage.index(SU_EXEC_REQUIREMENT)
    candidate = _stage(text, "application-candidate")
    check = next(
        block
        for block in candidate.split("\nRUN ")
        if "su-exec 1571:1572" in block
    )
    assert check.startswith("--network=none ")
    for line in (
        'test "$(su-exec 1571:1572 /usr/bin/id -u)" = 1571',
        'test "$(su-exec 1571:1572 /usr/bin/id -g)" = 1572',
        'test "$(su-exec appuser /usr/bin/id -u)" = 1000',
        "! command -v gosu",
    ):
        assert line in check, line
    workflow = (ROOT / ".github/workflows/alpine-native.yml").read_text()
    assert "gosu" not in workflow.lower()
