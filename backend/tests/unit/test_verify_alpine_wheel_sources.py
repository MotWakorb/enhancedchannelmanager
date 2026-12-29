"""Recorded wheel/GNU maps; final live-byte proof is separate actual integration."""

import copy
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INDEX = ROOT / "docker/python-third-party/artifact-index"


@pytest.fixture
def consumer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_wheel_sources", ROOT / "scripts/verify_alpine_wheel_sources.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["amd64", "arm64"])
def maps(request):
    arch = request.param
    return (
        arch,
        json.loads((INDEX / f"musllinux/linux-{arch}.json").read_text()),
        json.loads((INDEX / "musllinux-gnu.json").read_text()),
    )


def test_recorded_native_maps_join_all9_gnu_copies_to6_objects_and2_source_families(
    consumer, maps
):
    arch, inventory, manifest = maps
    result = consumer.gnu_members(inventory, manifest, arch)
    assert len(result) == 9 and len({row["sha256"] for row in result}) == 6
    assert {row["source_family"] for row in result} == set(manifest["source_closures"])
    assert {row["gcc_version"] for row in result} == {"12.4.0", "14.2.0"}
    assert all(
        row["source_status"]
        in {"AUTHENTICATED_PROVIDER_SOURCE", "REPRODUCED_CORRESPONDING_SOURCE"}
        for row in result
    )
    assert len(inventory["distributions"]) == 77


def test_reviewed_pure_python_overlays_are_exactly_the_lock_changes(consumer, maps):
    arch, inventory, manifest = maps
    selected = {row["filename"] for row in inventory["distributions"]}
    overlay = set(consumer.PURE_PYTHON_REPLACEMENTS) | set(consumer.PURE_PYTHON_ADDITIONS)
    assert overlay == selected - set(manifest["wheel_selection"])
    assert {row[0] for row in consumer.PURE_PYTHON_REPLACEMENTS.values()} == {
        "dnspython", "mako", "fastapi", "starlette", "uvicorn"
    }
    assert consumer.PURE_PYTHON_ADDITIONS == {
        "opentelemetry_api-1.46.1-py3-none-any.whl": (
            "opentelemetry-api",
            "1.46.1",
            "d1250d198381c8e55dc42239e073a9c413cd4149281419971ab766f9e8e2e4b5",
        ),
        "pytest_xdist-3.8.0-py3-none-any.whl": (
            "pytest-xdist",
            "3.8.0",
            "202ca578cfeb7370784a8c33d6d05bc6e13b4f25b5053c30a152269fd10f0b88",
        ),
        "execnet-2.1.2-py3-none-any.whl": (
            "execnet",
            "2.1.2",
            "67fba928dd5a544b783f6056f449e5e3931a5c378b128bc18501f7ea79e296ec",
        ),
    }


@pytest.mark.parametrize("package", ["dnspython", "mako", "fastapi", "starlette", "uvicorn"])
@pytest.mark.parametrize(
    "mutation",
    ["changed-hash", "native", "not-pure", "changed-version", "replaced-selection", "unreviewed-pure-wheel"],
)
def test_pure_security_overlay_cannot_rebind_other_or_native_artifacts(consumer, maps, package, mutation):
    arch, inventory, manifest = maps
    updated = next(row for row in inventory["distributions"] if row["name"] == package)
    if mutation == "changed-hash":
        updated["sha256"] = "0" * 64
    elif mutation == "native":
        updated["native_files"] = [{"path": package + "/hidden.so", "sha256": "0" * 64}]
    elif mutation == "not-pure":
        updated["purelib"] = False
    elif mutation == "changed-version":
        updated["version"] = "0"
    elif mutation == "replaced-selection":
        replaced = consumer.PURE_PYTHON_REPLACEMENTS[updated["filename"]][3]
        manifest["wheel_selection"][replaced] = "0" * 64
    else:
        other = next(row for row in inventory["distributions"] if row["name"] == "email-validator")
        other["sha256"] = "0" * 64
    with pytest.raises(consumer.AttributionError):
        consumer.gnu_members(inventory, manifest, arch)


@pytest.mark.parametrize(
    "package,wheel_prefix",
    [
        ("opentelemetry-api", "opentelemetry_api"),
        ("pytest-xdist", "pytest_xdist"),
        ("execnet", "execnet"),
    ],
)
@pytest.mark.parametrize(
    "mutation",
    [
        "changed-hash",
        "native",
        "not-pure",
        "changed-version",
        "changed-tag",
        "renamed-wheel",
        "gnu-selection-names-package",
    ],
)
def test_pure_addition_overlay_is_exact_and_never_shadows_the_gnu_selection(
    consumer, maps, package, wheel_prefix, mutation
):
    arch, inventory, manifest = maps
    added = next(
        row for row in inventory["distributions"] if row["name"] == package
    )
    # The unmutated maps are accepted; each mutation alone must be refused.
    consumer.gnu_members(copy.deepcopy(inventory), copy.deepcopy(manifest), arch)
    if mutation == "changed-hash":
        added["sha256"] = "0" * 64
    elif mutation == "native":
        added["native_files"] = [{"path": wheel_prefix + "/hidden.so", "sha256": "0" * 64}]
    elif mutation == "not-pure":
        added["purelib"] = False
    elif mutation == "changed-version":
        added["version"] = "0"
    elif mutation == "changed-tag":
        added["tags"] = ["cp312-cp312-musllinux_1_2_x86_64"]
    elif mutation == "renamed-wheel":
        added["filename"] = "unreviewed_pkg-1.0-py3-none-any.whl"
    else:
        # A package the GNU selection already names is a replacement, never an
        # addition: it must not slip past the replaced-wheel binding.
        manifest["wheel_selection"][wheel_prefix + "-1.0.0-py3-none-any.whl"] = "0" * 64
    with pytest.raises(consumer.AttributionError):
        consumer.gnu_members(inventory, manifest, arch)


@pytest.mark.parametrize(
    "mutation",
    ["extra-gnu", "missing-gnu", "changed-gnu", "wheel-rebinding", "wrong-arch"],
)
def test_gnu_join_is_complete_not_filename_or_comment_matching(
    consumer, maps, mutation
):
    arch, inventory, manifest = maps
    dist = next(
        row
        for row in inventory["distributions"]
        if any("libgcc_s-" in item["path"] for item in row["native_files"])
    )
    member = next(row for row in dist["native_files"] if "libgcc_s-" in row["path"])
    if mutation == "extra-gnu":
        extra = copy.deepcopy(member)
        extra["path"] = "unknown.libs/libatomic-unknown.so.1"
        dist["native_files"].append(extra)
    elif mutation == "missing-gnu":
        dist["native_files"].remove(member)
    elif mutation == "changed-gnu":
        member["sha256"] = "0" * 64
    elif mutation == "wheel-rebinding":
        dist["sha256"] = "0" * 64
    else:
        inventory["architecture"] = "arm64" if arch == "amd64" else "amd64"
    with pytest.raises(consumer.AttributionError):
        consumer.gnu_members(inventory, manifest, arch)


@pytest.mark.parametrize(
    "mutation",
    ["missing-sources", "changed-inventory", "changed-lock", "inventory-alias"],
)
def test_final_image_gate_cannot_rely_on_builder_receipts_or_unbound_source_trees(
    consumer, maps, tmp_path, mutation
):
    arch, _inventory, _manifest = maps
    target = tmp_path / consumer.INDEX
    (target / "musllinux").mkdir(parents=True)
    for name in ["musllinux-gnu.json", f"musllinux/linux-{arch}.json"]:
        shutil.copyfile(INDEX / name, target / name)
    (tmp_path / "app").mkdir()
    shutil.copyfile(
        ROOT / "backend/requirements.txt", tmp_path / "app/requirements.txt"
    )
    inventory = target / f"musllinux/linux-{arch}.json"
    if mutation == "changed-inventory":
        inventory.write_bytes(inventory.read_bytes() + b"\n")
    elif mutation == "changed-lock":
        (tmp_path / "app/requirements.txt").write_bytes(b"changed")
    elif mutation == "inventory-alias":
        inventory.rename(tmp_path / "outside")
        inventory.symlink_to(tmp_path / "outside")
    with pytest.raises(consumer.AttributionError):
        consumer.verify(tmp_path, arch)
