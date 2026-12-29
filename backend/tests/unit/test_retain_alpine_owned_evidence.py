"""Public-evidence copying unit boundary; real signed packages checked separately.

Recorded native receipt shapes, tiny unsigned transport stand-ins. BusyBox is
Alpine's signed package since bead zazmk.1 and has no owned evidence.
"""

import gzip
import hashlib
import importlib.util
import json
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PUBLIC = b"-----BEGIN PUBLIC KEY-----\nQUFB\n-----END PUBLIC KEY-----\n"


@pytest.fixture
def copier(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "retain_alpine_owned_evidence", ROOT / "scripts/retain_alpine_owned_evidence.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["amd64", "arm64"])
def subject(tmp_path, request, copier):
    arch = request.param
    native = tmp_path / "native-input"
    native.mkdir()
    fixtures = ROOT / "backend/tests/fixtures/alpine"
    receipt = json.loads(
        gzip.decompress((fixtures / f"owned-components-{arch}.json.gz").read_bytes())
    )["package_receipt"]
    (native / receipt["public_key"]["file"]).write_bytes(PUBLIC)
    receipt["public_key"]["sha256"] = hashlib.sha256(PUBLIC).hexdigest()
    data = b"unsigned transport stand-in: native"
    receipt["package"]["sha256"] = hashlib.sha256(data).hexdigest()
    (native / receipt["package"]["file"]).write_bytes(data)
    (native / "private.pem").write_bytes(b"DO NOT DELIVER PRIVATE KEY")
    (native / "package-output.json").write_text(json.dumps(receipt))
    return native, arch, tmp_path / "delivered"


def test_closed_public_evidence_namespace_keeps_original_bytes_and_no_private_inputs(
    copier, subject
):
    native, arch, out = subject
    result = copier.retain(native, arch, out)
    assert result["status"] == "SELECTED_ORIGINAL_OWNED_APK_EVIDENCE_COPIED_ONLY"
    assert result["architecture"] == arch
    assert result["signature_verification_required"] is True
    assert result["full_runtime_source_acceptance"] is False
    assert result["selected_packages"] == 1
    assert len(result["files"]) == 4  # Three original inputs and the copier source.
    assert json.loads((out / "index.json").read_text()) == result
    expected = {"index.json", "recipe/retain_alpine_owned_evidence.py"}
    for path in native.iterdir():
        if path.name == "private.pem":
            continue
        assert (out / "native" / path.name).read_bytes() == path.read_bytes()
        expected.add("native/" + path.name)
    assert {
        path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()
    } == expected
    assert not (out / "native/private.pem").exists()
    # Bead zazmk.1: no owned BusyBox evidence is delivered any more.
    assert not (out / "busybox").exists()
    assert {p.name for p in (out / "native").glob("*.pub")} == {"ecm-build.pub"}


def test_every_delivered_evidence_file_has_the_exact_recorded_mode_under_any_umask(
    copier, subject
):
    """The owned-evidence reader requires exactly 0644 for every delivered file,
    index.json included; the copier must set it rather than inherit the umask."""
    native, arch, out = subject
    copier.retain(native, arch, out)
    modes = {
        path.relative_to(out).as_posix(): stat.S_IMODE(path.stat().st_mode)
        for path in out.rglob("*")
        if path.is_file()
    }
    assert len(modes) == 5  # four selected files plus index.json
    assert {name: mode for name, mode in modes.items() if mode != 0o644} == {}


def test_current_producer_filename_crosses_retainer_and_namespace_reader(
    copier, subject
):
    """Real consumer wiring with unsigned stand-ins, not signature acceptance."""
    import package_alpine_native as packager
    import verify_alpine_owned_sources as reader

    native, arch, out = subject
    path = native / "package-output.json"
    record = json.loads(path.read_text())
    old_name = record["package"]["file"]
    record["helper_sha256"] = hashlib.sha256(
        Path(packager.__file__).read_bytes()
    ).hexdigest()
    version = packager.package_version(record["components"], record["helper_sha256"])
    record["package"]["version"] = version
    record["package"]["file"] = "ecm-owned-native-" + version + ".apk"
    (native / old_name).rename(native / record["package"]["file"])
    path.write_text(json.dumps(record))
    root = out / "runtime-root"
    delivered = root / reader.NAMESPACE
    delivered.parent.mkdir(parents=True)
    copier.retain(native, arch, delivered)
    result = reader.read_namespace(root, arch)
    assert result["native"] == record
    assert (delivered / "native" / record["package"]["file"]).read_bytes() == (
        native / record["package"]["file"]
    ).read_bytes()

    # A safe-looking filename for a different digest must fail before copying.
    record["package"]["version"] = packager.package_version(
        record["components"], "0" * 64
    )
    changed_name = "ecm-owned-native-" + record["package"]["version"] + ".apk"
    (native / record["package"]["file"]).rename(native / changed_name)
    record["package"]["file"] = changed_name
    path.write_text(json.dumps(record))
    with pytest.raises(
        (copier.BuildError, ValueError), match="package.*(basename|identity|version)"
    ):
        copier.retain(native, arch, out / "invalid-copy")


@pytest.mark.parametrize(
    "defect",
    [
        "existing-output",
        "input-alias",
        "output-parent-alias",
        "public-symlink",
        "private-key",
        "trailing-private-key",
        "wrong-key-name",
        "copied-corruption",
        "duplicate-json",
        "oversized-receipt",
    ],
)
def test_public_evidence_delivery_fails_closed_without_overwriting_originals(
    copier, subject, tmp_path, monkeypatch, defect
):
    native, arch, out = subject
    original = (native / "package-output.json").read_bytes()
    if defect == "existing-output":
        out.mkdir()
        (out / "operator-file").write_bytes(b"keep")
    elif defect == "input-alias":
        alias = tmp_path / "alias"
        alias.symlink_to(native, target_is_directory=True)
        native = alias
    elif defect == "output-parent-alias":
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path, target_is_directory=True)
        out = alias / "delivered"
    elif defect == "public-symlink":
        key = native / "ecm-build.pub"
        key.rename(tmp_path / "original.pub")
        key.symlink_to(tmp_path / "original.pub")
    elif defect in {"private-key", "trailing-private-key", "wrong-key-name"}:
        record = json.loads(original)
        key = native / "ecm-build.pub"
        if defect == "wrong-key-name":
            record["public_key"]["file"] = "private.pem"
            key = native / "private.pem"
        else:
            key.write_bytes(
                (PUBLIC if defect == "trailing-private-key" else b"")
                + b"-----BEGIN PRIVATE KEY-----\nQUFB\n-----END PRIVATE KEY-----\n"
            )
        record["public_key"]["sha256"] = hashlib.sha256(key.read_bytes()).hexdigest()
        (native / "package-output.json").write_text(json.dumps(record))
    elif defect == "duplicate-json":
        (native / "package-output.json").write_bytes(
            b'{"architecture":' + json.dumps(arch).encode() + b"," + original[1:]
        )
    elif defect == "oversized-receipt":
        with (native / "package-output.json").open("wb") as stream:
            stream.truncate(32 * 1024**2 + 1)
    else:
        monkeypatch.setattr(
            copier.shutil, "copyfile", lambda src, dst: dst.write_bytes(b"corrupt copy")
        )
    with pytest.raises(copier.BuildError):
        copier.retain(native, arch, out)
    assert not (out / "index.json").exists()
    if defect == "existing-output":
        assert (out / "operator-file").read_bytes() == b"keep"
