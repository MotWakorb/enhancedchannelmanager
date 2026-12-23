"""A delivered APK/source graph must carry every exact byte and Git subject."""

import base64
import gzip
import hashlib
import importlib.util
import io
import json
import shutil
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
# Real signed stable-feed inputs (x86_64 APKINDEX, busybox-binsh/ssl_client
# 1.37.0-r31, skalibs) recorded by the retired owned BusyBox recipe (bead
# zazmk.1), kept as fixtures for the generic APK/source verifiers.
ASSETS = ROOT / "backend/tests/fixtures/alpine/busybox-r31-feed"


@pytest.fixture
def consumer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_external_sources",
        ROOT / "scripts/verify_alpine_external_sources.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bundle(tmp_path, consumer, monkeypatch):
    root = tmp_path / "bundle"
    root.mkdir()
    proof = json.loads(
        gzip.decompress(
            (
                ROOT
                / "backend/tests/fixtures/alpine/external-source-skalibs-git-proof.json.gz"
            ).read_bytes()
        )
    )
    policy = json.loads((ASSETS / "manifest.json").read_text())
    graph = json.loads((ASSETS / "static-sources.json").read_text())
    package = next(
        p
        for p in graph["architecture_inputs"]["x86_64"]
        if p["index_record"]["P"] == "skalibs-static"
    )
    component = next(c for c in graph["components"] if c["name"] == "skalibs")

    def write(name, data):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    for name, text in proof["public_keys"].items():
        write("keys/" + name, text.encode())
    index = write(
        "indexes/main-APKINDEX.tar.gz",
        (
            ASSETS / policy["architecture_inputs"]["x86_64"]["index"]["file"]
        ).read_bytes(),
    )
    archive = write(
        "packages/skalibs-static.apk",
        (ASSETS / package["artifact"]["file"]).read_bytes(),
    )
    source = write(
        "sources/skalibs.tar.gz", (ASSETS / component["source"]["file"]).read_bytes()
    )
    objects = []
    for obj in proof["git_objects"]:
        row = write(obj["path"], base64.b64decode(obj["base64"]))
        objects.append({**row, "kind": obj["kind"], "git_id": obj["git_id"]})
    with tarfile.open(ASSETS / component["aports"]["file"]) as original:
        body = original.extractfile("main/skalibs/APKBUILD").read()
    path = root / "recipes/skalibs.tar"
    path.parent.mkdir()
    with tarfile.open(path, "w") as tar:
        m = tarfile.TarInfo("APKBUILD")
        m.size = len(body)
        m.mode = 0o664
        tar.addfile(m, io.BytesIO(body))
    recipe = {
        "path": "recipes/skalibs.tar",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "apkbuild_sha256": component["aports"]["original_recipe_sha256"],
    }
    fields = package["index_record"]
    # Synthetic installed-state projection of a recorded real signed SDK package.
    # The actual full-candidate consumer integration is a separate native receipt.
    capture = {
        "installed_database": "\n".join(k + ":" + v for k, v in fields.items())
        + "\n\n",
        "packages": [
            {
                "name": fields["P"],
                "version": fields["V"],
                "arch": fields["A"],
                "description": fields["T"],
                "license": fields["L"],
                "origin": fields["o"],
                "url": fields["U"],
                "file-size": int(fields["S"]),
            }
        ],
    }
    inventory = write("inventory.json", (json.dumps(capture) + "\n").encode())
    manifest = {
        "schema_version": 1,
        "architecture": "x86_64",
        "inventory": inventory,
        "indexes": [{"repository": "main", **index}],
        "packages": [{"repository": "main", **archive, "index_record": fields}],
        "source_groups": [
            {
                "origin": "skalibs",
                "commit": proof["commit"],
                "package_version": fields["V"],
                "packages": [fields["P"]],
                "git_path": "main/skalibs",
                "git_objects": objects,
                "recipe": recipe,
                "sources": {component["source"]["filename"]: source},
            }
        ],
    }
    (root / "index.json").write_text(json.dumps(manifest))
    calls = []
    monkeypatch.setattr(
        consumer, "verify_signature", lambda path, keys: calls.append((path, keys))
    )
    return root, manifest, capture, calls


def test_recorded_complete_source_graph_is_not_full_runtime_clearance(consumer, bundle):
    root, _, capture, calls = bundle
    result = consumer.verify(root, capture)
    assert result["status"] == "EXTERNAL_APK_SOURCE_DELIVERY_ONLY"
    assert result["full_runtime_source_acceptance"] is False
    assert (
        result["external_packages"]
        == result["source_groups"]
        == result["source_input_count"]
        == 1
    )
    assert len(calls) == 2 and all(keys == root / "keys" for _, keys in calls)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing-apk",
        "changed-apk",
        "changed-source",
        "missing-source",
        "changed-recipe",
        "extra-file",
        "symlink",
        "changed-key",
        "missing-key",
        "extra-key",
    ],
)
def test_delivered_bytes_and_trust_evidence_are_exact_not_receipt_labels(
    consumer, bundle, mutation
):
    root, manifest, capture, _ = bundle
    apk = root / manifest["packages"][0]["path"]
    source = root / next(iter(manifest["source_groups"][0]["sources"].values()))["path"]
    key = next((root / "keys").iterdir())
    if mutation == "missing-apk":
        apk.unlink()
    elif mutation == "changed-apk":
        apk.write_bytes(b"other package bytes")
    elif mutation == "changed-source":
        source.write_bytes(b"other source bytes")
    elif mutation == "missing-source":
        source.unlink()
    elif mutation == "changed-recipe":
        (root / manifest["source_groups"][0]["recipe"]["path"]).write_bytes(
            b"other recipe bytes"
        )
    elif mutation == "extra-file":
        (root / "unreviewed").write_bytes(b"extra")
    elif mutation == "symlink":
        source.unlink()
        source.symlink_to("/etc/passwd")
    elif mutation == "changed-key":
        key.write_bytes(b"other public key")
    elif mutation == "missing-key":
        key.unlink()
    else:
        shutil.copy2(key, root / "keys/unapproved.pub")
    with pytest.raises(consumer.InputError):
        consumer.verify(root, capture)


@pytest.mark.parametrize(
    "mutation",
    [
        "drop-package",
        "duplicate-package",
        "wrong-origin",
        "wrong-commit",
        "wrong-path-origin",
        "drop-source-group",
        "duplicate-source-group",
        "fake-clearance",
        "unsafe-path",
    ],
)
def test_manifest_cannot_skip_or_relabel_signed_subjects(consumer, bundle, mutation):
    root, manifest, capture, _ = bundle
    if mutation == "drop-package":
        manifest["packages"] = []
    elif mutation == "duplicate-package":
        manifest["packages"] *= 2
    elif mutation == "wrong-origin":
        manifest["source_groups"][0]["origin"] = "other"
    elif mutation == "wrong-commit":
        manifest["source_groups"][0]["commit"] = "0" * 40
    elif mutation == "wrong-path-origin":
        manifest["source_groups"][0]["git_path"] = "main/other"
    elif mutation == "drop-source-group":
        manifest["source_groups"] = []
    elif mutation == "duplicate-source-group":
        manifest["source_groups"] *= 2
    elif mutation == "fake-clearance":
        manifest["full_runtime_source_acceptance"] = True
    else:
        manifest["packages"][0]["path"] = "../operator.apk"
    (root / "index.json").write_text(json.dumps(manifest))
    with pytest.raises(consumer.InputError):
        consumer.verify(root, capture)


def test_live_inventory_is_not_replaced_by_the_build_capture(consumer, bundle):
    root, _, capture, _ = bundle
    capture["packages"][0]["version"] = "unrelated"
    with pytest.raises(consumer.InputError):
        consumer.verify(root, capture)


def test_signature_failure_never_becomes_source_acceptance(
    consumer, bundle, monkeypatch
):
    root, _, capture, _ = bundle

    def deny(*args):
        raise consumer.InputError("BAD signature")

    monkeypatch.setattr(consumer, "verify_signature", deny)
    with pytest.raises(consumer.InputError, match="BAD signature"):
        consumer.verify(root, capture)


@pytest.mark.parametrize(
    "mutation", ["source-and-hash", "recipe-and-hashes", "commit-and-hash"]
)
def test_rehashed_manifest_cannot_replace_authenticated_source_bytes(
    consumer, bundle, mutation
):
    root, manifest, capture, _ = bundle
    group = manifest["source_groups"][0]
    if mutation == "source-and-hash":
        row = next(iter(group["sources"].values()))
        path = root / row["path"]
        path.write_bytes(b"substituted source archive")
        row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    elif mutation == "recipe-and-hashes":
        row = group["recipe"]
        path = root / row["path"]
        with tarfile.open(path) as tar:
            body = tar.extractfile("APKBUILD").read()
        changed = body.replace(b"pkgver=2.15.0.0", b"pkgver=9.15.0.0")
        assert changed != body
        with tarfile.open(path, "w") as tar:
            member = tarfile.TarInfo("APKBUILD")
            member.size = len(changed)
            member.mode = 0o664
            tar.addfile(member, io.BytesIO(changed))
        row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        row["apkbuild_sha256"] = hashlib.sha256(changed).hexdigest()
    else:
        row = next(row for row in group["git_objects"] if row["kind"] == "commit")
        path = root / row["path"]
        path.write_bytes(path.read_bytes() + b"changed source commit\n")
        row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (root / "index.json").write_text(json.dumps(manifest))
    with pytest.raises(consumer.InputError):
        consumer.verify(root, capture)


def test_only_the_owned_native_package_may_stay_an_unresolved_source_subject(
    consumer, monkeypatch
):
    """Bead zazmk.1: BusyBox is Alpine's package, delivered like every other APK.

    Only ecm-owned-native (resdet since bead zazmk.2) keeps its separate owned-source
    proof; an owned busybox/busybox-binsh/ssl_client must not be skipped.
    """
    assert consumer.OWNED_PENDING == frozenset({"ecm-owned-native"})
    import prepare_alpine_external_sources as producer

    assert producer.OWNED_PENDING is consumer.OWNED_PENDING or (
        producer.OWNED_PENDING == consumer.OWNED_PENDING
    )


# Bead enhancedchannelmanager-jsimz. apk-tools 3.0.15 (commit 7f75361e, "pkg:
# split long dependency lists to multiple lines") writes exactly the D:, p: and
# i: lists split: write_depends (src/package.c:907-909) puts a list longer than
# 32 KiB on several lines repeating the field, and its reader
# (apk_pkgtmpl_add_info -> apk_blob_pull_deps) appends each repeat to the same
# list. The installed-database reader also appends a repeated r: (replaces,
# src/database.c:1073), but no writer splits it, so ECM refuses a repeated r:
# like every other field. These are the real Alpine v3.24
# community x86_64 blocks of 2026-12-23 (ocaml-compiler-libs: two p: lines;
# rocq: three), trimmed to two tokens per list line, m: dropped.
OCAML_BLOCK = """C:Q1Rf5ScmBgxs8sVIzLmeiOww4CFnc=
P:ocaml-compiler-libs
V:4.14.4-r0
A:x86_64
S:21021976
I:61888894
T:Main implementation of the Caml programming language (compiler libraries)
U:https://ocaml.org/
L:LGPL-2.1-or-later WITH OCaml-LGPL-linking-exception
o:ocaml
t:1790241384
c:6374cb279efe23e247812ade8f60d62fc17b84f2
D:ocaml=4.14.4-r0
p:ocaml4-impl:Afl_instrument:96d846acb01f61b9ccc2850c2d75d4ae=4.14.4-r0 ocaml4-impl:Alias_analysis:acab036c20cf4b18ae39a348fa01e6bc=4.14.4-r0
p:ocaml4-intf:Tag:11b12ece924eae3112424b403a292c20=4.14.4-r0 ocaml4-intf:Targetint:03f96144467363ce05de676acf670c91=4.14.4-r0"""
ROCQ_BLOCK = """C:Q1A5R4bFQ1H4J3XMX6mYI89G2SPIk=
P:rocq
V:9.1.1-r3
A:x86_64
S:190288750
I:490072665
T:Formal proof management system
U:https://rocq-prover.org/
L:LGPL-2.1-or-later
o:rocq
t:1790241384
c:4ae9a791d2bd5743dea1f054f14e8c178c81e0f8
D:ocaml4-impl:Big_int_Z:97594a75255e13fa3216cda4ef8ac195 ocaml4-impl:CamlinternalFormat:5ebcdddc0de11d4faa66027219bf3b96
p:coq=9.1.1-r3 cmd:coq-tex=9.1.1-r3
p:ocaml4-impl:Summary:584c5c768f8a375c86db8119733418ea=9.1.1-r3 ocaml4-impl:Synterp:6daa75e2a276faf24b4fc6a4350e48f5=9.1.1-r3
p:ocaml4-intf:NumTok:529c45fd215bed04f7f353278c7d7268=9.1.1-r3 ocaml4-intf:Number_string_notation_plugin:487f7c64c572c0d72cf04e56211d7a7e=9.1.1-r3"""


def _index(tmp_path, consumer, text, name="APKINDEX.tar.gz"):
    path = tmp_path / name
    signer = ".SIGN.RSA." + next(iter(consumer.KEYS["x86_64"]))
    with tarfile.open(path, "w:gz") as tar:
        for member, data in [(signer, b"signature"), ("APKINDEX", text.encode())]:
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _lines(block, key):
    return [line[2:] for line in block.splitlines() if line.startswith(key + ":")]


def test_real_split_provides_are_joined_in_order_like_apk_tools(consumer, tmp_path):
    rows = consumer.index_rows(
        _index(tmp_path, consumer, OCAML_BLOCK + "\n\n" + ROCQ_BLOCK + "\n\n"),
        "x86_64",
    )
    assert [row["P"] for row in rows] == ["ocaml-compiler-libs", "rocq"]
    for row, block in zip(rows, [OCAML_BLOCK, ROCQ_BLOCK]):
        assert row["p"] == " ".join(_lines(block, "p"))
        assert row["p"].split() == [t for v in _lines(block, "p") for t in v.split()]
        # Every scalar field is the one line apk-tools wrote, unchanged.
        for line in block.splitlines():
            if line[0] not in "Dp":
                assert row[line[0]] == line[2:]
    assert len(rows[0]["p"].split()) == 4 and len(rows[1]["p"].split()) == 6
    assert "cmd:coq-tex=9.1.1-r3" in rows[1]["p"].split()


@pytest.mark.parametrize("key", ["D", "i"])
def test_split_depends_and_install_if_lists_are_joined(consumer, tmp_path, key):
    # The writer emits D:, then p:, then i:, each list's lines together.
    lines = "\n" + key + ":first=1\n" + key + ":second=2"
    if key == "D":
        block = ROCQ_BLOCK.replace("\np:coq=", lines + "\np:coq=", 1)
    else:
        block = ROCQ_BLOCK + lines
    row = consumer.index_rows(_index(tmp_path, consumer, block + "\n\n"), "x86_64")[0]
    assert row[key].split()[-2:] == ["first=1", "second=2"]
    if key == "D":
        assert row["D"].split()[0] == _lines(ROCQ_BLOCK, "D")[0].split()[0]


# Every field apk-tools reads as one atom or number, plus fields it ignores.
SCALARS = ["C", "P", "V", "A", "S", "I", "T", "U", "L", "o", "m", "t", "c", "k", "r"]


@pytest.mark.parametrize("key", SCALARS)
@pytest.mark.parametrize("same", [False, True])
def test_a_repeated_identity_checksum_or_version_field_is_refused(
    consumer, tmp_path, key, same
):
    present = _lines(ROCQ_BLOCK, key)
    value = present[0] if (same and present) else "substituted"
    block = ROCQ_BLOCK.replace("\nc:", "\n" + key + ":" + value + "\nc:", 1)
    if not present:
        block += "\n" + key + ":" + value
    with pytest.raises(consumer.InputError, match="duplicate official index field"):
        consumer.index_rows(_index(tmp_path, consumer, block + "\n\n"), "x86_64")


@pytest.mark.parametrize(
    "change",
    [
        # A list resumed after another field is not what apk-tools writes.
        ("\np:ocaml4-impl:Summary", "\nm:x\np:ocaml4-impl:Summary"),
        # Nor is a list split around another list.
        ("\np:ocaml4-impl:Summary", "\nD:x=1\np:ocaml4-impl:Summary"),
        # Nor an empty continuation line.
        ("\np:ocaml4-impl:Summary", "\np:\np:ocaml4-impl:Summary"),
        # Nor an empty first line that a continuation follows.
        ("\np:coq=", "\np:\np:coq="),
        # write_depends separates tokens with exactly one space and never
        # starts or ends a line with one: a continuation must look the same.
        ("\np:ocaml4-impl:Summary", "\np: ocaml4-impl:Summary"),
        ("\np:ocaml4-impl:Summary", "\np: \np:ocaml4-impl:Summary"),
        (
            "6daa75e2a276faf24b4fc6a4350e48f5=9.1.1-r3\n",
            "6daa75e2a276faf24b4fc6a4350e48f5=9.1.1-r3 \n",
        ),
        ("\np:ocaml4-intf:NumTok:", "\np:x  ocaml4-intf:NumTok:"),
        ("\np:ocaml4-impl:Summary", "\np:\tocaml4-impl:Summary"),
        # Nor a first line it continues that does not look the same.
        ("\np:coq=9.1.1-r3 cmd", "\np: coq=9.1.1-r3 cmd"),
        ("\np:coq=9.1.1-r3 cmd", "\np:coq=9.1.1-r3  cmd"),
    ],
)
def test_a_list_repeat_apk_tools_never_writes_is_refused(consumer, tmp_path, change):
    block = ROCQ_BLOCK.replace(*change, 1)
    assert block != ROCQ_BLOCK
    with pytest.raises(consumer.InputError, match="duplicate official index field"):
        consumer.index_rows(_index(tmp_path, consumer, block + "\n\n"), "x86_64")


def test_source_delivery_json_keys_stay_strict_even_for_list_field_names(consumer):
    for key in ["p", "D", "i", "P"]:
        with pytest.raises(consumer.InputError, match="duplicate source-delivery JSON"):
            json.loads(
                '{"%s": "a", "%s": "b"}' % (key, key), object_pairs_hook=consumer.unique
            )


def _split_skalibs_provides(root, manifest):
    """Give the signed-index skalibs-static block a provides list on two lines.

    The tokens are synthetic: skalibs-static declares no provides. Signature
    checks are stubbed by the bundle fixture, so only the parse is exercised.
    """
    path = root / manifest["indexes"][0]["path"]
    with tarfile.open(path) as original:
        members = [(m, original.extractfile(m).read()) for m in original.getmembers()]
    rebuilt = io.BytesIO()
    with tarfile.open(fileobj=rebuilt, mode="w:gz") as tar:
        for member, data in members:
            if member.name == "APKINDEX":
                text = data.decode()
                anchor = "\nP:skalibs-static\n"
                assert text.count(anchor) == 1
                end = text.index("\n\n", text.index(anchor))
                split = "\np:skalibs-a=1 skalibs-b=1\np:skalibs-c=1"
                data = (text[:end] + split + text[end:]).encode()
                member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    path.write_bytes(rebuilt.getvalue())
    manifest["indexes"][0]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()


def test_joined_provides_bind_the_delivered_record_to_the_signed_index(
    consumer, bundle
):
    root, manifest, capture, _ = bundle
    _split_skalibs_provides(root, manifest)
    manifest["packages"][0]["index_record"]["p"] = "skalibs-a=1 skalibs-b=1 skalibs-c=1"
    (root / "index.json").write_text(json.dumps(manifest))
    assert consumer.verify(root, capture)["external_packages"] == 1


@pytest.mark.parametrize(
    "recorded", ["skalibs-a=1 skalibs-b=1", "skalibs-c=1", None]
)
def test_a_record_dropping_a_continued_provide_line_is_refused(
    consumer, bundle, recorded
):
    root, manifest, capture, _ = bundle
    _split_skalibs_provides(root, manifest)
    if recorded is not None:
        manifest["packages"][0]["index_record"]["p"] = recorded
    (root / "index.json").write_text(json.dumps(manifest))
    with pytest.raises(consumer.InputError, match="not found uniquely"):
        consumer.verify(root, capture)
