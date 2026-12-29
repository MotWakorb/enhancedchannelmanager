"""Consumer boundaries: recorded real capsule/query/DB shapes, no fake auth claim."""

import copy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "backend/tests/fixtures/alpine"


def recorded(name):
    return json.loads(gzip.decompress((FIXTURES / name).read_bytes()))


@pytest.fixture
def consumer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_owned_sources", ROOT / "scripts/verify_alpine_owned_sources.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["amd64", "arm64"])
def capsule(consumer, tmp_path, request):
    """Unsigned stand-ins test copying/hash/namespace only, not APK authentication.

    The recorded index predates bead zazmk.1 and also listed owned BusyBox
    evidence; BusyBox is now Alpine's package, so only native rows remain.
    """
    arch = request.param
    index = recorded(f"owned-public-evidence-index-{arch}.json.gz")
    native = recorded(f"owned-components-{arch}.json.gz")["package_receipt"]
    index["selected_packages"] = 1
    proof = tmp_path / "usr/share/ecm/provenance/owned-signatures"
    for row in index["files"]:
        if row["path"].startswith("busybox/"):
            continue
        path = proof / row["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        data = ("unsigned transport unit fixture: " + row["path"]).encode()
        if path.suffix == ".pub":
            data = b"-----BEGIN PUBLIC KEY-----\nQUFB\n-----END PUBLIC KEY-----\n"
        if row["path"] == "recipe/retain_alpine_owned_evidence.py":
            data = (ROOT / "scripts/retain_alpine_owned_evidence.py").read_bytes()
        path.write_bytes(data)
        path.chmod(0o644)
    native["public_key"]["sha256"] = hashlib.sha256(
        (proof / "native" / native["public_key"]["file"]).read_bytes()
    ).hexdigest()
    native["package"]["sha256"] = hashlib.sha256(
        (proof / "native" / native["package"]["file"]).read_bytes()
    ).hexdigest()
    (proof / "native/package-output.json").write_text(json.dumps(native))
    index["helper_sha256"] = hashlib.sha256(
        (ROOT / "scripts/retain_alpine_owned_evidence.py").read_bytes()
    ).hexdigest()
    index["files"] = consumer.owned_artifacts(proof)
    (proof / "index.json").write_text(json.dumps(index))
    # write_text()/mkdir() inherit the caller's umask; the reader requires exact
    # recorded modes, so pin them explicitly instead of relying on umask 022.
    for path in sorted(proof.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return tmp_path, arch, proof, index


def test_real_producer_index_shape_is_a_closed_namespace_not_signature_clearance(
    consumer, capsule
):
    root, arch, _proof, index = capsule
    result = consumer.read_namespace(root, arch)
    assert result["index"] == index
    assert len(index["files"]) == 4
    assert result["native"]["architecture"] == arch
    assert "busybox" not in result
    assert result["index"]["signature_verification_required"] is True
    assert result["index"]["full_runtime_source_acceptance"] is False


@pytest.mark.parametrize(
    "mutation",
    [
        "schema-bool",
        "source-clearance",
        "signature-clearance",
        "wrong-arch",
        "extra-file",
        "missing-apk",
        "changed-apk",
        "helper",
        "alias-directory",
        "extra-directory",
        "duplicate-json",
        "duplicate-receipt",
        "unsafe-basename",
        "wrong-key-name",
        "selected-bool",
        "extra-index-field",
        "missing-index-row",
        "resealed-file-mode",
        "resealed-helper",
        "resealed-private-key",
        "owned-busybox-evidence",
    ],
)
def test_closed_namespace_rejects_forged_or_incomplete_evidence(
    consumer, capsule, mutation
):
    root, arch, proof, index = capsule
    if mutation == "schema-bool":
        index["schema_version"] = True
    elif mutation == "selected-bool":
        index["selected_packages"] = True
    elif mutation == "extra-index-field":
        index["unexpected_clearance"] = True
    elif mutation == "missing-index-row":
        index["files"].pop()
    elif mutation in {"resealed-file-mode", "resealed-helper"}:
        path = proof / "recipe/retain_alpine_owned_evidence.py"
        if mutation == "resealed-file-mode":
            path.chmod(0o755)
        else:
            path.write_bytes(b"untrusted replacement, must not execute")
            index["helper_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        index["files"] = [
            row
            for row in consumer.owned_artifacts(proof)
            if row["path"] != "index.json"
        ]
    elif mutation == "source-clearance":
        index["full_runtime_source_acceptance"] = True
    elif mutation == "signature-clearance":
        index["signature_verification_required"] = False
    elif mutation == "wrong-arch":
        index["architecture"] = "arm64" if arch == "amd64" else "amd64"
    elif mutation == "extra-file":
        (proof / "private.pem").write_bytes(b"unselected private material")
    elif mutation in {"missing-apk", "changed-apk"}:
        path = next((proof / "native").glob("*.apk"))
        if mutation == "missing-apk":
            path.unlink()
        else:
            raw = path.read_bytes()
            path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    elif mutation == "helper":
        index["helper_sha256"] = "0" * 64
    elif mutation == "resealed-private-key":
        key = proof / "native/ecm-build.pub"
        key.write_bytes(
            b"-----BEGIN PRIVATE KEY-----\nQUFB\n-----END PRIVATE KEY-----\n"
        )
        path = proof / "native/package-output.json"
        receipt = json.loads(path.read_text())
        receipt["public_key"]["sha256"] = hashlib.sha256(key.read_bytes()).hexdigest()
        path.write_text(json.dumps(receipt))
        index["files"] = [
            row
            for row in consumer.owned_artifacts(proof)
            if row["path"] != "index.json"
        ]
    elif mutation == "alias-directory":
        outside = root / "outside"
        (proof / "native").rename(outside)
        (proof / "native").symlink_to(outside, target_is_directory=True)
    elif mutation == "extra-directory":
        (proof / "unselected").mkdir()
    elif mutation == "owned-busybox-evidence":
        # Bead zazmk.1: a returning owned BusyBox namespace is refused even
        # when the index is resealed over it.
        (proof / "busybox").mkdir()
        (proof / "busybox/build-output.json").write_text("{}")
        (proof / "busybox/build-output.json").chmod(0o644)
        index["files"] = [
            row
            for row in consumer.owned_artifacts(proof)
            if row["path"] != "index.json"
        ]
    elif mutation == "duplicate-json":
        (proof / "index.json").write_text(
            '{"schema_version":1,' + json.dumps(index)[1:]
        )
    else:
        path = proof / "native/package-output.json"
        receipt = json.loads(path.read_text())
        if mutation == "duplicate-receipt":
            path.write_text(
                '{"architecture":' + json.dumps(arch) + "," + json.dumps(receipt)[1:]
            )
        else:
            if mutation == "unsafe-basename":
                receipt["package"]["file"] = "../outside.apk"
            else:
                receipt["public_key"]["file"] = "private.pem"
            path.write_text(json.dumps(receipt))
        # Re-seal file hashes: malformed metadata must still fail independently.
        index["files"] = [
            row
            for row in consumer.owned_artifacts(proof)
            if row["path"] != "index.json"
        ]
    if mutation != "duplicate-json":
        (proof / "index.json").write_text(json.dumps(index))
    with pytest.raises(consumer.InputError):
        consumer.read_namespace(root, arch)


def test_recorded_live_query_and_full_database_match_with_one_exact_virtual_package(
    consumer,
):
    capture = recorded("owned-runtime-base-amd64-inventory.json.gz")
    result = consumer.owned_records(capture, "x86_64")
    assert set(result["blocks"]) == {"ecm-owned-native"}
    assert len(capture["packages"]) == 122
    assert [row["name"] for row in result["plan"]["virtual_packages"]] == [
        ".python-rundeps"
    ]
    assert result["plan"]["status"] == "UNAUTHENTICATED_APK_SOURCE_PLAN_ONLY"


@pytest.mark.parametrize(
    "mutation", ["missing-owned", "extra-owned-origin", "query-mismatch"]
)
def test_live_owned_cohort_is_exact_not_a_name_prefix_or_missing_origin_exemption(
    consumer, mutation
):
    capture = recorded("owned-runtime-base-amd64-inventory.json.gz")
    blocks = capture["installed_database"].strip("\n").split("\n\n")
    block = next(b for b in blocks if "\nP:ecm-owned-native\n" in "\n" + b + "\n")
    row = next(row for row in capture["packages"] if row["name"] == "ecm-owned-native")
    if mutation == "missing-owned":
        blocks.remove(block)
        capture["packages"].remove(row)
    elif mutation == "extra-owned-origin":
        blocks.append(block.replace("P:ecm-owned-native\n", "P:ecm-owned-extra\n", 1))
        extra = copy.deepcopy(row)
        extra["name"] = "ecm-owned-extra"
        capture["packages"].append(extra)
    else:
        row["version"] = "changed"
    capture["installed_database"] = "\n\n".join(blocks) + "\n\n"
    with pytest.raises(consumer.InputError):
        consumer.owned_records(capture, "x86_64")


@pytest.fixture
def composition(consumer, capsule, monkeypatch):
    """Orchestration only: cryptographic/source binders are deliberately stubbed.

    Real image integration separately runs all of these without substitutions.
    """
    root, arch, proof, _index = capsule
    native = json.loads((proof / "native/package-output.json").read_text())
    component_fixture = recorded(f"owned-components-{arch}.json.gz")
    for name, raw in component_fixture["original_component_receipts"].items():
        path = root / consumer.PROVENANCE / (name + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw)
    repository = root / "etc/apk/repositories"
    repository.parent.mkdir(parents=True)
    repository.write_text("https://unit.invalid/stable/main\n")
    blocks = {name: "P:" + name for name in consumer.OWNED}
    plan = {
        "status": "UNAUTHENTICATED_APK_SOURCE_PLAN_ONLY",
        "unresolved_packages": ["unit sentinel, not waived"],
    }
    calls = []

    def stage(name, value):
        def run(*args, **kwargs):
            calls.append((name, args, kwargs))
            return value

        return run

    monkeypatch.setattr(
        consumer,
        "owned_records",
        stage("complete-plan", {"blocks": blocks, "plan": plan}),
    )
    monkeypatch.setattr(
        consumer,
        "payload_record",
        lambda block, machine: {
            "record": {"fields": {"unit": block}},
            "directories": {"unit": "0:0:755"},
        },
    )
    monkeypatch.setattr(
        consumer,
        "verify_owned_apk",
        stage(
            "native-signature", {"installed_artifacts": native["installed_artifacts"]}
        ),
    )
    monkeypatch.setattr(
        consumer, "bind_live_paths", stage("live", {"unit": "live binder stub"})
    )
    monkeypatch.setattr(
        consumer,
        "bind_components",
        stage("components", {"components": {"unit": "component binder stub"}}),
    )
    monkeypatch.setattr(
        consumer,
        "verify_sources",
        stage("native-sources", {"unit": "source binder stub"}),
    )
    monkeypatch.setattr(
        consumer.subprocess,
        "run",
        stage(
            "default-trust-denial",
            SimpleNamespace(returncode=1, stdout="", stderr="UNTRUSTED signature"),
        ),
    )
    return root, arch, blocks, plan, calls


def test_composition_requires_every_binder_and_preserves_unresolved_source_plan(
    consumer, composition
):
    root, arch, blocks, plan, calls = composition
    result = consumer.verify(root, {}, arch)
    names = [name for name, _, _ in calls]
    assert names.count("native-signature") == 1
    assert names.count("live") == 1 and names.count("default-trust-denial") == 1
    assert all(
        names.count(name) == 1
        for name in ["complete-plan", "components", "native-sources"]
    )
    assert (
        next(kwargs for name, _, kwargs in calls if name == "native-signature")[
            "database_record"
        ]
        == blocks["ecm-owned-native"]
    )
    assert not any("busybox" in key for key in result)
    assert result["source_plan"] == plan
    assert result["full_runtime_source_acceptance"] is False
    assert result["historical_compiler_linkage_established"] is False


@pytest.mark.parametrize(
    "binder",
    [
        "verify_owned_apk",
        "bind_live_paths",
        "verify_sources",
        "bind_components",
    ],
)
def test_no_partial_composition_receipt_when_any_required_binder_rejects(
    consumer, composition, monkeypatch, binder
):
    root, arch, *_ = composition

    def reject(*args, **kwargs):
        raise consumer.InputError("unit binder rejection: " + binder)

    monkeypatch.setattr(consumer, binder, reject)
    with pytest.raises(consumer.InputError, match="unit binder rejection"):
        consumer.verify(root, {}, arch)


@pytest.mark.parametrize(
    "failure", ["trusted-owned-apk", "unrelated-apk-failure", "trust-change"]
)
def test_composition_requires_specific_default_trust_denials_and_unchanged_trust(
    consumer, composition, monkeypatch, failure
):
    root, arch, *_ = composition

    def result(*args, **kwargs):
        if failure == "trust-change":
            (root / "etc/apk/repositories").write_text("changed")
        return SimpleNamespace(
            returncode=0 if failure == "trusted-owned-apk" else 1,
            stdout="",
            stderr="unrelated error"
            if failure == "unrelated-apk-failure"
            else "UNTRUSTED signature",
        )

    monkeypatch.setattr(consumer.subprocess, "run", result)
    with pytest.raises(consumer.InputError):
        consumer.verify(root, {}, arch)


def test_owned_cohort_is_only_the_native_package_after_the_busybox_move(consumer):
    """Bead zazmk.1: BusyBox is Alpine's signed package, not an owned subject."""
    assert consumer.OWNED == {"ecm-owned-native": "ecm-owned-native"}
