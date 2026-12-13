"""The release SBOM must fail closed on every way it can go stale or be faked.

This is enforcement code on the release path, so it carries its own fixtures
(engineering-discipline §"Enforcement Code Tests Itself"). Every guard below is
red-proven against the specific mutation it exists to catch: a dependency edited
without regenerating, a document hand-edited afterwards, a document deleted, an
extra file smuggled in, and a directory cut for the wrong version.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import ssl
from pathlib import Path
from urllib.parse import parse_qsl

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "generate_sbom.py"

CREATED = "2026-01-02T03:04:05Z"

DOCKERFILE = """\
FROM node:20-alpine@sha256:{node} AS frontend-builder
RUN npm ci

FROM python:3.12-slim@sha256:{python} AS python-builder
COPY --from=ghcr.io/astral-sh/uv:latest@sha256:{uv} /uv /usr/local/bin/uv

FROM python:3.12-slim@sha256:{python} AS resdet-builder
COPY scripts/generate_sbom.py scripts/build_resdet.py sbom/native-dependencies.json /tmp/
RUN apt-get update && apt-get install -y --no-install-recommends build-essential ca-certificates pkg-config \\
    && rm -rf /var/lib/apt/lists/* \\
    && python /tmp/build_resdet.py --manifest /tmp/native-dependencies.json --work-dir /tmp/resdet-work --output-dir /tmp/resdet-output

FROM python:3.12-slim@sha256:{python}
COPY --from=python-builder /opt/venv /opt/venv
COPY --from=frontend-builder /app/frontend/dist ./static
RUN mkdir /config
COPY --from=resdet-builder /tmp/resdet-output/resdet /usr/local/bin/resdet
COPY --from=resdet-builder /tmp/resdet-output/licenses/ /usr/share/doc/resdet/
RUN test "$(resdet -V)" = "$(printf 'resdet version 2.4.3\\nlibresdet version 3.2.0\\nBuilt with image readers: Y4M')"
"""

NATIVE_DEPENDENCIES = {
    "subjects": {
        "ecm": {
            "packages": [
                {
                    "id": "resdet",
                    "name": "resdet",
                    "version": "2.4.3",
                    "license": "MIT AND LGPL-2.1-only",
                    "purl": "pkg:github/0x09/resdet@2.4.3",
                    "build": {
                        "commit": "1" * 40,
                        "archiveBaseUrl": "https://example.test/resdet.tar.gz",
                        "archiveSha256": "2" * 64,
                        "pixelMax": 8_847_360,
                        "y4mLimitMultiplier": 1,
                    },
                },
                {
                    "id": "kissfft",
                    "name": "KISS FFT",
                    "version": "131.1.0",
                    "license": "BSD-3-Clause",
                    "downloadLocation": (
                        "https://example.test/resdet/tree/" + "1" * 40 + "/lib/kissfft"
                    ),
                    "purl": "pkg:generic/kissfft@131.1.0",
                },
            ],
            "relationships": [
                {"source": "ecm", "type": "CONTAINS", "target": "resdet"},
                {"source": "resdet", "type": "CONTAINS", "target": "kissfft"},
                {"source": "resdet", "type": "STATIC_LINK", "target": "kissfft"},
            ],
        },
        "mcp": {"packages": [], "relationships": []},
    }
}

MCP_DOCKERFILE = "FROM python:3.12-alpine@sha256:{alpine}\nRUN apk upgrade --no-cache\n"

NODE_DIGEST = "a" * 64
PYTHON_DIGEST = "b" * 64
UV_DIGEST = "c" * 64
ALPINE_DIGEST = "d" * 64
SUSE_IMAGE = (
    "registry.opensuse.org/opensuse/tumbleweed@sha256:"
    "c807eabd03acb6f5dfb6a23fd58ed93700d11283a255cd18184f57815e19fc55"
)
SUSE_HEALTHCHECK = (
    "HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 "
    'CMD /opt/venv/bin/python -c "import urllib.request, os; '
    "port = os.environ.get('ECM_PORT', '6100'); "
    "urllib.request.urlopen(f'http://localhost:{port}/api/health')\" || exit 1"
)
SUSE_DOCKERFILE = (ROOT / "docker/native/Dockerfile.suse").read_text(encoding="utf-8")
BUILDKIT_INSTRUCTION_WHITESPACE = (" ", "\t", "\v", "\f", "\r")
BUILDKIT_INSTRUCTION_WHITESPACE_IDS = (
    "space",
    "tab",
    "vertical-tab",
    "form-feed",
    "carriage-return",
)


def _load():
    spec = importlib.util.spec_from_file_location("generate_sbom", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Loaded at import time as well as via the fixture: the repository sweep below
# parametrizes over the committed directories, which is a collection-time
# question and cannot wait for a fixture.
_SBOM = _load()


@pytest.fixture(scope="module")
def sbom():
    return _SBOM


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _expected_namespace(sbom, document: dict, version: str, subject: str) -> str:
    namespace_free = {
        key: value for key, value in document.items() if key != "documentNamespace"
    }
    canonical = json.dumps(
        namespace_free,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{sbom.NAMESPACE_ROOT}/v{version}/{subject}-{fingerprint}"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A minimal repository with the exact manifest shapes the real one uses."""
    _write(tmp_path / "frontend" / "package.json", json.dumps({"version": "9.9.9"}))
    _write(
        tmp_path / "frontend" / "package-lock.json",
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "app", "version": "9.9.9"},
                    "node_modules/@scope/widget": {
                        "version": "1.2.3",
                        "license": "Apache-2.0",
                    },
                    "node_modules/first/node_modules/semver": {
                        "version": "7.8.5",
                        "resolved": "https://registry.npmjs.org/semver/-/semver-7.8.5.tgz",
                        "integrity": "sha512-same-package-bytes",
                        "dev": True,
                        "license": "ISC",
                    },
                    "node_modules/react": {"version": "19.0.0", "license": "MIT"},
                    "node_modules/second/node_modules/semver": {
                        "version": "7.8.5",
                        "resolved": "https://registry.npmjs.org/semver/-/semver-7.8.5.tgz",
                        "integrity": "sha512-same-package-bytes",
                        "dev": True,
                        "license": "ISC",
                    },
                    "node_modules/vite": {"version": "6.0.0", "dev": True},
                },
            }
        ),
    )
    _write(
        tmp_path / "backend" / "requirements.txt",
        "# generated\nfastapi==0.136.1\n    # via -r backend/requirements.in\ncryptography==50.0.0\n",
    )
    _write(tmp_path / "mcp-server" / "requirements.txt", "mcp==1.29.0\npyjwt==2.13.0\n")
    _write(
        tmp_path / "Dockerfile",
        DOCKERFILE.format(node=NODE_DIGEST, python=PYTHON_DIGEST, uv=UV_DIGEST),
    )
    _write(
        tmp_path / "sbom" / "native-dependencies.json",
        json.dumps(NATIVE_DEPENDENCIES),
    )
    _write(tmp_path / "mcp-server" / "Dockerfile", MCP_DOCKERFILE.format(alpine=ALPINE_DIGEST))
    return tmp_path


@pytest.fixture
def generated(sbom, tree: Path) -> Path:
    directory = tree / "sbom" / "v9.9.9"
    sbom.generate(tree, directory, "9.9.9", CREATED)
    return directory


@pytest.fixture
def suse_tree(tree: Path) -> Path:
    _write(tree / "Dockerfile", SUSE_DOCKERFILE)
    shutil.copytree(ROOT / "docker/native", tree / "docker/native")
    shutil.copytree(ROOT / "docker/trust", tree / "docker/trust")
    for name in ("build_native_runtime.py", "collect_native_sources.py"):
        destination = tree / "scripts" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "scripts" / name, destination)
    return tree


# ─── The document itself ───────────────────────────────────────────────


def test_documents_are_spdx_2_3_with_purls_for_every_dependency(sbom, generated):
    document = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    assert document["spdxVersion"] == "SPDX-2.3"
    assert document["dataLicense"] == "CC0-1.0"
    assert document["SPDXID"] == "SPDXRef-DOCUMENT"
    assert document["documentDescribes"] == ["SPDXRef-Package-ecm"]
    locators = {
        ref["referenceLocator"]
        for package in document["packages"]
        for ref in package.get("externalRefs", [])
    }
    assert "pkg:pypi/fastapi@0.136.1" in locators
    assert "pkg:pypi/cryptography@50.0.0" in locators
    assert "pkg:npm/react@19.0.0" in locators
    assert "pkg:npm/vite@6.0.0" in locators
    assert "pkg:github/0x09/resdet@2.4.3" in locators
    assert "pkg:generic/kissfft@131.1.0" in locators


def test_source_built_native_packages_include_licenses_sources_and_relationships(generated):
    document = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    packages = {package["name"]: package for package in document["packages"]}

    assert packages["resdet"]["versionInfo"] == "2.4.3"
    assert packages["resdet"]["licenseDeclared"] == "MIT AND LGPL-2.1-only"
    assert packages["resdet"]["downloadLocation"] == (
        "https://example.test/resdet.tar.gz/" + "1" * 40
    )
    assert packages["KISS FFT"]["versionInfo"] == "131.1.0"
    assert packages["KISS FFT"]["licenseDeclared"] == "BSD-3-Clause"
    assert packages["KISS FFT"]["downloadLocation"].endswith("/lib/kissfft")
    relationships = {
        (item["spdxElementId"], item["relationshipType"], item["relatedSpdxElement"])
        for item in document["relationships"]
    }
    assert ("SPDXRef-Package-ecm", "CONTAINS", "SPDXRef-Package-native-resdet-2.4.3") in relationships
    assert ("SPDXRef-Package-native-resdet-2.4.3", "CONTAINS", "SPDXRef-Package-native-kissfft-131.1.0") in relationships
    assert ("SPDXRef-Package-native-resdet-2.4.3", "STATIC_LINK", "SPDXRef-Package-native-kissfft-131.1.0") in relationships


def test_the_coverage_limit_is_stated_inside_the_document(sbom, generated):
    """A reader who has only the .spdx.json must still learn what it omits."""
    for name in ("ecm.spdx.json", "mcp.spdx.json"):
        document = json.loads((generated / name).read_text(encoding="utf-8"))
        comment = document["creationInfo"]["comment"]
        assert "NOT an image SBOM" in comment
        assert "no subject image digest is asserted" in comment
        assert "Digest-pinned base and build image references are recorded" in comment
        assert "no image digest is asserted" not in comment


def test_the_index_distinguishes_subject_and_dependency_image_digests(sbom, generated):
    index = json.loads((generated / "index.json").read_text(encoding="utf-8"))
    assert index["kind"] == "source-manifest"
    assert index["subject"]["type"] == "source-tree"
    assert "no subject image digest" in index["subject"]["note"]
    coverage = " ".join(index["coverage"]["includes"] + index["coverage"]["excludes"])
    assert "Base and build images referenced by digest" in coverage
    assert "Published subject image digest" in coverage
    assert "Any image digest" not in coverage


def test_base_and_build_image_digests_are_recorded_but_the_subject_has_none(
    sbom, generated
):
    for name in ("ecm.spdx.json", "mcp.spdx.json"):
        document = json.loads((generated / name).read_text(encoding="utf-8"))
        root = next(
            package
            for package in document["packages"]
            if package["SPDXID"] == document["documentDescribes"][0]
        )
        assert "checksums" not in root

        images = [
            package
            for package in document["packages"]
            if any(
                ref["referenceLocator"].startswith("pkg:oci/")
                for ref in package.get("externalRefs", [])
            )
        ]
        assert images
        for package in images:
            assert package["versionInfo"].startswith("sha256:")
            assert package["checksums"] == [
                {
                    "algorithm": "SHA256",
                    "checksumValue": package["versionInfo"].removeprefix("sha256:"),
                }
            ]


def test_a_base_image_used_twice_is_recorded_once_as_the_runtime_base(sbom, generated):
    document = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    slim = [
        package
        for package in document["packages"]
        if package["name"] == "python:3.12-slim"
    ]
    assert len(slim) == 1
    assert slim[0]["versionInfo"] == f"sha256:{PYTHON_DIGEST}"
    assert slim[0]["comment"].startswith("Final base image")
    assert {
        "spdxElementId": "SPDXRef-Package-ecm",
        "relationshipType": "CONTAINS",
        "relatedSpdxElement": slim[0]["SPDXID"],
    } in document["relationships"]


def test_a_copy_from_a_named_build_stage_is_not_an_image(sbom, generated):
    document = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    names = {package["name"] for package in document["packages"]}
    assert "python-builder" not in names
    assert "frontend-builder" not in names
    assert "ghcr.io/astral-sh/uv:latest" in names


def test_exact_duplicate_npm_identity_is_deduplicated_and_ids_are_globally_unique(
    sbom, generated
):
    ecm = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    semver = [package for package in ecm["packages"] if package["name"] == "semver"]
    assert len(semver) == 1

    for name in ("ecm.spdx.json", "mcp.spdx.json"):
        document = json.loads((generated / name).read_text(encoding="utf-8"))
        package_ids = [package["SPDXID"] for package in document["packages"]]
        assert len(package_ids) == len(set(package_ids))


def test_distinct_package_identities_that_normalize_to_one_spdx_id_are_rejected(sbom):
    npm = [
        {
            "name": name,
            "version": "1.0.0",
            "dev": False,
            "license": None,
        }
        for name in ("same.name", "same_name")
    ]
    duplicate_id = "SPDXRef-Package-npm-same.name-1.0.0"

    with pytest.raises(sbom.SbomError, match=duplicate_id):
        sbom.build_document(
            subject="ecm",
            subject_name="enhanced-channel-manager",
            version="9.9.9",
            created=CREATED,
            pypi=[],
            npm=npm,
            images=[],
        )


@pytest.mark.parametrize(
    ("field", "conflicting_value"),
    [
        ("dev", False),
        ("license", "MIT"),
        ("resolved", "https://registry.example/semver-7.8.5.tgz"),
        ("integrity", "sha512-different-package-bytes"),
    ],
)
def test_conflicting_duplicate_npm_identity_is_rejected(sbom, field, conflicting_value):
    metadata = {
        "version": "7.8.5",
        "resolved": "https://registry.npmjs.org/semver/-/semver-7.8.5.tgz",
        "integrity": "sha512-same-package-bytes",
        "dev": True,
        "license": "ISC",
    }
    conflicting = dict(metadata)
    conflicting[field] = conflicting_value

    with pytest.raises(sbom.SbomError, match="conflicting metadata"):
        sbom.parse_lockfile_packages(
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/first/node_modules/semver": metadata,
                    "node_modules/second/node_modules/semver": conflicting,
                },
            },
            "package-lock.json",
        )


def test_scoped_npm_purl_is_canonical(sbom, generated):
    document = json.loads((generated / "ecm.spdx.json").read_text(encoding="utf-8"))
    package = next(
        package for package in document["packages"] if package["name"] == "@scope/widget"
    )
    assert package["externalRefs"] == [
        {
            "referenceCategory": "PACKAGE-MANAGER",
            "referenceType": "purl",
            "referenceLocator": "pkg:npm/%40scope/widget@1.2.3",
        }
    ]


def test_oci_purls_are_canonical_and_use_only_supported_qualifiers(sbom, generated):
    expected = {
        (
            f"pkg:oci/node@sha256:{NODE_DIGEST}"
            "?repository_url=docker.io%2Flibrary%2Fnode&tag=20-alpine"
        ),
        (
            f"pkg:oci/python@sha256:{PYTHON_DIGEST}"
            "?repository_url=docker.io%2Flibrary%2Fpython&tag=3.12-slim"
        ),
        (
            f"pkg:oci/uv@sha256:{UV_DIGEST}"
            "?repository_url=ghcr.io%2Fastral-sh%2Fuv&tag=latest"
        ),
        (
            f"pkg:oci/python@sha256:{ALPINE_DIGEST}"
            "?repository_url=docker.io%2Flibrary%2Fpython&tag=3.12-alpine"
        ),
    }
    actual = set()
    for name in ("ecm.spdx.json", "mcp.spdx.json"):
        document = json.loads((generated / name).read_text(encoding="utf-8"))
        actual.update(
            ref["referenceLocator"]
            for package in document["packages"]
            for ref in package.get("externalRefs", [])
            if ref["referenceLocator"].startswith("pkg:oci/")
        )

    assert actual == expected
    for locator in actual:
        qualifiers = dict(parse_qsl(locator.partition("?")[2]))
        assert set(qualifiers) == {"repository_url", "tag"}


def test_creator_identifies_the_generator_format_version(sbom, generated):
    for name in ("ecm.spdx.json", "mcp.spdx.json"):
        document = json.loads((generated / name).read_text(encoding="utf-8"))
        assert document["creationInfo"]["creators"] == [
            "Tool: scripts/generate_sbom.py-6"
        ]


def test_generation_is_deterministic_for_a_fixed_timestamp(sbom, tree):
    first = sbom.render(tree, "9.9.9", CREATED)
    second = sbom.render(tree, "9.9.9", CREATED)
    assert first == second


def test_document_namespaces_are_content_derived_without_self_reference(sbom, tree):
    rendered = sbom.render(tree, "9.9.9", CREATED)
    namespaces = set()
    for subject in ("ecm", "mcp"):
        document = json.loads(rendered[f"{subject}.spdx.json"])
        expected = _expected_namespace(sbom, document, "9.9.9", subject)
        assert document["documentNamespace"] == expected
        assert "#" not in document["documentNamespace"]
        namespaces.add(document["documentNamespace"])
    assert len(namespaces) == 2


def test_document_namespace_changes_with_content_or_creation_time(sbom, tree):
    original = json.loads(sbom.render(tree, "9.9.9", CREATED)["ecm.spdx.json"])

    _write(
        tree / "backend" / "requirements.txt",
        "fastapi==0.136.2\ncryptography==50.0.0\n",
    )
    changed_content = json.loads(
        sbom.render(tree, "9.9.9", CREATED)["ecm.spdx.json"]
    )
    changed_time = json.loads(
        sbom.render(tree, "9.9.9", "2026-01-02T03:04:06Z")["ecm.spdx.json"]
    )

    assert changed_content["documentNamespace"] != original["documentNamespace"]
    assert changed_time["documentNamespace"] != changed_content["documentNamespace"]


# ─── verify: the mutants it must catch ─────────────────────────────────


def test_verify_passes_on_a_freshly_generated_directory(sbom, tree, generated):
    assert sbom.verify(tree, generated, "9.9.9") == []


def test_a_dependency_edited_without_regenerating_is_caught(sbom, tree, generated):
    """The mutation the gate exists for: a bump that never reached the SBOM."""
    _write(
        tree / "backend" / "requirements.txt",
        "fastapi==0.136.1\ncryptography==49.0.0\n",
    )
    assert sbom.verify(tree, generated, "9.9.9") == ["ecm.spdx.json", "index.json"]


def test_a_native_dependency_omitted_without_regenerating_is_caught(sbom, tree, generated):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    native["subjects"]["ecm"]["packages"].pop()
    native["subjects"]["ecm"]["relationships"] = [
        {"source": "ecm", "type": "CONTAINS", "target": "resdet"}
    ]
    _write(manifest, json.dumps(native))

    with pytest.raises(sbom.SbomError, match="exact native package graph"):
        sbom.verify(tree, generated, "9.9.9")


@pytest.mark.parametrize("package_id", ["resdet", "kissfft"])
def test_each_required_native_package_is_mandatory(sbom, tree, package_id):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    ecm = native["subjects"]["ecm"]
    ecm["packages"] = [item for item in ecm["packages"] if item["id"] != package_id]
    ecm["relationships"] = [
        item for item in ecm["relationships"]
        if item["source"] != package_id and item["target"] != package_id
    ]
    _write(manifest, json.dumps(native))
    with pytest.raises(sbom.SbomError, match="exact native package graph"):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize("edge_index", range(3))
@pytest.mark.parametrize("mutation", ["missing", "reversed"])
def test_each_required_native_edge_is_exact(sbom, tree, edge_index, mutation):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    edges = native["subjects"]["ecm"]["relationships"]
    if mutation == "missing":
        edges.pop(edge_index)
    else:
        edge = edges[edge_index]
        edge["source"], edge["target"] = edge["target"], edge["source"]
    _write(manifest, json.dumps(native))
    with pytest.raises(sbom.SbomError, match="exact native relationship graph"):
        sbom.render(tree, "9.9.9", CREATED)


def test_kissfft_version_is_exact(sbom, tree):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    native["subjects"]["ecm"]["packages"][1]["version"] = "999"
    native["subjects"]["ecm"]["packages"][1]["purl"] = "pkg:generic/kissfft@999"
    _write(manifest, json.dumps(native))
    with pytest.raises(sbom.SbomError, match="exact native package graph"):
        sbom.render(tree, "9.9.9", CREATED)


def test_a_native_relationship_to_an_unknown_package_is_rejected(sbom, tree):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    native["subjects"]["ecm"]["relationships"].append(
        {"source": "resdet", "type": "CONTAINS", "target": "missing"}
    )
    _write(manifest, json.dumps(native))

    with pytest.raises(sbom.SbomError, match="unknown native package"):
        sbom.render(tree, "9.9.9", CREATED)


def test_a_known_subject_missing_from_the_native_manifest_is_rejected(sbom, tree):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    del native["subjects"]["mcp"]
    _write(manifest, json.dumps(native))

    with pytest.raises(sbom.SbomError, match="missing known subject.*mcp"):
        sbom.render(tree, "9.9.9", CREATED)


def test_a_docker_only_resdet_pin_cannot_regenerate_to_green(sbom, tree):
    dockerfile = tree / "Dockerfile"
    dockerfile.write_text(
        dockerfile.read_text(encoding="utf-8").replace(
            "FROM python:3.12-slim@sha256:" + PYTHON_DIGEST + " AS resdet-builder",
            "FROM python:3.12-slim@sha256:" + PYTHON_DIGEST + " AS resdet-builder\nARG RESDET_COMMIT=3" + "3" * 39,
        ),
        encoding="utf-8",
    )

    with pytest.raises(sbom.SbomError, match="resdet-builder|malformed instruction"):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize(
    "marker",
    [
        "ENV CFLAGS=-O0",
        "ARG CC=clang",
        "RUN ./configure --pixel-max=1",
        "RUN make resdet",
        "RUN python /tmp/build_resdet.py --manifest /tmp/native-dependencies.json --work-dir /tmp/resdet-work --output-dir /tmp/resdet-output",
        "COPY replacement /tmp/resdet-output/resdet",
    ],
)
def test_resdet_builder_rejects_decoys_and_overrides(sbom, tree, marker):
    dockerfile = tree / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    insertion = text.index("\nFROM python:3.12-slim@sha256:", text.index("AS resdet-builder"))
    _write(dockerfile, text[:insertion] + "\n" + marker + text[insertion:])
    with pytest.raises(sbom.SbomError, match="resdet-builder"):
        sbom.render(tree, "9.9.9", CREATED)


def test_resdet_builder_command_in_a_comment_is_not_an_invocation(sbom, tree):
    dockerfile = tree / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    command = "RUN apt-get update && apt-get install -y build-essential ca-certificates \\\n    && python /tmp/build_resdet.py --manifest /tmp/native-dependencies.json --work-dir /tmp/resdet-work --output-dir /tmp/resdet-output"
    start = text.index("RUN apt-get update", text.index("AS resdet-builder"))
    end = text.index("\n\nFROM ", start)
    command = text[start:end]
    assert command in text
    _write(dockerfile, text.replace(command, "# " + command.replace("RUN ", "", 1)))
    with pytest.raises(sbom.SbomError, match="resdet-builder|malformed instruction"):
        sbom.render(tree, "9.9.9", CREATED)


def test_final_resdet_cannot_be_replaced_after_fixed_copy(sbom, tree):
    dockerfile = tree / "Dockerfile"
    _write(dockerfile, dockerfile.read_text(encoding="utf-8") + "COPY replacement /usr/local/bin/resdet\n")
    with pytest.raises(sbom.SbomError, match="final resdet artifacts"):
        sbom.render(tree, "9.9.9", CREATED)


def test_reviewed_suse_graph_records_one_runtime_image_and_manifest_native_graph(sbom, suse_tree):
    tree = suse_tree
    rendered = sbom.render(tree, "9.9.9", CREATED)
    document = json.loads(rendered["ecm.spdx.json"])
    suse = [p for p in document["packages"] if p["name"] == "registry.opensuse.org/opensuse/tumbleweed"]
    assert len(suse) == 1
    assert suse[0]["comment"].startswith("Final base image")
    assert not any(p["name"] in {"runtime-base", "resdet-builder"} for p in document["packages"])
    assert {p["name"] for p in document["packages"] if "native-" in p["SPDXID"]} == {
        "resdet", "KISS FFT", "FFmpeg", "gosu",
    }
    directory = tree / "sbom" / "v9.9.9"
    sbom.generate(tree, directory, "9.9.9", CREATED)
    assert sbom.verify(tree, directory, "9.9.9") == []
    assert sbom.audit(directory) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (SUSE_IMAGE, SUSE_IMAGE.split("@")[0]),
        (SUSE_IMAGE, SUSE_IMAGE[:-1] + "0"),
        ("AS runtime-base", "AS Runtime-Base"),
        ("FROM runtime-base AS resdet-builder", "FROM python-builder AS resdet-builder"),
        ("FROM runtime-base\n", "FROM python-builder\n"),
        ("FROM runtime-base AS python-builder", "FROM resdet-builder AS python-builder"),
        ("AS python-builder", "AS runtime-base"),
        ("RUN case", "ENV CFLAGS=-O0\nRUN case"),
        ("RUN case", 'SHELL ["/bin/true"]\nRUN case'),
        ("RUN case", "ARG PATH=/tmp\nRUN case"),
        ("zypper --non-interactive --no-refresh update", "true || zypper --non-interactive --no-refresh update"),
        ("/tmp/runtime-rpms/*.rpm \\\n", "ffmpeg \\\n"),
        ("$(cat /tmp/runtime-packages.txt)", "libxml2-16"),
        ("install --no-recommends gcc", "install --dry-run --no-recommends gcc"),
        ("&& python3.12 /tmp/build_resdet.py", "&& python /tmp/build_resdet.py"),
        ("COPY scripts/generate_sbom.py", "ENV CC=false\nCOPY scripts/generate_sbom.py"),
        ("uv venv --python /usr/bin/python3.12", "uv venv"),
        ("COPY backend/requirements.txt", "ENV PYTHONPATH=/tmp\nCOPY backend/requirements.txt"),
        ("RUN mkdir -p /config", 'SHELL ["/bin/true"]\nRUN mkdir -p /config'),
        ("RUN mkdir -p /config", "ENV LD_PRELOAD=/app/fake.so\nRUN mkdir -p /config"),
        ("RUN mkdir -p /config", "ONBUILD RUN false\nRUN mkdir -p /config"),
        ("ARG GIT_COMMIT=unknown", "ARG PATH=/tmp"),
        ("ENV GIT_COMMIT=$GIT_COMMIT", "ENV GIT_COMMIT=$GIT_COMMIT LD_PRELOAD=/app/fake.so"),
    ],
)
def test_suse_native_contract_rejects_unreviewed_inheritance_and_recipes(sbom, suse_tree, old, new):
    tree = suse_tree
    assert old in SUSE_DOCKERFILE
    _write(tree / "Dockerfile", SUSE_DOCKERFILE.replace(old, new, 1))
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize("extra", [
    "COPY replacement /usr/local/bin/resdet\n",
    "ADD replacement /usr/share/doc/resdet/\n",
    "RUN cp /app/fake /usr/local/bin/resdet\n",
    "ENV LD_PRELOAD=/app/fake.so\n",
    'SHELL ["/bin/true"]\n',
])
def test_suse_final_artifacts_remain_immutable(sbom, suse_tree, extra):
    tree = suse_tree
    _write(tree / "Dockerfile", SUSE_DOCKERFILE + extra)
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize("extra", [
    "VOLUME /usr/local/bin\n",
    'CMD ["/bin/sh"]\n',
    "USER nobody\n",
    "WORKDIR /usr/local/bin\n",
    "LABEL unreviewed=true\n",
    "ARG GIT_COMMIT=unknown\n",
])
def test_suse_suffix_rejects_unreviewed_postcopy_instructions(sbom, suse_tree, extra):
    tree = suse_tree
    _write(tree / "Dockerfile", SUSE_DOCKERFILE + extra)
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize(("old", "new"), [
    ('ENTRYPOINT ["/app/entrypoint.sh"]', 'ENTRYPOINT ["/bin/sh"]'),
    (SUSE_HEALTHCHECK, "HEALTHCHECK NONE"),
    ("CMD /opt/venv/bin/python", "CMD python"),
    ("EXPOSE 6100 6143", "EXPOSE 6100"),
    ("ENV PUID=1000\n", ""),
    ("ENV PUID=1000\nENV PGID=1000", "ENV PGID=1000\nENV PUID=1000"),
    ('ENTRYPOINT ["/app/entrypoint.sh"]\n', ""),
])
def test_suse_suffix_rejects_changed_runtime_defaults(sbom, suse_tree, old, new):
    tree = suse_tree
    if old == SUSE_HEALTHCHECK:
        old = old.replace(" CMD ", " \\\n  CMD ")
    assert old in SUSE_DOCKERFILE
    _write(tree / "Dockerfile", SUSE_DOCKERFILE.replace(old, new, 1))
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize("mutation", ["missing", "before-copy", "after-env", "duplicated"])
def test_suse_suffix_requires_version_assertion_immediately_after_artifacts(sbom, suse_tree, mutation):
    tree = suse_tree
    assertion = next(line for line in SUSE_DOCKERFILE.splitlines() if line.startswith("RUN test "))
    text = SUSE_DOCKERFILE.replace(assertion + "\n", "", 1)
    if mutation == "before-copy":
        marker = "COPY --from=resdet-builder /tmp/resdet-output/resdet"
        text = text.replace(marker, assertion + "\n" + marker, 1)
    elif mutation == "after-env":
        text = text.replace("ENV PUID=1000\n", "ENV PUID=1000\n" + assertion + "\n", 1)
    elif mutation == "duplicated":
        text = SUSE_DOCKERFILE + assertion + "\n"
    _write(tree / "Dockerfile", text)
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


def test_suse_suffix_accepts_ordinary_comments_spacing_and_continuations(sbom, suse_tree):
    tree = suse_tree
    prefix, suffix = SUSE_DOCKERFILE.split("RUN test ", 1)
    suffix = "RUN test " + suffix
    spaced = "\n".join("# ordinary comment\n" + line.replace(" ", " \t ") for line in suffix.splitlines())
    spaced = spaced.replace("HEALTHCHECK \t ", "HEALTHCHECK \\\n    ", 1)
    _write(tree / "Dockerfile", prefix + spaced + "\n")
    sbom.validate_resdet_docker_contract(NATIVE_DEPENDENCIES, (tree / "Dockerfile").read_text(), "Dockerfile")


def test_legacy_debian_recipe_retains_only_its_historical_tail_checks(sbom, tree):
    text = (tree / "Dockerfile").read_text()
    _write(tree / "Dockerfile", text + "VOLUME /usr/local/bin\n")
    # Historical compatibility is not a claim of full legacy tail protection.
    sbom.validate_resdet_docker_contract(NATIVE_DEPENDENCIES, (tree / "Dockerfile").read_text(), "Dockerfile")


def test_suse_build_recipe_cannot_run_before_manifest_copy(sbom, suse_tree):
    tree = suse_tree
    start = SUSE_DOCKERFILE.index("COPY scripts/generate_sbom.py")
    end = SUSE_DOCKERFILE.index("\n\n# Retain exact sources", start)
    copy, run = SUSE_DOCKERFILE[start:end].split("\n", 1)
    _write(tree / "Dockerfile", SUSE_DOCKERFILE[:start] + run + "\n" + copy + SUSE_DOCKERFILE[end:])
    with pytest.raises(sbom.SbomError):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize("stage", [
    "frontend-builder", "native-builder", "runtime-base", "python-builder",
    "resdet-builder", "source-builder",
])
@pytest.mark.parametrize("instruction", [
    "ARG PATH=/tmp", "ENV LD_PRELOAD=/tmp/fake.so", 'SHELL ["/bin/true"]',
    "ONBUILD COPY replacement /usr/local/bin/ffmpeg",
])
def test_suse_every_stage_rejects_injected_build_environment(sbom, stage, instruction):
    marker = f"AS {stage}\n"
    assert marker in SUSE_DOCKERFILE
    mutant = SUSE_DOCKERFILE.replace(marker, marker + instruction + "\n", 1)
    with pytest.raises(sbom.SbomError):
        sbom.validate_resdet_docker_contract(NATIVE_DEPENDENCIES, mutant, "Dockerfile")


@pytest.mark.parametrize(("old", "new"), [
    ("FROM native-builder AS source-builder", "FROM runtime-base AS source-builder"),
    ("--arch \"$arch\"", "--arch amd64"),
    ("python3.12 /tmp/build_native_runtime.py", "echo python3.12 /tmp/build_native_runtime.py"),
    ("COPY scripts/build_native_runtime.py", "COPY replacement"),
    ("COPY docker/native/ /tmp/native/", "COPY docker/other/ /tmp/native/"),
    ("--output-dir /tmp/native-output", "--output-dir /tmp/substitute-output"),
    ("/tmp/native-output/runtime-rpms/", "/tmp/native-output/builder-rpms/"),
    ("/tmp/native-output/runtime-packages.txt", "/tmp/native-output/builder-packages.txt"),
    ("rpm --checksig /tmp/runtime-rpms/*.rpm", "true"),
    ("rpm --import /tmp/packman.asc", "true"),
    ("install --no-recommends /tmp/runtime-rpms/*.rpm", "install --dry-run --no-recommends /tmp/runtime-rpms/*.rpm"),
    ("python312 python312-base shadow", "gcc python312 python312-base shadow"),
    ("if rpm -q \"$package\"; then exit 1; fi;", "true;"),
    ("rpm -qa --qf", "printf --"),
    ("--check --gpgcheck --refresh", "--no-gpgcheck --refresh"),
    ("COPY --from=native-builder /tmp/native-output/root/ /", "COPY replacement /"),
    ("COPY --from=runtime-base /tmp/runtime-inventory.tsv", "COPY --from=native-builder /tmp/runtime-inventory.tsv"),
    ("--inventory /tmp/runtime-inventory.tsv", "--inventory /tmp/builder-inventory.tsv"),
    ("python3.12 /tmp/collect_native_sources.py", "echo python3.12 /tmp/collect_native_sources.py"),
    ("--suse-key /tmp/suse.asc", "--suse-key /tmp/packman.asc"),
    ("--packman-key /tmp/native/packman.asc", "--packman-key /tmp/suse.asc"),
    ("/tmp/native-output/build-output.json", "/tmp/native-output/decoy.json"),
    ("/tmp/native-output/source-files.json", "/tmp/native-output/decoy.json"),
])
def test_suse_native_invocation_provider_and_actual_inventory_are_canonical(sbom, old, new):
    assert old in SUSE_DOCKERFILE
    with pytest.raises(sbom.SbomError):
        sbom.validate_resdet_docker_contract(
            NATIVE_DEPENDENCIES, SUSE_DOCKERFILE.replace(old, new, 1), "Dockerfile"
        )


SOURCE_DELIVERY_COPIES = [
    line for line in SUSE_DOCKERFILE.splitlines()
    if line.startswith("COPY ") and (
        "/usr/share/ecm/sources/" in line or "/usr/share/ecm/provenance/" in line
        or "/usr/share/doc/ecm/python-third-party/" in line
    )
]


@pytest.mark.parametrize("copy", SOURCE_DELIVERY_COPIES)
@pytest.mark.parametrize("mutation", ["missing", "substitute", "duplicate"])
def test_suse_delivers_each_complete_source_tree_once(sbom, copy, mutation):
    replacement = {
        "missing": "", "substitute": copy.replace("COPY ", "COPY replacement ", 1),
        "duplicate": copy + "\n" + copy,
    }[mutation]
    with pytest.raises(sbom.SbomError):
        sbom.validate_resdet_docker_contract(
            NATIVE_DEPENDENCIES, SUSE_DOCKERFILE.replace(copy, replacement, 1), "Dockerfile"
        )


def test_suse_native_source_inputs_are_fingerprinted_and_identities_come_from_manifest(sbom, suse_tree):
    rendered = sbom.render(suse_tree, "9.9.9", CREATED)
    index = json.loads(rendered["index.json"])
    expected = {path.relative_to(suse_tree).as_posix() for path in (suse_tree / "docker/native").rglob("*") if path.is_file()}
    expected.update({"scripts/build_native_runtime.py", "scripts/collect_native_sources.py"})
    expected.update(path.relative_to(suse_tree).as_posix() for path in (suse_tree / "docker/trust").rglob("*") if path.is_file())
    assert expected <= index["sources"].keys()
    for path in expected:
        assert index["sources"][path] == "sha256:" + sbom.sha256_file(suse_tree / path)
    manifest = json.loads((suse_tree / "docker/native/manifest.json").read_text())
    document = json.loads(rendered["ecm.spdx.json"])
    packages = {package["name"]: package for package in document["packages"]}
    for key, name in (("ffmpeg", "FFmpeg"), ("gosu", "gosu")):
        assert packages[name]["versionInfo"] == manifest[key]["version"]
        assert packages[name]["downloadLocation"] == manifest[key]["url"]
        assert packages[name]["checksums"] == [{"algorithm": "SHA256", "checksumValue": manifest[key]["sha256"]}]
    manifest["gosu"]["version"] = "99.99"
    _write(suse_tree / "docker/native/manifest.json", json.dumps(manifest))
    changed = json.loads(sbom.render(suse_tree, "9.9.9", CREATED)["ecm.spdx.json"])
    assert next(p for p in changed["packages"] if p["name"] == "gosu")["versionInfo"] == "99.99"


@pytest.mark.parametrize("path", [
    "docker/native/manifest.json", "docker/native/ffmpeg.args",
    "docker/native/patches/CVE-2026-107696.patch", "docker/native/packman.asc",
    "scripts/build_native_runtime.py", "scripts/collect_native_sources.py",
    "docker/trust/emsign-ecc-root-ca-g3.pem", "docker/trust/README.md",
])
def test_suse_native_input_edits_invalidate_source_sbom(sbom, suse_tree, path):
    directory = suse_tree / "sbom/v9.9.9"
    sbom.generate(suse_tree, directory, "9.9.9", CREATED)
    target = suse_tree / path
    target.write_text(target.read_text() + "\n")
    assert "index.json" in sbom.verify(suse_tree, directory, "9.9.9")


@pytest.mark.parametrize("mutation", ["add", "remove", "symlink"])
def test_suse_native_asset_set_cannot_change_without_invalidating_fingerprint(sbom, suse_tree, mutation):
    directory = suse_tree / "sbom/v9.9.9"
    sbom.generate(suse_tree, directory, "9.9.9", CREATED)
    if mutation == "add":
        _write(suse_tree / "docker/native/new-input.args", "--disable-network\n")
    elif mutation == "remove":
        (suse_tree / "docker/native/README.md").unlink()
    else:
        (suse_tree / "docker/native/alias.args").symlink_to("ffmpeg.args")
        with pytest.raises(sbom.SbomError, match="must not be a symlink"):
            sbom.verify(suse_tree, directory, "9.9.9")
        return
    assert "index.json" in sbom.verify(suse_tree, directory, "9.9.9")


def test_suse_native_manifest_base_must_match_the_reviewed_graph(sbom, suse_tree):
    path = suse_tree / "docker/native/manifest.json"
    manifest = json.loads(path.read_text())
    manifest["base_image"] = SUSE_IMAGE[:-1] + "0"
    _write(path, json.dumps(manifest))
    with pytest.raises(sbom.SbomError, match="reviewed SUSE base"):
        sbom.render(suse_tree, "9.9.9", CREATED)


@pytest.mark.parametrize("mutation", ["missing", "corrupt", "wrong-root", "extra-root", "symlink"])
def test_suse_blacklist_requires_exact_certificate_bytes(sbom, suse_tree, mutation):
    target = suse_tree / "docker/trust/emsign-ecc-root-ca-g3.pem"
    if mutation == "missing":
        target.unlink()
    elif mutation == "corrupt":
        target.write_text("not a certificate\n")
    elif mutation == "wrong-root":
        # A real unaffected G1 certificate must never become the blocklist entry.
        context = ssl.create_default_context(cafile=ROOT / "docker/python-third-party/sources/certifi-2026.10.19-cacert.pem")
        der = next(cert for cert in context.get_ca_certs(binary_form=True) if hashlib.sha256(cert).hexdigest()
                   == "40f6af0346a99aa1cd1d555a4e9cce62c7f9634603ee406615833dc8c8d00367")
        target.write_text(ssl.DER_cert_to_PEM_cert(der))
    elif mutation == "extra-root":
        target.write_text(target.read_text() * 2)
    else:
        original = target.read_bytes()
        target.unlink()
        (suse_tree / "root.pem").write_bytes(original)
        target.symlink_to("../../root.pem")
    with pytest.raises(sbom.SbomError):
        sbom.render(suse_tree, "9.9.9", CREATED)


@pytest.mark.parametrize("text", [
    f"FROM node@sha256:{NODE_DIGEST} AS build\nFROM node@sha256:{NODE_DIGEST} AS build\n",
    f"FROM node@sha256:{NODE_DIGEST} AS Build\nFROM build\n",
    f"FROM node@sha256:{NODE_DIGEST} AS build ignored\nFROM build\n",
    f"FROM node@sha256:{NODE_DIGEST} AS registry.test/evil:latest\nFROM registry.test/evil:latest\n",
    f"FROM node@sha256:{NODE_DIGEST} AS build\nCOPY --from=build /x /x\n",
    f"FROM node@sha256:{NODE_DIGEST}\nCOPY --from=later /x /x\nFROM node@sha256:{NODE_DIGEST} AS later\n",
    f"FROM later AS build\nFROM node@sha256:{NODE_DIGEST} AS later\n",
    f"# escape=`\nFROM node@sha256:{NODE_DIGEST}\n",
])
def test_image_parser_rejects_ambiguous_aliases_and_parser_overrides(sbom, text):
    with pytest.raises(sbom.SbomError):
        sbom.parse_dockerfile_images(text, "Dockerfile")


# Fail-closed policy for BuildKit forms the generic parser does not model
# (bead enhancedchannelmanager-uzt5e, PO decision 2026-11-29): instructions
# and flags are allowlisted, and each form below is refused with an error that
# names it, instead of being accepted without a complete pull inventory.
_STAGE = f"FROM node@sha256:{NODE_DIGEST} AS build\n"
_FLOATING = "busybox:latest"
_PINNED = f"busybox@sha256:{UV_DIGEST}"


@pytest.mark.parametrize(("text", "named"), [
    # A heredoc body is file content, but a line-oriented parser reads its
    # lines as instructions: here it fabricates stage "fake", so the later
    # COPY looks stage-local while BuildKit pulls image "fake" from a registry.
    # The trailing backslash joins the terminator onto a body line, so no bare
    # "EOF" line is left to fail as malformed.
    pytest.param(
        _STAGE + f"RUN <<EOF\nFROM {_PINNED} AS fake\necho \\\nEOF\nFROM build\nCOPY --from=fake /x /x\n",
        "heredoc", id="heredoc-fabricates-stage-alias",
    ),
    pytest.param(_STAGE + "COPY <<EOF /etc/motd\nhello \\\nEOF\n", "heredoc",
                 id="copy-heredoc"),
    pytest.param(_STAGE + "RUN cat <<-'EOF'\nhi \\\nEOF\n", "heredoc", id="quoted-dash-heredoc"),
    # RUN --mount from= pulls an image unless it names an earlier stage.
    pytest.param(_STAGE + f"RUN --mount=type=bind,from={_FLOATING},target=/m true\n",
                 "RUN --mount from=", id="mount-from-floating-image"),
    pytest.param(_STAGE + f"RUN --mount=type=bind,from={_PINNED},target=/m true\n",
                 "RUN --mount from=", id="mount-from-pinned-image"),
    pytest.param(_STAGE + f"RUN --mount=type=cache,target=/c,from={_FLOATING} true\n",
                 "RUN --mount from=", id="cache-mount-from-image"),
    pytest.param(_STAGE + "RUN --mount=type=bind,from=build,target=/m true\n",
                 "RUN --mount from=", id="mount-from-own-stage"),
    pytest.param(_STAGE + f"RUN --mount=from=later,target=/m true\nFROM {_PINNED} AS later\n",
                 "RUN --mount from=", id="mount-from-later-stage"),
    # ONBUILD runs its instruction in a downstream build the SBOM never sees.
    pytest.param(_STAGE + f"ONBUILD COPY --from={_FLOATING} /x /x\n", "ONBUILD",
                 id="onbuild-copy-from-floating"),
    pytest.param(_STAGE + "ONBUILD RUN true\n", "ONBUILD", id="onbuild-run"),
    # ADD fetches URLs and git repositories; nothing pins them.
    pytest.param(_STAGE + "ADD https://example.test/a.tar.gz /a\n", "ADD", id="add-url"),
    pytest.param(_STAGE + "ADD local.txt /local.txt\n", "ADD", id="add-local"),
    pytest.param(_STAGE + "MAINTAINER someone\n", "MAINTAINER", id="unknown-instruction"),
    # Quoted, escaped, split and variable COPY flags: BuildKit unquotes,
    # unescapes, joins and expands them; this parser does not.
    pytest.param(_STAGE + f'COPY --from="{_FLOATING}" /x /x\n', "quote", id="copy-quoted-from-value"),
    pytest.param(_STAGE + f'COPY "--from={_FLOATING}" /x /x\n', "quote", id="copy-quoted-flag"),
    pytest.param(_STAGE + f"COPY '--from={_PINNED}' /x /x\n", "quote", id="copy-single-quoted-flag"),
    pytest.param(_STAGE + f"COPY \\--from={_FLOATING} /x /x\n", "escape", id="copy-escaped-flag"),
    pytest.param(_STAGE + f"COPY --fr\\\nom={_FLOATING} /x /x\n", "--fr", id="copy-flag-split-by-continuation"),
    pytest.param(_STAGE + f"COPY -\\\n-from={_FLOATING} /x /x\n", "'-'", id="copy-dash-split-by-continuation"),
    pytest.param(_STAGE + f"ARG IMG={_PINNED}\nCOPY --from=$IMG /x /x\n", "variable", id="copy-variable-from"),
    pytest.param(_STAGE + f"ARG IMG={_PINNED}\nCOPY --from=${{IMG}} /x /x\n", "variable", id="copy-braced-variable-from"),
    pytest.param(_STAGE + "COPY --parents a /x/\n", "--parents", id="copy-unknown-flag"),
    pytest.param(_STAGE + f"COPY --exclude=*.md --from={_FLOATING} /x /x\n", "--exclude", id="copy-flag-before-from"),
    pytest.param(_STAGE + "RUN --security=insecure true\n", "--security", id="run-unknown-flag"),
    pytest.param(_STAGE + f"RUN --mount=type=bind,from={_FLOATING}\\\n,target=/m true\n", "RUN --mount from=",
                 id="mount-from-split-by-continuation"),
    pytest.param(_STAGE + "WORKDIR --x /app\n", "WORKDIR flag", id="flag-on-flagless-instruction"),
    pytest.param(f"FROM ${{BASE}}\n", "variable", id="from-variable"),
    pytest.param(f'FROM "{_PINNED}"\n', "quote", id="from-quoted"),
])
def test_unsupported_buildkit_forms_fail_closed_with_a_named_error(sbom, text, named):
    with pytest.raises(sbom.SbomError, match="unsupported") as raised:
        sbom.parse_dockerfile_images(text, "Dockerfile")
    assert named in str(raised.value)


def test_reviewed_flags_and_stage_mounts_still_parse(sbom):
    images = sbom.parse_dockerfile_images(
        _STAGE
        + "RUN --network=none --mount=type=bind,source=scripts,target=/s "
          "--mount=type=cache,target=/root/.cache true\n"
        + f"FROM {_PINNED} AS runtime\n"
        + "RUN --mount=type=bind,from=build,target=/b true\n"
        + "COPY --from=build --chown=1000:1000 --chmod=0644 --link /app /app\n"
        + "HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 "
          "CMD wget -q -O - http://localhost/ || exit 1\n"
        + 'ENTRYPOINT ["/bin/sh", "-c", "echo $HOME"]\n',
        "Dockerfile",
    )
    assert [(item["image"], item["role"]) for item in images] == [
        ("busybox", "runtime"), ("node", "base"),
    ]


@pytest.mark.parametrize("path", ["Dockerfile", "mcp-server/Dockerfile"])
def test_the_shipped_dockerfiles_pass_the_fail_closed_policy(sbom, path):
    assert sbom.parse_dockerfile_images((ROOT / path).read_text(), path)


def test_a_manifest_only_resdet_pin_divergence_cannot_regenerate_to_green(sbom, tree):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    native["subjects"]["ecm"]["packages"][0]["build"]["commit"] = "3" * 40
    _write(manifest, json.dumps(native))

    with pytest.raises(sbom.SbomError, match="KISS FFT source does not match"):
        sbom.render(tree, "9.9.9", CREATED)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("relationship_type", "unsupported relationship type"),
        ("duplicate_relationship", "duplicate native relationship"),
        ("duplicate_package_id", "repeats native package id"),
        ("duplicate_spdx_id", "duplicate package SPDXIDs"),
        ("purl", "malformed purl"),
        ("url", "malformed HTTPS URL"),
        ("license", "unsupported SPDX license"),
        ("checksum", "archiveSha256"),
    ],
)
def test_malformed_or_duplicate_native_inventory_is_rejected(sbom, tree, mutation, message):
    manifest = tree / "sbom" / "native-dependencies.json"
    native = json.loads(manifest.read_text(encoding="utf-8"))
    ecm = native["subjects"]["ecm"]
    if mutation == "relationship_type":
        ecm["relationships"][0]["type"] = "INVENTED"
    elif mutation == "duplicate_relationship":
        ecm["relationships"].append(dict(ecm["relationships"][0]))
    elif mutation == "duplicate_package_id":
        ecm["packages"].append(dict(ecm["packages"][0]))
    elif mutation == "duplicate_spdx_id":
        ecm["packages"][1]["id"] = "kissfft_"
        for relationship in ecm["relationships"]:
            if relationship["source"] == "kissfft":
                relationship["source"] = "kissfft_"
            if relationship["target"] == "kissfft":
                relationship["target"] = "kissfft_"
        duplicate = dict(ecm["packages"][1])
        duplicate["id"] = "kissfft."
        duplicate["purl"] = "pkg:generic/kissfft-alt@131.1.0"
        ecm["packages"].append(duplicate)
    elif mutation == "purl":
        ecm["packages"][0]["purl"] = "not a purl"
    elif mutation == "url":
        ecm["packages"][1]["downloadLocation"] = "javascript:alert(1)"
    elif mutation == "license":
        ecm["packages"][0]["license"] = "probably MIT"
    else:
        ecm["packages"][0]["build"]["archiveSha256"] = "not-a-checksum"
    _write(manifest, json.dumps(native))

    with pytest.raises(sbom.SbomError, match=message):
        sbom.render(tree, "9.9.9", CREATED)


def test_a_base_image_repinned_without_regenerating_is_caught(sbom, tree, generated):
    _write(
        tree / "mcp-server" / "Dockerfile",
        MCP_DOCKERFILE.format(alpine="e" * 64),
    )
    assert sbom.verify(tree, generated, "9.9.9") == ["index.json", "mcp.spdx.json"]


def test_a_hand_edited_document_is_caught(sbom, tree, generated):
    target = generated / "mcp.spdx.json"
    target.write_text(
        target.read_text(encoding="utf-8").replace("1.29.0", "1.30.0"), encoding="utf-8"
    )
    assert sbom.verify(tree, generated, "9.9.9") == ["mcp.spdx.json"]


def test_a_deleted_document_is_caught(sbom, tree, generated):
    (generated / "mcp.spdx.json").unlink()
    assert sbom.verify(tree, generated, "9.9.9") == ["mcp.spdx.json"]


def test_an_extra_file_is_caught(sbom, tree, generated):
    (generated / "extra.spdx.json").write_text("{}", encoding="utf-8")
    assert sbom.verify(tree, generated, "9.9.9") == ["extra.spdx.json"]


def test_a_forged_created_stamp_is_caught(sbom, tree, generated):
    """`created` is reused from the index, so moving it desynchronises the documents."""
    index_path = generated / "index.json"
    index_path.write_text(
        index_path.read_text(encoding="utf-8").replace(CREATED, "2030-01-01T00:00:00Z"),
        encoding="utf-8",
    )
    assert sbom.verify(tree, generated, "9.9.9") == [
        "ecm.spdx.json",
        "index.json",
        "mcp.spdx.json",
    ]


def test_a_missing_sbom_directory_fails_closed(sbom, tree):
    with pytest.raises(sbom.SbomError):
        sbom.verify(tree, tree / "sbom" / "v9.9.9", "9.9.9")


def test_an_sbom_cut_for_the_wrong_version_fails_closed(sbom, tree, generated):
    """G6 already pins package.json to the branch; this stops the two diverging."""
    _write(tree / "frontend" / "package.json", json.dumps({"version": "9.9.10"}))
    with pytest.raises(sbom.SbomError):
        sbom.verify(tree, generated, "9.9.9")


# ─── Input shapes that must be rejected rather than guessed at ─────────


def test_an_unpinned_requirement_is_rejected(sbom):
    with pytest.raises(sbom.SbomError):
        sbom.parse_pinned_requirements("fastapi>=0.136\n", "requirements.txt")


def test_an_empty_requirements_file_is_rejected(sbom):
    with pytest.raises(sbom.SbomError):
        sbom.parse_pinned_requirements("# only a comment\n", "requirements.txt")


@pytest.mark.parametrize(
    "instruction_whitespace",
    BUILDKIT_INSTRUCTION_WHITESPACE,
    ids=BUILDKIT_INSTRUCTION_WHITESPACE_IDS,
)
def test_a_floating_base_image_is_rejected_for_every_buildkit_instruction_whitespace(
    sbom, instruction_whitespace
):
    with pytest.raises(sbom.SbomError, match="python:3.12-slim.*floating image reference"):
        sbom.parse_dockerfile_images(
            f"FROM{instruction_whitespace}python:3.12-slim\n", "Dockerfile"
        )


@pytest.mark.parametrize(
    "instruction_whitespace",
    BUILDKIT_INSTRUCTION_WHITESPACE,
    ids=BUILDKIT_INSTRUCTION_WHITESPACE_IDS,
)
def test_a_floating_copy_from_image_is_rejected_for_every_buildkit_instruction_whitespace(
    sbom, instruction_whitespace
):
    with pytest.raises(sbom.SbomError, match="busybox:latest.*floating image reference"):
        sbom.parse_dockerfile_images(
            f"FROM python:3.12-slim@sha256:{PYTHON_DIGEST}\n"
            f"COPY{instruction_whitespace}--from=busybox:latest /x /x\n",
            "Dockerfile",
        )


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    "instruction_whitespace",
    BUILDKIT_INSTRUCTION_WHITESPACE,
    ids=BUILDKIT_INSTRUCTION_WHITESPACE_IDS,
)
def test_pinned_images_and_stage_aliases_work_for_every_buildkit_instruction_whitespace(
    sbom, instruction_whitespace, line_ending
):
    images = sbom.parse_dockerfile_images(
        line_ending.join(
            [
                (
                    f"FROM{instruction_whitespace}node:20-alpine@sha256:{NODE_DIGEST}"
                    f"{instruction_whitespace}AS{instruction_whitespace}build"
                ),
                (
                    f"COPY{instruction_whitespace}--from=busybox:1.36@sha256:{UV_DIGEST}"
                    f"{instruction_whitespace}/bin/x{instruction_whitespace}/bin/x"
                ),
                f"FROM{instruction_whitespace}build",
                (
                    f"COPY{instruction_whitespace}--from=build"
                    f"{instruction_whitespace}/app{instruction_whitespace}/app"
                ),
                "",
            ]
        ),
        "Dockerfile",
    )

    assert images == [
        {
            "image": "busybox:1.36",
            "digest": f"sha256:{UV_DIGEST}",
            "role": "build",
        },
        {
            "image": "node:20-alpine",
            "digest": f"sha256:{NODE_DIGEST}",
            "role": "runtime",
        },
    ]


def test_named_source_context_accounts_for_both_pinned_carrier_images(sbom):
    text = (ROOT / "Dockerfile").read_text()
    # Legacy retained-source contexts still have an exact parser contract, but
    # the refreshed product recipe must not depend on the old source carriers.
    assert not any(item["image"] == "ghcr.io/motwakorb/enhancedchannelmanager"
                   for item in sbom.parse_dockerfile_images(text, "Dockerfile"))
    text += "\nCOPY --from=ecm-native-sources / /legacy-source-fixture/\n"
    images = sbom.parse_dockerfile_images(text, "Dockerfile")
    carriers = [item for item in images if item["image"] == "ghcr.io/motwakorb/enhancedchannelmanager"]
    assert {item["digest"] for item in carriers} == {
        "sha256:13cbcfffff8d5091f857583656b91ed8fe40ad3b472b54f7a67ab50e22846c01",
        "sha256:98722bea0ddb8f7c52398151751b89d4173b775f6612afc5bb75aa133d091d48",
    }
    assert {item["role"] for item in carriers} == {"build"}
    assert next(item for item in images if item["role"] == "runtime")["image"] == "python:3.12-alpine3.24"


def test_current_native_recovery_contract_validates(sbom):
    sbom.validate_native_runtime_docker_contract((ROOT / "Dockerfile").read_text(), "Dockerfile")


@pytest.mark.parametrize("before,after", [
    ("--network=none ", ""),
    ("--require-hashes", ""),
    ("--runtime-inventory /proof/runtime-inventory.json", "--runtime-inventory /tmp/stale.json"),
    ("COPY --from=gnu-sources / /usr/share/ecm/sources/wheel-gnu/\n", ""),
    ("python:3.12-alpine3.24@sha256:", "python:3.12-alpine@sha256:"),
    ("install_alpine_native.py", "echo install_alpine_native.py"),
    ("'busybox>=1.37.0-r32' busybox-binsh", "busybox busybox-binsh"),
])
def test_recovery_does_not_relax_exact_native_docker_contract(sbom, before, after):
    original = (ROOT / "Dockerfile").read_text()
    mutant = original.replace(before, after)
    assert mutant != original, "the dangerous mutant must actually change the recipe"
    with pytest.raises(sbom.SbomError):
        sbom.validate_native_runtime_docker_contract(mutant, "Dockerfile")


def test_a_dockerfile_without_a_from_is_rejected(sbom):
    with pytest.raises(sbom.SbomError):
        sbom.parse_dockerfile_images("RUN true\n", "Dockerfile")


@pytest.mark.parametrize("document", [{"lockfileVersion": 1, "packages": {}}, {}, []])
def test_an_unsupported_lockfile_is_rejected(sbom, document):
    with pytest.raises(sbom.SbomError):
        sbom.parse_lockfile_packages(document, "package-lock.json")


def test_a_lockfile_entry_without_a_version_is_rejected(sbom):
    with pytest.raises(sbom.SbomError):
        sbom.parse_lockfile_packages(
            {"lockfileVersion": 3, "packages": {"node_modules/react": {}}},
            "package-lock.json",
        )


@pytest.mark.parametrize("location", ["", "node_modules/bad"])
@pytest.mark.parametrize("entry", [None, True, 1, "bad", []])
def test_every_lockfile_entry_must_be_an_object(sbom, location, entry):
    with pytest.raises(sbom.SbomError, match=repr(location)):
        sbom.parse_lockfile_packages(
            {
                "lockfileVersion": 3,
                "packages": {
                    location: entry,
                    "node_modules/real": {"version": "2.0.0"},
                },
            },
            "package-lock.json",
        )


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("link", "true"),
        ("dev", 0),
        ("license", None),
        ("resolved", 1),
        ("integrity", []),
        ("name", False),
    ],
)
def test_present_lockfile_metadata_must_have_its_declared_type(sbom, field, invalid):
    with pytest.raises(sbom.SbomError, match=rf"entry 'node_modules/bad'.*{field}"):
        sbom.parse_lockfile_packages(
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/bad": {"version": "1.0.0", field: invalid},
                    "node_modules/real": {"version": "2.0.0"},
                },
            },
            "package-lock.json",
        )


@pytest.mark.parametrize(
    ("location", "entry", "field"),
    [
        ("", {"license": None}, "license"),
        ("node_modules/workspace", {"link": True, "dev": "false"}, "dev"),
    ],
)
def test_root_and_linked_entries_are_validated_before_they_are_skipped(
    sbom, location, entry, field
):
    with pytest.raises(sbom.SbomError, match=rf"entry {location!r}.*{field}"):
        sbom.parse_lockfile_packages(
            {
                "lockfileVersion": 3,
                "packages": {
                    location: entry,
                    "node_modules/real": {"version": "2.0.0"},
                },
            },
            "package-lock.json",
        )


def test_absent_optional_metadata_retains_defaults(sbom):
    packages = sbom.parse_lockfile_packages(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "app", "version": "1.0.0"},
                "node_modules/real": {"version": "2.0.0"},
            },
        },
        "package-lock.json",
    )
    assert packages == [
        {
            "name": "real",
            "version": "2.0.0",
            "dev": False,
            "license": None,
            "resolved": None,
            "integrity": None,
        }
    ]


def test_a_linked_workspace_entry_is_not_inventoried(sbom):
    packages = sbom.parse_lockfile_packages(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"version": "1.0.0"},
                "node_modules/left": {
                    "link": True,
                    "resolved": "packages/left",
                },
                "node_modules/real": {"version": "2.0.0"},
            },
        },
        "package-lock.json",
    )
    assert [package["name"] for package in packages] == ["real"]


# ─── audit: a past release's documents stay checkable without its tree ──


def test_audit_passes_on_a_generated_directory(sbom, generated):
    assert sbom.audit(generated) == []


def test_audit_catches_a_document_edited_after_the_release(sbom, generated):
    target = generated / "ecm.spdx.json"
    target.write_text(
        target.read_text(encoding="utf-8").replace("0.136.1", "0.136.2"), encoding="utf-8"
    )
    assert any("recorded sha256" in problem for problem in sbom.audit(generated))


def test_audit_catches_an_index_rehashed_to_match_a_forged_document(sbom, generated):
    """Recomputing the hash is not enough: the package count must agree too."""
    target = generated / "mcp.spdx.json"
    document = json.loads(target.read_text(encoding="utf-8"))
    document["packages"].pop()
    payload = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    target.write_text(payload, encoding="utf-8")
    index_path = generated / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index["documents"]:
        if entry["path"] == "mcp.spdx.json":
            entry["sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assert any("package count" in problem for problem in sbom.audit(generated))


@pytest.mark.parametrize("mutation", ["omit-package", "omit-edge", "reverse-edge"])
def test_audit_rejects_rehashed_historical_native_graph_mutants(sbom, generated, mutation):
    target = generated / "ecm.spdx.json"
    document = json.loads(target.read_text(encoding="utf-8"))
    if mutation == "omit-package":
        package_id = "SPDXRef-Package-native-kissfft-131.1.0"
        document["packages"] = [item for item in document["packages"] if item["SPDXID"] != package_id]
        document["relationships"] = [
            item for item in document["relationships"]
            if item["spdxElementId"] != package_id and item["relatedSpdxElement"] != package_id
        ]
    else:
        edge = next(item for item in document["relationships"] if item["relationshipType"] == "STATIC_LINK")
        if mutation == "omit-edge":
            document["relationships"].remove(edge)
        else:
            edge["spdxElementId"], edge["relatedSpdxElement"] = edge["relatedSpdxElement"], edge["spdxElementId"]
    payload = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    target.write_text(payload, encoding="utf-8")
    index_path = generated / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    entry = next(item for item in index["documents"] if item["path"] == "ecm.spdx.json")
    entry["sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    entry["packages"] = len(document["packages"])
    entry["relationships"] = len(document["relationships"])
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assert any("native graph" in problem for problem in sbom.audit(generated))


def test_audit_catches_an_unlisted_file(sbom, generated):
    (generated / "smuggled.spdx.json").write_text("{}", encoding="utf-8")
    assert any("not listed in the index" in problem for problem in sbom.audit(generated))


# ─── Release records vs the transient dev snapshot ─────────────────────
#
# Two kinds of directory with opposite lifecycles: release records accumulate
# and are kept forever, the dev snapshot is superseded and there is only ever
# one. `sbom/v0.18.1-0144/` was the second kind sitting in the first kind's
# namespace, so these guards make the distinction structural rather than a
# convention a reader has to know.


@pytest.fixture
def dev_tree(tree: Path) -> Path:
    _write(tree / "frontend" / "package.json", json.dumps({"version": "9.9.9-0001"}))
    return tree


def test_a_dev_build_version_routes_to_the_transient_snapshot_directory(sbom, tree):
    assert sbom.channel_for("9.9.9-0001") == sbom.CHANNEL_DEV
    assert sbom.directory_for(tree, "9.9.9-0001") == tree / "sbom" / "dev"


def test_a_release_version_routes_to_a_permanent_release_directory(sbom, tree):
    assert sbom.channel_for("9.9.9") == sbom.CHANNEL_RELEASE
    assert sbom.directory_for(tree, "9.9.9") == tree / "sbom" / "v9.9.9"


@pytest.mark.parametrize("version", ["9.9.9-rc1", "9.9", "v9.9.9", "9.9.9-12", ""])
def test_an_unrecognised_version_shape_is_rejected_rather_than_defaulted(sbom, version):
    """Both defaults are wrong, so there is no default."""
    with pytest.raises(sbom.SbomError):
        sbom.channel_for(version)


def test_the_index_says_which_kind_of_directory_it_is(sbom, tree, dev_tree):
    release = json.loads(
        sbom.render(tree, "9.9.9", CREATED)["index.json"]
    )
    snapshot = json.loads(
        sbom.render(dev_tree, "9.9.9-0001", CREATED)["index.json"]
    )
    assert (release["channel"], release["permanent"]) == ("release", True)
    assert (snapshot["channel"], snapshot["permanent"]) == ("dev", False)
    assert "not an artifact of record" in snapshot["channelNote"].lower()


def test_audit_catches_a_dev_snapshot_in_the_release_namespace(sbom, dev_tree):
    """The v0.18.1-0144 shape: transient contents under a permanent name."""
    smuggled = dev_tree / "sbom" / "v9.9.9-0001"
    sbom.generate(dev_tree, smuggled, "9.9.9-0001", CREATED)
    assert any("release namespace" in problem for problem in sbom.audit(smuggled))


def test_audit_catches_a_release_directory_named_for_another_version(sbom, tree):
    misnamed = tree / "sbom" / "v9.9.8"
    sbom.generate(tree, misnamed, "9.9.9", CREATED)
    assert any("is named for" in problem for problem in sbom.audit(misnamed))


def test_audit_catches_a_release_index_relabelled_as_a_snapshot(sbom, generated):
    index_path = generated / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index["channel"] = "dev"
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assert any("channel 'dev'" in problem for problem in sbom.audit(generated))


def test_verify_refuses_a_directory_whose_channel_disagrees_with_the_version(sbom, dev_tree):
    """A snapshot cannot be verified as though it were the release record."""
    snapshot = dev_tree / "sbom" / "dev"
    sbom.generate(dev_tree, snapshot, "9.9.9-0001", CREATED)
    with pytest.raises(sbom.SbomError):
        sbom.verify(dev_tree, snapshot, "9.9.9")


def test_a_snapshot_survives_a_build_bump_but_not_a_dependency_change(sbom, dev_tree):
    """The snapshot binds to the manifests, not to the build counter.

    Regenerating on every build-counter bump is a tax that buys nothing. Not
    regenerating on a dependency sweep is exactly what made the 0144 documents
    describe a dependency set that no longer existed, so that must go red.
    """
    snapshot = dev_tree / "sbom" / "dev"
    sbom.generate(dev_tree, snapshot, "9.9.9-0001", CREATED)

    _write(dev_tree / "frontend" / "package.json", json.dumps({"version": "9.9.9-0002"}))
    assert sbom.verify(dev_tree, snapshot, "9.9.9-0002") == []

    _write(
        dev_tree / "backend" / "requirements.txt",
        "fastapi==0.136.1\ncryptography==50.0.1\n",
    )
    assert sbom.verify(dev_tree, snapshot, "9.9.9-0002") == ["ecm.spdx.json", "index.json"]


def test_a_release_tree_cannot_carry_a_dev_snapshot(sbom, dev_tree):
    snapshot = dev_tree / "sbom" / "dev"
    sbom.generate(dev_tree, snapshot, "9.9.9-0001", CREATED)
    _write(dev_tree / "frontend" / "package.json", json.dumps({"version": "9.9.9"}))
    with pytest.raises(sbom.SbomError):
        sbom.verify(dev_tree, snapshot, "9.9.9-0001")


def test_committed_directories_finds_both_kinds(sbom, dev_tree):
    sbom.generate(dev_tree, dev_tree / "sbom" / "dev", "9.9.9-0001", CREATED)
    sbom.generate(dev_tree, dev_tree / "sbom" / "v9.9.8", "9.9.8", CREATED)
    assert [path.name for path in sbom.committed_directories(dev_tree)] == ["v9.9.8", "dev"]


# ─── The real repository ───────────────────────────────────────────────


def _committed_directories() -> list[Path]:
    directories = _SBOM.committed_directories(ROOT)
    assert directories, "committed SBOM discovery derived no cases"
    return directories


def test_the_repository_carries_at_least_one_sbom(sbom):
    assert _committed_directories(), "an SBOM is the artifact of record; none is committed"


@pytest.mark.parametrize("directory", _committed_directories(), ids=lambda path: path.name)
def test_every_committed_sbom_is_internally_consistent(sbom, directory):
    assert sbom.audit(directory) == []


def test_every_committed_document_has_a_unique_content_derived_namespace(sbom):
    namespaces = set()
    for directory in _committed_directories():
        index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
        for entry in index["documents"]:
            document = json.loads(
                (directory / entry["path"]).read_text(encoding="utf-8")
            )
            expected = _expected_namespace(
                sbom,
                document,
                index["version"],
                entry["subject"],
            )
            namespace = document["documentNamespace"]
            assert namespace == expected
            assert namespace not in namespaces
            namespaces.add(namespace)


@pytest.mark.parametrize("directory", _committed_directories(), ids=lambda path: path.name)
def test_every_committed_document_has_unique_ids_and_resolved_relationships(
    sbom, directory
):
    index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    for entry in index["documents"]:
        document = json.loads((directory / entry["path"]).read_text(encoding="utf-8"))
        element_ids = ["SPDXRef-DOCUMENT"] + [
            package["SPDXID"] for package in document["packages"]
        ]
        assert len(element_ids) == len(set(element_ids))
        known = set(element_ids)
        for relationship in document["relationships"]:
            assert relationship["spdxElementId"] in known
            assert relationship["relatedSpdxElement"] in known


def test_the_sbom_for_the_current_version_matches_the_current_tree(sbom):
    """Committed for this version means current, or the inventory is a fiction.

    On `dev` this is the transient snapshot, and what it is held to is
    *manifest* currency, not build-counter currency: `verify` re-derives both
    documents from the tree and byte-compares, so a dependency change goes red
    here while a bare build-counter bump does not. That is deliberate — the
    build counter moves on nearly every PR and re-cutting the inventory each
    time buys nothing, while a dependency sweep landing without a regeneration
    is exactly the drift that made `sbom/v0.18.1-0144/` wrong.

    Release currency is the stricter question and is enforced by the Release Cut
    Gate, which `test_release_cut_gate_enforces_the_sbom` proves is wired up.
    Past releases are historical records of their own cut and covered by `audit`.
    """
    version = sbom.read_version(ROOT)
    directory = sbom.directory_for(ROOT, version)
    if directory.is_dir():
        assert sbom.verify(ROOT, directory, version) == []
    else:
        assert _committed_directories()


def test_current_ecm_sbom_inventories_the_source_built_resdet_stack(sbom):
    version = sbom.read_version(ROOT)
    directory = sbom.directory_for(ROOT, version)
    document = json.loads((directory / "ecm.spdx.json").read_text(encoding="utf-8"))
    packages = {package["name"]: package for package in document["packages"]}

    assert packages["resdet"]["versionInfo"] == "2.4.3"
    assert packages["resdet"]["licenseDeclared"] == "MIT AND LGPL-2.1-only"
    assert packages["KISS FFT"]["versionInfo"] == "131.1.0"
    assert packages["KISS FFT"]["licenseDeclared"] == "BSD-3-Clause"


def test_no_committed_directory_is_a_dev_snapshot_in_the_release_namespace(sbom):
    """`sbom/v0.18.1-0144/` is the failure this exists to make impossible.

    A build-numbered directory under `sbom/vX.Y.Z/` reads as a release record
    and will be quoted as one during an incident, while its contents describe a
    build nobody ever received.
    """
    offenders = [
        path.name
        for path in _committed_directories()
        if path.name != sbom.DEV_DIRNAME and not sbom.RELEASE_VERSION.fullmatch(path.name[1:])
    ]
    assert offenders == [], (
        f"{offenders} name dev builds but sit in the permanent release namespace; "
        f"a transient snapshot belongs in sbom/{sbom.DEV_DIRNAME}/"
    )


def test_release_cut_gate_enforces_the_sbom():
    """The gate step is the enforcement; a test asserting it is present is the guard.

    Without this, deleting the workflow step would leave every SBOM test above
    green while nothing checked the release at all.
    """
    workflow = (ROOT / ".github/workflows/release-cut-gate.yml").read_text(encoding="utf-8")
    assert "scripts/generate_sbom.py verify" in workflow
    assert "G8" in workflow
