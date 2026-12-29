#!/usr/bin/env python3
"""Generate and verify the per-release SPDX 2.3 software bill of materials.

WHAT THIS DOCUMENT IS, AND WHAT IT IS NOT
-----------------------------------------
This is a **source-manifest** SBOM. It is derived from the dependency manifests
in the repository -- ``backend/requirements.txt``, ``frontend/package-lock.json``,
``mcp-server/requirements.txt``, ``sbom/native-dependencies.json``, and the current
native-runtime recipe in ``docker/native/`` -- and from
the digest-pinned base images named in the two Dockerfiles. It is **not** an image
SBOM: it does not enumerate the Debian, Alpine or SUSE packages inside those base
images, and it does not name the published subject image digest, because at
release-cut time no release image exists yet. Digest-pinned base and build image
references are recorded.

That limitation is deliberate and load-bearing, so it is stated in the document
itself (``creationInfo.comment``) as well as here. An SBOM whose coverage is
misunderstood is worse than no SBOM, because it will be believed.

WHY NOT AN IMAGE SBOM (bead enhancedchannelmanager-3t0ht)
---------------------------------------------------------
An image SBOM has to be generated from an image, and the images a release
publishes are built *after* the release branch is frozen: ``build.yml`` runs on
the push to ``main`` that the release PR's merge commit creates. That merge
commit has a different SHA from the release branch tip, and ``Dockerfile`` bakes
``GIT_COMMIT`` into the ECM image as an ``ENV``, so the image built from the
release branch and the image published from ``main`` are guaranteed to have
different digests even though their contents are otherwise identical. Building
on ``release/**`` and inventorying *that* image would therefore commit a
document naming a digest that is not, and never will be, in the registry.

TWO KINDS OF DIRECTORY, SEPARATED BY PATH RATHER THAN BY CONVENTION
-------------------------------------------------------------------
``sbom/vX.Y.Z/`` is a **release record**. Release records accumulate and are kept
forever: when an advisory lands the question is *which shipped versions contain
the affected package*, and that is only answerable if the history is there.

``sbom/dev/`` is a **transient snapshot** of whatever ``dev`` currently carries.
There is at most one, and it is superseded rather than accumulated. It is not an
artifact of record and no released version is described by it.

The two are told apart by the **shape of the version string**, which decides the
path, so they cannot be confused and cannot occupy each other's namespace.
``docs/versioning.md`` §Format: a release drops the ``-BUILD`` suffix, so
``X.Y.Z`` is a release and ``X.Y.Z-NNNN`` is a dev build. ``channel_for`` is the
single place that judgement is made and ``directory_for`` is the single place a
path is derived from it, so ``generate --version 0.18.1-0147`` cannot create a
release directory no matter who types it.

This mattered: ``sbom/v0.18.1-0144/`` was committed for a build number that was
never released, and its contents became wrong when a 60-package dependency sweep
landed one build later. A directory holding an inventory matching nothing that
ever shipped is worse than no directory, because it is the first thing somebody
finds when they go looking during an incident.

BINDING
-------
Because there is no published subject image digest to bind to, this document
binds to what it can actually be checked against: the exact bytes of every
manifest it was derived from. ``sbom/vX.Y.Z/index.json`` records the SHA-256 of
each source manifest, and ``verify`` regenerates the documents from the working
tree and byte-compares them. Editing a requirement without regenerating,
hand-editing a document, or committing a document for the wrong version all fail
the check. The only field carried over from the committed document rather than
recomputed is ``creationInfo.created``, which is a timestamp and cannot be
re-derived; every other byte is re-derived from the tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

SPDX_VERSION = "SPDX-2.3"
DATA_LICENSE = "CC0-1.0"
NOASSERTION = "NOASSERTION"
INDEX_SCHEMA = 1
GENERATOR_FORMAT_VERSION = "6"
NATIVE_DEPENDENCIES_PATH = "sbom/native-dependencies.json"
KNOWN_NATIVE_SUBJECTS = frozenset({"ecm", "mcp"})
ALLOWED_NATIVE_RELATIONSHIPS = frozenset({"CONTAINS", "STATIC_LINK"})
ALLOWED_NATIVE_LICENSES = frozenset({"BSD-3-Clause", "LGPL-2.1-only", "MIT"})
NATIVE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
NATIVE_PURL = re.compile(
    r"^pkg:(?:github|generic)/[A-Za-z0-9._~%+-]+"
    r"(?:/[A-Za-z0-9._~%+-]+)*@[A-Za-z0-9._~%+-]+$"
)
HEX_COMMIT = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_ECM_NATIVE_PACKAGES = {
    "resdet": ("resdet", "2.4.3", "pkg:github/0x09/resdet@2.4.3"),
    "kissfft": ("KISS FFT", "131.1.0", "pkg:generic/kissfft@131.1.0"),
}
REQUIRED_ECM_NATIVE_RELATIONSHIPS = {
    ("ecm", "CONTAINS", "resdet"),
    ("resdet", "CONTAINS", "kissfft"),
    ("resdet", "STATIC_LINK", "kissfft"),
}
RESDET_BUILD_COMMAND = (
    "python /tmp/build_resdet.py --manifest /tmp/native-dependencies.json "
    "--work-dir /tmp/resdet-work --output-dir /tmp/resdet-output"
)
RESDET_BUILD_COPY = (
    "COPY scripts/generate_sbom.py scripts/build_resdet.py "
    "sbom/native-dependencies.json /tmp/"
)
RESDET_BUILDER_RUN = (
    "apt-get update && apt-get install -y --no-install-recommends "
    "build-essential ca-certificates pkg-config && rm -rf /var/lib/apt/lists/* && "
    + RESDET_BUILD_COMMAND
)
NATIVE_RUNTIME_MANIFEST_PATH = "docker/native/manifest.json"
SUSE_BASE_IMAGE = (
    "registry.opensuse.org/opensuse/tumbleweed@sha256:"
    "c807eabd03acb6f5dfb6a23fd58ed93700d11283a255cd18184f57815e19fc55"
)
SUSE_NATIVE_BUILDER_RUN = (
    'case "$(uname -m)" in '
    "x86_64) repository=https://download.opensuse.org/history/20261105/tumbleweed/repo/oss/; metadata=36db62d4ce6887faa6ec09802a5b1311c1e14e075e5d7011fc590ceccbdabbe6 ;; "
    "aarch64) repository=https://download.opensuse.org/ports/aarch64/tumbleweed/repo/oss/; metadata=374a893f64518ff85a66f866d88e0aab77d0fbeb78f83eaa5fe140947a0495ce ;; "
    "*) exit 1 ;; esac && rm -f /etc/zypp/repos.d/*.repo && "
    'zypper --non-interactive addrepo --check --gpgcheck --refresh "$repository" oss && '
    "zypper --non-interactive refresh && "
    'echo "$metadata /var/cache/zypp/raw/oss/repodata/repomd.xml" | sha256sum --check --strict && '
    "zypper --non-interactive --no-refresh install --no-recommends python312-base && "
    'case "$(uname -m)" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; *) exit 1 ;; esac && '
    "python3.12 /tmp/build_native_runtime.py --manifest /tmp/native/manifest.json "
    '--work-dir /tmp/native-work --output-dir /tmp/native-output --arch "$arch" --cache-dir /tmp/native-cache'
)
SUSE_RUNTIME_RUN = (
    'case "$(uname -m)" in '
    "x86_64) repository=https://download.opensuse.org/history/20261105/tumbleweed/repo/oss/; metadata=36db62d4ce6887faa6ec09802a5b1311c1e14e075e5d7011fc590ceccbdabbe6 ;; "
    "aarch64) repository=https://download.opensuse.org/ports/aarch64/tumbleweed/repo/oss/; metadata=374a893f64518ff85a66f866d88e0aab77d0fbeb78f83eaa5fe140947a0495ce ;; "
    "*) exit 1 ;; esac && rm -f /etc/zypp/repos.d/*.repo && "
    'zypper --non-interactive addrepo --check --gpgcheck --refresh "$repository" oss && '
    "zypper --non-interactive refresh && "
    'echo "$metadata /var/cache/zypp/raw/oss/repodata/repomd.xml" | sha256sum --check --strict && '
    "zypper --non-interactive --no-refresh update --no-recommends && "
    "rpm --import /tmp/packman.asc && rpm --checksig /tmp/runtime-rpms/*.rpm && "
    "zypper --non-interactive --no-refresh install --no-recommends /tmp/runtime-rpms/*.rpm "
    "$(cat /tmp/runtime-packages.txt) python312 python312-base shadow coreutils bash "
    "timezone ca-certificates && zypper clean --all"
)
SUSE_RUNTIME_INVENTORY_RUN = (
    "ldconfig && for package in gcc gcc-c++ make go1.26 go1.27 libcjson1 libsndfile1; do "
    'if rpm -q "$package"; then exit 1; fi; done && '
    "rpm -qa --qf '%{NAME}\\t%{VERSION}\\t%{RELEASE}\\t%{ARCH}\\t%{VENDOR}\\t"
    "%{SOURCERPM}\\t%{LICENSE}\\n' > /tmp/runtime-inventory.tsv"
)
SUSE_CA_BLACKLIST_COPY = (
    "docker/trust/emsign-ecc-root-ca-g3.pem "
    "/etc/pki/trust/blocklist/ecm-emsign-ecc-g3.pem"
)
SUSE_CA_BLACKLIST_RUN = (
    'python3.12 -c "import hashlib, ssl; from pathlib import Path; assert '
    "hashlib.sha256(ssl.PEM_cert_to_DER_cert("
    "Path('/etc/pki/trust/blocklist/ecm-emsign-ecc-g3.pem').read_text())).hexdigest() "
    "== '86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b'\" "
    "&& update-ca-certificates"
)
SUSE_SOURCE_BUILDER_RUN = (
    'case "$(uname -m)" in '
    "x86_64) set -- --retained-release-source /tmp/native-cache/93ac0c47def1693d0cf9869269c236d68e6ad9fe7456e1f8f2bb6fdec74f7123 ;; "
    "aarch64) set -- ;; *) exit 1 ;; esac && "
    "rpm -q --qf '%{DESCRIPTION}\\n' gpg-pubkey-29b700a4 > /tmp/suse.asc && "
    "python3.12 /tmp/collect_native_sources.py --inventory /tmp/runtime-inventory.tsv "
    '--arch "$(uname -m)" --out /tmp/rpm-source-output --suse-key /tmp/suse.asc '
    "--packman-key /tmp/native/packman.asc "
    '--native-manifest /tmp/native/manifest.json --native-sources /tmp/native-output/sources "$@"'
)
SUSE_RESDET_BUILDER_RUN = (
    'case "$(uname -m)" in '
    "x86_64) metadata=36db62d4ce6887faa6ec09802a5b1311c1e14e075e5d7011fc590ceccbdabbe6 ;; "
    "aarch64) metadata=374a893f64518ff85a66f866d88e0aab77d0fbeb78f83eaa5fe140947a0495ce ;; "
    "*) exit 1 ;; esac && zypper --non-interactive refresh && "
    'echo "$metadata /var/cache/zypp/raw/oss/repodata/repomd.xml" | sha256sum --check --strict && '
    "zypper --non-interactive --no-refresh install --no-recommends gcc make pkgconf-pkg-config gawk && "
    + RESDET_BUILD_COMMAND.replace("python ", "python3.12 ", 1)
)
RESDET_RUNTIME_ASSERTION = (
    'test "$(resdet -V)" = "$(printf \'resdet version 2.4.3\\n'
    'libresdet version 3.2.0\\nBuilt with image readers: Y4M\')"'
)
SUSE_RESDET_RUNTIME_SUFFIX = [
    ("RUN", RESDET_RUNTIME_ASSERTION),
    ("ENV", "PUID=1000"),
    ("ENV", "PGID=1000"),
    ("ENV", "CONFIG_DIR=/config"),
    ("ENV", "ECM_PORT=6100"),
    ("ENV", "ECM_HTTPS_PORT=6143"),
    ("EXPOSE", "6100 6143"),
    ("HEALTHCHECK", (
        "--interval=30s --timeout=10s --start-period=120s --retries=3 "
        'CMD /opt/venv/bin/python -c "import urllib.request, os; '
        "port = os.environ.get('ECM_PORT', '6100'); "
        "urllib.request.urlopen(f'http://localhost:{port}/api/health')\" || exit 1"
    )),
    ("ENTRYPOINT", '["/app/entrypoint.sh"]'),
]
SUSE_SOURCE_DELIVERY = [
    ("COPY", "--from=source-builder /tmp/rpm-source-output/ /usr/share/ecm/sources/rpm/"),
    ("COPY", "--from=native-builder /tmp/native-output/sources/ /usr/share/ecm/sources/owned/"),
    ("COPY", "--from=native-builder /tmp/native-output/build-output.json /usr/share/ecm/provenance/native-build.json"),
    ("COPY", "--from=native-builder /tmp/native-output/source-files.json /usr/share/ecm/provenance/native-sources.json"),
    ("COPY", "--from=resdet-builder /tmp/resdet-work/resdet.tar.gz /usr/share/ecm/sources/resdet/resdet.tar.gz"),
    ("COPY", "scripts/build_resdet.py scripts/generate_sbom.py sbom/native-dependencies.json /usr/share/ecm/sources/resdet/"),
    ("COPY", "docker/python-third-party/notices/ /usr/share/doc/ecm/python-third-party/"),
    ("COPY", "docker/python-third-party/sources/ /usr/share/ecm/sources/python/"),
    ("COPY", "docker/python-third-party/component-manifest.json docker/python-third-party/SOURCE-AVAILABILITY.txt /usr/share/doc/ecm/python-third-party/"),
    ("COPY", "docker/python-third-party/artifact-index/ /usr/share/doc/ecm/python-third-party/artifact-index/"),
    ("COPY", "docker/trust/ /usr/share/ecm/sources/trust/"),
    ("COPY", "Dockerfile /usr/share/ecm/sources/trust/Dockerfile"),
]

# SPDX 2.3 section 6.5 requires a new namespace when a document is updated.
# Content-addressing the namespace-free document provides that uniqueness while
# remaining reproducible for `verify`.
NAMESPACE_ROOT = "https://github.com/motwakorb/enhancedchannelmanager/sbom"

PINNED_REQUIREMENT = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;#]+)\s*$")
DOCKER_IMAGE_REF = re.compile(
    r"^(?P<image>[^\s@:]+(?::[^\s@]+)?)@(?P<digest>sha256:[0-9a-f]{64})$"
)
DOCKER_INSTRUCTION_WHITESPACE = " \t\v\f\r"
DOCKER_INSTRUCTION_WHITESPACE_PATTERN = r"[\t\v\f\r ]+"

# Policy: the generic Dockerfile parser fails closed on BuildKit forms it
# does not model (bead enhancedchannelmanager-uzt5e). Instructions and
# builder flags are allowlisted; everything else is refused by name rather
# than modelled. None of the allowed instructions or flags can pull an image
# except FROM, COPY --from and RUN --mount from=, which the parser inventories
# or restricts to earlier stages. Refused on purpose:
#   ADD      fetches URLs and git repositories that nothing pins
#   ONBUILD  runs its instruction in a downstream build the SBOM never sees
#   heredocs a line-oriented parser reads the body as instructions, so a body
#            line can fabricate a stage alias that hides an external COPY
#   quotes, escapes and variables in FROM, COPY or flags: BuildKit unquotes,
#            unescapes and expands them, and this parser does not
# Widening either allowlist needs a review of what the addition can pull.
DOCKER_INSTRUCTIONS = frozenset({
    "FROM", "RUN", "COPY", "WORKDIR", "LABEL", "ENV", "EXPOSE", "HEALTHCHECK",
    "ENTRYPOINT", "CMD", "ARG", "USER", "VOLUME", "STOPSIGNAL",
})
DOCKER_INSTRUCTION_FLAGS: dict[str, frozenset[str]] = {
    "COPY": frozenset({"from", "chown", "chmod", "link"}),
    "RUN": frozenset({"mount", "network"}),
    "HEALTHCHECK": frozenset({"interval", "timeout", "start-period", "start-interval", "retries"}),
}
DOCKER_HEREDOC_INSTRUCTIONS = frozenset({"RUN", "COPY"})
DOCKER_LITERAL_INSTRUCTIONS = frozenset({"FROM", "COPY"})
DOCKER_QUOTE_OR_ESCAPE = re.compile(r"[\"'\\]")
SPDX_ID_UNSAFE = re.compile(r"[^A-Za-z0-9.-]")

# docs/versioning.md §Format: `BUILD` is a zero-padded CI build counter used on
# dev builds only, and a release cut drops the `-BUILD` suffix entirely. So the
# version string alone says which kind of directory it belongs in.
CHANNEL_RELEASE = "release"
CHANNEL_DEV = "dev"
DEV_DIRNAME = "dev"
RELEASE_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
DEV_VERSION = re.compile(r"^\d+\.\d+\.\d+-\d{4,}$")

CHANNEL_NOTE = {
    CHANNEL_RELEASE: (
        "Release record. Kept forever alongside every other release, because "
        "answering 'which shipped versions contain this package' requires the "
        "history to be present."
    ),
    CHANNEL_DEV: (
        "Transient snapshot of the dev branch, NOT an artifact of record. There "
        "is at most one and it is superseded rather than accumulated. The "
        "version below names the build this snapshot was taken at, not what dev "
        "carries now; the binding that matters is the source-manifest hashes."
    ),
}

COVERAGE_INCLUDES = (
    "Python distributions pinned in the image's requirements.txt, with versions",
    "npm packages resolved in frontend/package-lock.json, with versions (ECM only)",
    "Direct source-built native dependencies declared in sbom/native-dependencies.json",
    "Base and build images referenced by digest in the Dockerfile",
)
COVERAGE_EXCLUDES = (
    (
        "Operating-system packages inside the base images (apt/apk); the Dockerfiles "
        "also run `apt-get upgrade` / `apk upgrade` at build time, so the installed "
        "OS package set is not derivable from the source tree at all"
    ),
    "Transitive native libraries vendored inside Python wheels",
    "Published subject image digest: no release image exists when this document is cut",
)

CREATION_COMMENT = (
    "Source-manifest SBOM generated by scripts/generate_sbom.py from the "
    "repository's dependency manifests, including direct source-built native "
    "dependencies. It is NOT an image SBOM: the OS package "
    "set inside the digest-pinned base images is not enumerated, and no subject "
    "image digest is asserted. Digest-pinned base and build image references are "
    "recorded. See sbom/README.md for the full coverage statement."
)


class SbomError(ValueError):
    """The tree, the arguments, or a committed document is unusable."""


def _spdx_id(*parts: str) -> str:
    return "SPDXRef-" + "-".join(SPDX_ID_UNSAFE.sub(".", part) for part in parts)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SbomError(f"cannot read {path}: {exc}") from exc


def _read_json(path: Path) -> Any:
    try:
        return json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise SbomError(f"{path} is not valid JSON: {exc.msg}") from exc


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        raise SbomError(f"cannot hash {path}: {exc}") from exc
    return digest.hexdigest()


def parse_pinned_requirements(text: str, source: str) -> list[dict[str, str]]:
    """Return every ``name==version`` pin, rejecting anything unpinned.

    ``uv pip compile`` output is fully pinned by construction. A line that is
    not a pin means the manifest shape changed, and guessing at it would put a
    wrong version in a document people make patching decisions from -- so fail.
    """
    packages: list[dict[str, str]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = PINNED_REQUIREMENT.fullmatch(line)
        if match is None:
            raise SbomError(f"{source} line {number} is not a simple pin: {line!r}")
        packages.append({"name": match["name"], "version": match["version"]})
    if not packages:
        raise SbomError(f"{source} declares no pinned requirements")
    return packages


def parse_lockfile_packages(document: Any, source: str) -> list[dict[str, Any]]:
    """Return every resolved npm package in an npm lockfile v2/v3 ``packages`` map."""
    if not isinstance(document, dict):
        raise SbomError(f"{source} is not a JSON object")
    if document.get("lockfileVersion") not in (2, 3):
        raise SbomError(
            f"{source} has unsupported lockfileVersion "
            f"{document.get('lockfileVersion')!r}; only v2/v3 are understood"
        )
    entries = document.get("packages")
    if not isinstance(entries, dict) or not entries:
        raise SbomError(f"{source} has no 'packages' map")
    packages: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
    for location, entry in entries.items():
        if not isinstance(entry, dict):
            raise SbomError(f"{source} entry {location!r} is not an object")
        for field in ("link", "dev"):
            if field in entry and type(entry[field]) is not bool:
                raise SbomError(
                    f"{source} entry {location!r} field {field!r} must be a boolean"
                )
        for field in ("license", "resolved", "integrity", "name"):
            if field in entry and type(entry[field]) is not str:
                raise SbomError(
                    f"{source} entry {location!r} field {field!r} must be a string"
                )
        if location == "":
            continue
        if entry.get("link") is True:
            continue
        marker = "node_modules/"
        if marker not in location:
            raise SbomError(f"{source} entry {location!r} is not a node_modules path")
        name = entry.get("name") or location[location.rindex(marker) + len(marker) :]
        version = entry.get("version")
        if not isinstance(name, str) or not isinstance(version, str) or not version:
            raise SbomError(f"{source} entry {location!r} has no resolved name/version")
        package = {
            "name": name,
            "version": version,
            "dev": entry.get("dev", False),
            "license": entry.get("license"),
            "resolved": entry.get("resolved"),
            "integrity": entry.get("integrity"),
        }
        identity = (name, version)
        previous = packages.get(identity)
        if previous is not None:
            previous_package, previous_location = previous
            if previous_package != package:
                raise SbomError(
                    f"{source} entries {previous_location!r} and {location!r} resolve "
                    f"duplicate identity {name!r}@{version!r} with conflicting metadata"
                )
            continue
        packages[identity] = (package, location)
    if not packages:
        raise SbomError(f"{source} resolves no packages")
    return [package for package, _location in packages.values()]


def parse_dockerfile_images(text: str, source: str) -> list[dict[str, str]]:
    """Return every digest-pinned image the Dockerfile pulls, runtime last.

    Both ``FROM ref@sha256:...`` and ``COPY --from=ref@sha256:...`` are pulled
    into the build, so both belong in the inventory. An unpinned reference is
    rejected: an SBOM naming a floating tag records nothing verifiable.
    """
    images: dict[tuple[str, str], dict[str, str]] = {}
    stage_base: dict[str, tuple[str, str] | None] = {}
    runtime_key: tuple[str, str] | None = None

    def _record(entry: dict[str, str]) -> tuple[str, str]:
        key = (entry["image"], entry["digest"])
        images.setdefault(key, entry)
        return key

    for stage in _docker_stages(text, source):
        reference, number = stage["base"], stage["line"]
        key = stage_base.get(reference)
        if reference != "scratch" and reference not in stage_base:
            key = _record(_pinned_image(reference, source, number, "base"))
        runtime_key = key
        # Only completed previous stages may be COPY sources (never self/future).
        for instruction, arguments, number in stage["instructions"]:
            if instruction == "RUN":
                # A mount pulls its image like COPY --from does, but this
                # parser does not inventory mounts: earlier stages only.
                for mounted in _run_mount_sources(arguments):
                    if mounted not in stage_base:
                        raise SbomError(
                            f"{source} line {number} has an unsupported RUN --mount from={mounted}; "
                            "only an earlier stage may be mounted, an image mount is not inventoried"
                        )
            if instruction != "COPY" or "--from" not in arguments:
                continue
            match = re.fullmatch(r"--from=(\S+) (?!.*--from)\S+ .+", arguments)
            if match is None:
                raise SbomError(f"{source} line {number} has an unsupported COPY --from")
            reference = match[1]
            if reference == stage["alias"]:
                raise SbomError(f"{source} line {number} copies from its own stage")
            if reference == "ecm-native-sources":
                # This exact named filesystem context is materialized from the
                # two pinned source carriers, not an unpinned runtime image.
                # Account for both build inputs rather than silently skipping it.
                for identity in (
                    "13cbcfffff8d5091f857583656b91ed8fe40ad3b472b54f7a67ab50e22846c01",
                    "98722bea0ddb8f7c52398151751b89d4173b775f6612afc5bb75aa133d091d48",
                ):
                    _record(_pinned_image(
                        "ghcr.io/motwakorb/enhancedchannelmanager@sha256:" + identity,
                        source, number, "build",
                    ))
            elif reference not in stage_base:
                _record(_pinned_image(reference, source, number, "build"))
        if stage["alias"] is not None:
            stage_base[stage["alias"]] = key
    if runtime_key is None:
        raise SbomError(f"{source} has no FROM instruction")
    # An image that is both an intermediate base and the final base is one
    # image; record it once, under the role that describes what ships.
    images[runtime_key]["role"] = "runtime"
    return [images[key] for key in sorted(images)]


def parse_native_dependencies(
    document: Any, subject: str, source: str
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Return explicitly declared source-built packages and SPDX relationships."""
    if not isinstance(document, dict) or not isinstance(document.get("subjects"), dict):
        raise SbomError(f"{source} must contain a 'subjects' object")
    subjects = document["subjects"]
    missing = sorted(KNOWN_NATIVE_SUBJECTS - subjects.keys())
    unexpected = sorted(subjects.keys() - KNOWN_NATIVE_SUBJECTS)
    if missing:
        raise SbomError(f"{source} is missing known subject(s): {', '.join(missing)}")
    if unexpected:
        raise SbomError(f"{source} has unknown subject(s): {', '.join(unexpected)}")
    if subject not in KNOWN_NATIVE_SUBJECTS:
        raise SbomError(f"{source} requested unknown subject {subject!r}")
    subject_entry = subjects[subject]
    if not isinstance(subject_entry, dict):
        raise SbomError(f"{source} subject {subject!r} must be an object")
    if set(subject_entry) != {"packages", "relationships"}:
        raise SbomError(
            f"{source} subject {subject!r} must contain only package and relationship lists"
        )
    packages = subject_entry.get("packages")
    relationships = subject_entry.get("relationships")
    if not isinstance(packages, list) or not isinstance(relationships, list):
        raise SbomError(
            f"{source} subject {subject!r} must contain package and relationship lists"
        )

    required_package_fields = ("id", "name", "version", "license", "purl")
    parsed_packages: list[dict[str, Any]] = []
    aliases = {subject}
    native_spdx_ids: set[str] = set()
    purls: set[str] = set()
    for index, package in enumerate(packages):
        if not isinstance(package, dict):
            raise SbomError(f"{source} {subject} package {index} is not an object")
        for field in required_package_fields:
            if not isinstance(package.get(field), str) or not package[field]:
                raise SbomError(
                    f"{source} {subject} package {index} has no {field!r} string"
                )
        package_id = package["id"]
        if NATIVE_ID.fullmatch(package_id) is None:
            raise SbomError(f"{source} {subject} package {index} has malformed id")
        if any(character.isspace() for character in package["version"]):
            raise SbomError(f"{source} {subject} package {index} has malformed version")
        if package_id in aliases:
            raise SbomError(
                f"{source} {subject} repeats native package id {package_id!r}"
            )
        aliases.add(package_id)
        spdx_id = _spdx_id("Package", "native", package_id, package["version"])
        if spdx_id in native_spdx_ids:
            raise SbomError(f"document has duplicate package SPDXIDs: {spdx_id}")
        native_spdx_ids.add(spdx_id)
        if NATIVE_PURL.fullmatch(package["purl"]) is None:
            raise SbomError(f"{source} {subject} package {index} has malformed purl")
        if not package["purl"].endswith("@" + package["version"]):
            raise SbomError(f"{source} {subject} package {index} purl version does not match")
        if package["purl"] in purls:
            raise SbomError(f"{source} {subject} repeats native package purl")
        purls.add(package["purl"])
        _validate_native_license(package["license"], source, subject, index)

        parsed = {field: package[field] for field in required_package_fields}
        has_build = "build" in package
        expected_fields = set(required_package_fields) | ({"build"} if has_build else {"downloadLocation"})
        if set(package) != expected_fields:
            raise SbomError(f"{source} {subject} package {index} has unexpected or missing fields")
        if has_build:
            build = _parse_native_build(package["build"], source, subject, index)
            parsed["build"] = build
            parsed["downloadLocation"] = build["archiveUrl"]
        else:
            _validate_https_url(package.get("downloadLocation"), source, subject, index)
            parsed["downloadLocation"] = package["downloadLocation"]
        parsed_packages.append(parsed)

    resdet = next((package for package in parsed_packages if package["id"] == "resdet"), None)
    kissfft = next((package for package in parsed_packages if package["id"] == "kissfft"), None)
    if resdet and kissfft and "build" in resdet:
        expected = f"/tree/{resdet['build']['commit']}/lib/kissfft"
        if not kissfft["downloadLocation"].endswith(expected):
            raise SbomError(f"{source} KISS FFT source does not match the resdet build commit")

    parsed_relationships: list[dict[str, str]] = []
    relationship_keys: set[tuple[str, str, str]] = set()
    for index, relationship in enumerate(relationships):
        if not isinstance(relationship, dict):
            raise SbomError(f"{source} {subject} relationship {index} is not an object")
        if set(relationship) != {"source", "type", "target"}:
            raise SbomError(f"{source} {subject} relationship {index} has unexpected fields")
        for field in ("source", "type", "target"):
            if not isinstance(relationship.get(field), str) or not relationship[field]:
                raise SbomError(
                    f"{source} {subject} relationship {index} has no {field!r} string"
                )
        if relationship["type"] not in ALLOWED_NATIVE_RELATIONSHIPS:
            raise SbomError(
                f"{source} {subject} relationship {index} has unsupported relationship type"
            )
        unknown = {
            relationship[endpoint]
            for endpoint in ("source", "target")
            if relationship[endpoint] not in aliases
        }
        if unknown:
            raise SbomError(
                f"{source} {subject} relationship {index} references unknown native "
                f"package(s): {', '.join(sorted(unknown))}"
            )
        parsed = {field: relationship[field] for field in ("source", "type", "target")}
        key = (parsed["source"], parsed["type"], parsed["target"])
        if key in relationship_keys:
            raise SbomError(f"{source} {subject} has duplicate native relationship")
        relationship_keys.add(key)
        parsed_relationships.append(parsed)

    if subject == "ecm":
        identities = {
            package["id"]: (package["name"], package["version"], package["purl"])
            for package in parsed_packages
        }
        if identities != REQUIRED_ECM_NATIVE_PACKAGES:
            raise SbomError(f"{source} ecm does not declare the exact native package graph")
        if relationship_keys != REQUIRED_ECM_NATIVE_RELATIONSHIPS:
            raise SbomError(f"{source} ecm does not declare the exact native relationship graph")
    elif parsed_packages or parsed_relationships:
        raise SbomError(f"{source} mcp native subject must be explicitly empty")
    return parsed_packages, parsed_relationships


def _validate_https_url(value: Any, source: str, subject: str, index: int) -> None:
    if not isinstance(value, str) or not value:
        raise SbomError(f"{source} {subject} package {index} has malformed HTTPS URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(character.isspace() for character in value)
    ):
        raise SbomError(f"{source} {subject} package {index} has malformed HTTPS URL")


def _validate_native_license(value: str, source: str, subject: str, index: int) -> None:
    tokens = value.split(" ")
    if (
        not tokens
        or len(tokens) % 2 == 0
        or any(
            token not in (ALLOWED_NATIVE_LICENSES if position % 2 == 0 else {"AND", "OR"})
            for position, token in enumerate(tokens)
        )
    ):
        raise SbomError(f"{source} {subject} package {index} has unsupported SPDX license")


def _parse_native_build(build: Any, source: str, subject: str, index: int) -> dict[str, Any]:
    fields = {
        "commit",
        "archiveBaseUrl",
        "archiveSha256",
        "pixelMax",
        "y4mLimitMultiplier",
    }
    if not isinstance(build, dict) or set(build) != fields:
        raise SbomError(f"{source} {subject} package {index} has malformed build metadata")
    if not isinstance(build["commit"], str) or HEX_COMMIT.fullmatch(build["commit"]) is None:
        raise SbomError(f"{source} {subject} package {index} has malformed build commit")
    _validate_https_url(build["archiveBaseUrl"], source, subject, index)
    if not isinstance(build["archiveSha256"], str) or SHA256.fullmatch(build["archiveSha256"]) is None:
        raise SbomError(f"{source} {subject} package {index} has malformed archiveSha256")
    if type(build["pixelMax"]) is not int or build["pixelMax"] <= 0:
        raise SbomError(f"{source} {subject} package {index} has malformed pixelMax")
    if build["y4mLimitMultiplier"] != 1:
        raise SbomError(
            f"{source} {subject} package {index} has unsupported y4mLimitMultiplier"
        )
    return {
        **build,
        "archiveUrl": build["archiveBaseUrl"].rstrip("/") + "/" + build["commit"],
    }


def _docker_stages(dockerfile: str, source: str) -> list[dict[str, Any]]:
    logical: list[tuple[int, str]] = []
    pending = ""
    start = 0
    # Docker physical lines end at LF, not at every Unicode whitespace character.
    for number, raw in enumerate(dockerfile.split("\n"), start=1):
        stripped = raw.strip(DOCKER_INSTRUCTION_WHITESPACE)
        if stripped.startswith("#"):
            if re.match(r"#\s*(syntax|escape|check)\s*=", stripped, re.IGNORECASE):
                raise SbomError(f"{source} line {number} has an unreviewed parser directive")
            continue
        if not pending and not stripped:
            continue
        if not pending:
            start = number
        pending += (" " if pending else "") + stripped.removesuffix("\\").strip()
        if stripped.endswith("\\"):
            continue
        logical.append((start, re.sub(DOCKER_INSTRUCTION_WHITESPACE_PATTERN, " ", pending)))
        pending = ""
    if pending:
        raise SbomError(f"{source} line {start} has an unterminated instruction")

    stages: list[dict[str, Any]] = []
    aliases: set[str] = set()
    for number, text in logical:
        match = re.fullmatch(r"(?P<kind>[A-Za-z]+)\s+(?P<args>.+)", text)
        if match is None:
            raise SbomError(f"{source} line {number} has a malformed instruction")
        kind, arguments = match["kind"].upper(), match["args"]
        _reject_unsupported_docker_form(kind, arguments, f"{source} line {number}")
        if kind == "FROM":
            tokens = arguments.split()
            if len(tokens) != 1 and not (len(tokens) == 3 and tokens[1].upper() == "AS"):
                raise SbomError(f"{source} line {number} has an unsupported FROM")
            alias = tokens[2] if len(tokens) == 3 else None
            if alias is not None:
                if re.fullmatch(r"[a-z][a-z0-9_-]*", alias) is None or alias in aliases:
                    raise SbomError(f"{source} line {number} has an ambiguous stage alias")
                aliases.add(alias)
            stages.append({
                "alias": alias, "base": tokens[0], "line": number, "instructions": [],
            })
        elif not stages:
            raise SbomError(f"{source} line {number} precedes the first FROM")
        else:
            stages[-1]["instructions"].append((kind, arguments, number))
    return stages


def _reject_unsupported_docker_form(kind: str, arguments: str, where: str) -> None:
    """Refuse, by name, a form the generic parser cannot inventory faithfully."""
    if kind not in DOCKER_INSTRUCTIONS:
        raise SbomError(
            f"{where} uses unsupported instruction {kind}; the SBOM parser accepts only "
            "reviewed instructions"
        )
    if kind in DOCKER_HEREDOC_INSTRUCTIONS and "<<" in arguments:
        raise SbomError(
            f"{where} has an unsupported {kind} heredoc; its body would be parsed as instructions"
        )
    if kind in DOCKER_LITERAL_INSTRUCTIONS:
        if DOCKER_QUOTE_OR_ESCAPE.search(arguments):
            raise SbomError(f"{where} has an unsupported quote or escape character in {kind} arguments")
        if kind == "FROM" and "$" in arguments:
            raise SbomError(f"{where} has an unsupported variable in FROM")
    allowed = DOCKER_INSTRUCTION_FLAGS.get(kind, frozenset())
    for token in arguments.split():
        if not token.startswith("-"):
            break
        flag = re.fullmatch(r"--([a-z][a-z-]*)(?:=(.*))?", token)
        if flag is None or flag[1] not in allowed:
            raise SbomError(f"{where} has an unsupported {kind} flag {token.split('=', 1)[0]!r}")
        value = flag[2] or ""
        if DOCKER_QUOTE_OR_ESCAPE.search(value):
            raise SbomError(f"{where} has an unsupported quote or escape character in {kind} --{flag[1]}")
        if "$" in value:
            raise SbomError(f"{where} has an unsupported variable in {kind} --{flag[1]}")


def _run_mount_sources(arguments: str) -> list[str]:
    """Return every ``from=`` value of a RUN instruction's ``--mount`` flags."""
    sources = []
    for token in arguments.split():
        if not token.startswith("-"):
            break
        if token.startswith("--mount="):
            for option in token.removeprefix("--mount=").split(","):
                key, _, value = option.partition("=")
                if key == "from":
                    sources.append(value)
    return sources


def _validate_suse_stages(stages: list[dict[str, Any]], source: str) -> None:
    """Freeze instructions as well as inheritance: comments are not enforcement."""
    if [stage["alias"] for stage in stages] != [
        "frontend-builder", "native-builder", "runtime-base", "python-builder",
        "resdet-builder", "source-builder", None,
    ] or [stage["base"] for stage in stages[1:]] != [
        SUSE_BASE_IMAGE, SUSE_BASE_IMAGE, "runtime-base", "runtime-base",
        "native-builder", "runtime-base",
    ]:
        raise SbomError(f"{source} must use the reviewed SUSE seven-stage graph")
    if re.fullmatch(r"node:22-alpine@sha256:[0-9a-f]{64}", stages[0]["base"]) is None:
        raise SbomError(f"{source} frontend-builder requires its reviewed pinned Node base")

    def require(stage_index: int, expected: list[tuple[str, str]]) -> None:
        stage = stages[stage_index]
        if [(kind, args) for kind, args, _line in stage["instructions"]] != expected:
            name = stage["alias"] or "final resdet artifacts and source delivery"
            raise SbomError(f"{source} {name} must contain only the exact reviewed SUSE recipe")

    require(0, [
        ("WORKDIR", "/app/frontend"),
        ("COPY", "frontend/package.json frontend/package-lock.json* ./"),
        ("RUN", "npm ci"), ("ARG", "GIT_COMMIT=unknown"),
        ("ENV", "GIT_COMMIT=$GIT_COMMIT"), ("COPY", "frontend/ ./"),
        ("RUN", "npm run build"),
    ])
    require(1, [
        ("COPY", "scripts/build_native_runtime.py /tmp/build_native_runtime.py"),
        ("COPY", "docker/native/ /tmp/native/"),
        ("COPY", "docker/native-cache/ /tmp/native-cache/"),
        ("RUN", SUSE_NATIVE_BUILDER_RUN),
    ])
    require(2, [
        ("COPY", "--from=native-builder /tmp/native-output/runtime-rpms/ /tmp/runtime-rpms/"),
        ("COPY", "--from=native-builder /tmp/native-output/runtime-packages.txt /tmp/runtime-packages.txt"),
        ("COPY", "--from=native-builder /tmp/native/packman.asc /tmp/packman.asc"),
        ("RUN", SUSE_RUNTIME_RUN),
        ("COPY", SUSE_CA_BLACKLIST_COPY),
        ("RUN", SUSE_CA_BLACKLIST_RUN),
        ("COPY", "--from=native-builder /tmp/native-output/root/ /"),
        ("RUN", SUSE_RUNTIME_INVENTORY_RUN),
    ])
    python = [(kind, args) for kind, args, _line in stages[3]["instructions"]]
    if (
        len(python) != 3
        or python[0][0] != "COPY"
        or re.fullmatch(
            r"--from=ghcr.io/astral-sh/uv:latest@sha256:[0-9a-f]{64} /uv /usr/local/bin/uv",
            python[0][1],
        ) is None
        or python[1:] != [
            ("COPY", "backend/requirements.txt /tmp/requirements.txt"),
            ("RUN", (
                "uv venv --python /usr/bin/python3.12 /opt/venv && uv pip install "
                "--python /opt/venv/bin/python --no-cache -r /tmp/requirements.txt"
            )),
        ]
    ):
        raise SbomError(f"{source} python-builder must use the reviewed Python 3.12 recipe")
    require(4, [
        ("COPY", RESDET_BUILD_COPY.removeprefix("COPY ")),
        ("RUN", SUSE_RESDET_BUILDER_RUN),
    ])
    require(5, [
        ("COPY", "--from=runtime-base /tmp/runtime-inventory.tsv /tmp/runtime-inventory.tsv"),
        ("COPY", "scripts/collect_native_sources.py /tmp/collect_native_sources.py"),
        ("RUN", SUSE_SOURCE_BUILDER_RUN),
    ])
    require(6, [
        ("ARG", "GIT_COMMIT=unknown"), ("ARG", "ECM_VERSION=unknown"),
        ("ARG", "RELEASE_CHANNEL=latest"), ("ENV", "GIT_COMMIT=$GIT_COMMIT"),
        ("ENV", "ECM_VERSION=$ECM_VERSION"), ("ENV", "RELEASE_CHANNEL=$RELEASE_CHANNEL"),
        ("WORKDIR", "/app"),
        ("RUN", "groupadd --gid 1000 appuser && useradd --uid 1000 --gid appuser --create-home --shell /bin/bash appuser"),
        ("COPY", "--from=python-builder /opt/venv /opt/venv"),
        ("ENV", 'PATH="/opt/venv/bin:$PATH"'), ("COPY", "backend/ ./"),
        ("COPY", "--from=frontend-builder /app/frontend/dist ./static"),
        *SUSE_SOURCE_DELIVERY,
        ("RUN", (
            "mkdir -p /config /config/tls /config/uploads/logos /run/ecm && "
            "chown -R appuser:appuser /config /app && chown appuser:appuser /run/ecm && "
            "chmod 700 /run/ecm && chmod 700 /config/tls && "
            "sed -i 's/\\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh"
        )),
        ("COPY", "--from=resdet-builder /tmp/resdet-output/resdet /usr/local/bin/resdet"),
        ("COPY", "--from=resdet-builder /tmp/resdet-output/licenses/ /usr/share/doc/resdet/"),
        *SUSE_RESDET_RUNTIME_SUFFIX,
    ])


# Re-pinned for beads enhancedchannelmanager-6gwju and -f88y3.3. Relative to
# 5b0e07bd...f642b exactly two application-candidate instructions changed:
# the HEALTHCHECK (ECM_PYTHON with the entrypoint's venv default and python3
# fallback, run with -I) and the permissions RUN (entrypoint.sh re-owned
# root:root 0755 after /app is given to appuser). Every other instruction is
# byte-identical.
# Re-pinned for bead enhancedchannelmanager-udo2d. Relative to e6444480...8c7c68
# exactly one instruction changed: the gosu-builder base, golang 1.26.10 ->
# 1.26.11-alpine3.24 (index ecb67f98...), the Go release fixing CVE-2026-97054.
# Re-pinned for bead enhancedchannelmanager-4ba6m. Relative to 7653cdc8...1f81
# exactly one stage base changed: the frontend-builder, node:20-alpine
# (index fb4cd12c...) -> node:22-alpine (index 1314fb30..., Node 22.23.5).
# Every instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-f88y3.6. Relative to df62fea8...d937
# exactly one instruction was inserted: the application-candidate RUN after the
# permissions/pip-check RUN that removes pip (base pip 25.0.1, its ensurepip
# seed wheel and the venv's pip) and runs the base verifier's pinned
# exact-removal check. Every other stage and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-wf6dq.14. Relative to b698e064...b2a
# no instruction changed text and none was added. The frontend-builder drops its
# unused ARG/ENV GIT_COMMIT (vite build reads no such variable), and the
# application-candidate moves its three build-identity ARGs and their ENV from
# the top of the stage to after the ENTRYPOINT, so no RUN or COPY --from follows
# them. Every other stage and the order of every other instruction is unchanged.
# Re-pinned for bead enhancedchannelmanager-m8m42 (cc5fd01a...db63): the
# ffmpeg-builder package RUN added libxml2-dev, because libxml2 became Alpine's
# signed package rather than an owned provider shipped in the security SDK.
# Re-pinned for bead enhancedchannelmanager-fvbx4 (d8665e22...7065), relative to
# cc5fd01a...db63: FFmpeg is Alpine's signed ffmpeg package. The owned-cache,
# jxl-cache, ffmpeg-cache, codec-builder/evidence, jxl-builder/evidence and
# ffmpeg-builder/evidence stages are removed (the m8m42 libxml2-dev instruction
# lived only in ffmpeg-builder); input-preparer no longer copies docker/native;
# the packager drops the three retired component copies and arguments;
# installation-proof and runtime-base add 'ffmpeg>=8.1.4-r0' to an apk add from
# the stable-feed policy; installation-proof copies the Alpine metadata adapter
# to its fixtures instead of the original ARM evidence; and the security-builder
# apk add drops clang22 and compiler-rt, which only the retired Speex capacity
# sanitizer proof used (intermediate pin 8eacb968...016a before that last step).
# Every other stage and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-zazmk.3 (4facd1e7...e1ef), relative
# to d8665e22...7065: nothing in the image needs librsvg any more, so the owned
# security component is removed. The security-cache, security-builder and
# security-evidence stages are gone, and the packager drops its security
# evidence copy and --security-dir argument. Every other stage and instruction
# is byte-identical.
# Re-pinned for bead enhancedchannelmanager-zazmk.1 (c98e0685...0414), relative
# to 4facd1e7...e1ef: BusyBox is Alpine's signed package. The
# busybox-input-preparer, busybox-cache, busybox-builder, busybox-evidence and
# busybox-packages stages are removed; input-preparer no longer copies
# docker/alpine-busybox; runtime-base adds 'busybox>=1.37.0-r32' busybox-binsh
# ssl_client to its stable-feed apk add, drops the owned BusyBox install, probe,
# receipt, source and signing-key copies and the --busybox-packages argument of
# the evidence copier, and no longer copies the BusyBox source-replay plan.
# Every other stage and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-zazmk.5 (15b9b209...9942), relative
# to c98e0685...0414: exactly one instruction changed, the gosu-builder base,
# golang 1.26.11 -> 1.26.12-alpine3.24 (index f473c015...), the Go release
# fixing CVE-2026-97044, -97047, -97048, -97049 and -97053.
# Re-pinned for bead enhancedchannelmanager-zazmk.2 (977dec96...4cbf), relative
# to 15b9b209...9942: Alpine's signed su-exec replaces the owned gosu. The
# gosu-builder (golang base) and gosu-evidence stages are removed; the packager
# drops the gosu evidence copy and --gosu-dir argument; installation-proof drops
# the two gosu identity checks; runtime-base adds 'su-exec>=0.3-r0' to its
# stable-feed apk add; and the application-candidate permissions RUN appends
# the su-exec 1571:1572 and appuser identity checks and `! command -v gosu`.
# Every other stage and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-wf6dq.24 (f8998f2d...a663), relative
# to 977dec96...4cbf: runtime-base declares ARG ECM_ALPINE_UPGRADE_NONCE and its
# upgrade RUN first echoes it, so CI's per-run value makes the `apk upgrade`
# layer, and every layer built on it, run fresh on each build. Every other stage
# and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-bt3p3 (5ad0282e...bba7), relative to
# f8998f2d...a663: a new empty `FROM scratch AS source-cache` stage precedes
# input-preparer, and the native, wheel and GNU input-preparer RUNs each
# bind-mount it read-only at /proof/source-cache and pass --source-cache to
# their preparer. CI overrides the stage with a verified source-input cache;
# without it the stage is empty and the preparers fetch as before. Every other
# stage and instruction is byte-identical.
# Re-pinned for bead enhancedchannelmanager-yoq8i (34829965...d616), relative
# to 5ad0282e...bba7: exactly one instruction changed. The runtime-base
# stable-feed apk add raises 'busybox>=1.37.0-r32' to 'busybox>=1.37.0-r35', the
# first Alpine v3.24 busybox release whose secfixes list CVE-2025-60876. Every
# other stage and instruction is byte-identical.
ALPINE_GRAPH_SHA256 = "348299650e33bdfecdffdd39bfdb3b1cbd429cddac9e8c34f408a7fd4194d616"
ALPINE_RESDET_DOCUMENT_SHA256 = "43b58514faeddd9bc81580c464a9d2097a5079fa7fca644e632b40536c66817e"


def validate_native_runtime_docker_contract(dockerfile: str, source: str) -> None:
    """Publication accepts only the current graph, never historical compatibility."""
    stages = _docker_stages(dockerfile, source)
    parse_dockerfile_images(dockerfile, source)
    _validate_alpine_stages(stages, source)


def validate_historical_suse_docker_contract(dockerfile: str, source: str) -> None:
    """Retained regression fixtures only; not called by publication policy."""
    parse_dockerfile_images(dockerfile, source)
    _validate_suse_stages(_docker_stages(dockerfile, source), source)


def _validate_alpine_stages(stages: list[dict[str, Any]], source: str) -> None:
    # Freeze the complete normalized graph, including all acquisition, signature,
    # offline build, source-delivery and final instructions. No substring-based
    # allowlist or fall-through to historical RPM/source-carrier contracts.
    graph = [
        [stage["base"], stage["alias"], [
            [kind, args] for kind, args, _line in stage["instructions"]
        ]]
        for stage in stages
    ]
    digest = hashlib.sha256(
        json.dumps(graph, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    if digest != ALPINE_GRAPH_SHA256:
        raise SbomError(f"{source} must contain only the exact reviewed Alpine recipe")


def validate_resdet_docker_contract(document: Any, dockerfile: str, source: str) -> None:
    packages, _relationships = parse_native_dependencies(
        document, "ecm", NATIVE_DEPENDENCIES_PATH
    )
    resdet = next((package for package in packages if package["id"] == "resdet"), None)
    if resdet is None or "build" not in resdet:
        raise SbomError(f"{NATIVE_DEPENDENCIES_PATH} has no resdet build metadata")
    stages = _docker_stages(dockerfile, source)
    parse_dockerfile_images(dockerfile, source)
    if any(stage["alias"] == "application-candidate" for stage in stages):
        _validate_alpine_stages(stages, source)
        digest = hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if digest != ALPINE_RESDET_DOCUMENT_SHA256:
            raise SbomError(f"{source} requires the original reviewed resdet/KISS FFT pins")
        return
    # The historical source-manifest fixtures remain reproducible, but no other
    # graph can fall through into that weaker historical tail contract.
    historical = (
        [stage["alias"] for stage in stages]
        == ["frontend-builder", "python-builder", "resdet-builder", None]
        and all(
            re.fullmatch(r"python:3.12-slim@sha256:[0-9a-f]{64}", stage["base"])
            for stage in stages[1:]
        )
        and len({stage["base"] for stage in stages[1:]}) == 1
    )
    if not historical:
        _validate_suse_stages(stages, source)
    builders = [stage for stage in stages if stage["alias"] == "resdet-builder"]
    if len(builders) != 1:
        raise SbomError(f"{source} must source the resdet build pin from {NATIVE_DEPENDENCIES_PATH}")
    instructions = builders[0]["instructions"]
    if [(kind, args) for kind, args, _line in instructions] != [
        ("COPY", RESDET_BUILD_COPY.removeprefix("COPY ")),
        ("RUN", RESDET_BUILDER_RUN if historical else SUSE_RESDET_BUILDER_RUN),
    ]:
        raise SbomError(f"{source} resdet-builder must contain only the fixed dedicated build recipe")

    final_instructions = stages[-1]["instructions"]
    allowed_environment = {
        "GIT_COMMIT=$GIT_COMMIT", "ECM_VERSION=$ECM_VERSION",
        "RELEASE_CHANNEL=$RELEASE_CHANNEL", 'PATH="/opt/venv/bin:$PATH"',
        "PUID=1000", "PGID=1000", "CONFIG_DIR=/config", "ECM_PORT=6100",
        "ECM_HTTPS_PORT=6143",
    }
    for kind, args, _line in final_instructions:
        if (
            kind in {"SHELL", "ONBUILD"}
            or kind == "ENV" and args not in allowed_environment
            or kind == "ARG" and args not in {
                "GIT_COMMIT=unknown", "ECM_VERSION=unknown", "RELEASE_CHANNEL=latest",
            }
        ):
            raise SbomError(f"{source} final resdet artifacts require the reviewed environment")
    binary_copy = "--from=resdet-builder /tmp/resdet-output/resdet /usr/local/bin/resdet"
    notice_copy = "--from=resdet-builder /tmp/resdet-output/licenses/ /usr/share/doc/resdet/"
    artifact_indexes = [
        index for index, (kind, args, _line) in enumerate(final_instructions)
        if kind == "COPY" and args in {binary_copy, notice_copy}
    ]
    if len(artifact_indexes) != 2 or artifact_indexes != list(range(artifact_indexes[0], artifact_indexes[0] + 2)):
        raise SbomError(f"{source} final resdet artifacts must be copied once from the fixed output")
    suffix = final_instructions[artifact_indexes[0] + 2:]
    if not historical:
        if [(kind, args) for kind, args, _line in suffix] != SUSE_RESDET_RUNTIME_SUFFIX:
            raise SbomError(f"{source} final resdet artifacts require the exact reviewed SUSE suffix")
    else:
        # Historical Debian compatibility: this checks file-mutating steps only,
        # not the complete runtime suffix enforced for the reviewed SUSE recipe.
        for kind, args, _line in suffix:
            if kind in {"COPY", "ADD"} or kind == "RUN" and args != RESDET_RUNTIME_ASSERTION:
                raise SbomError(f"{source} final resdet artifacts may not be replaced after copy")
    for index, (kind, args, _line) in enumerate(final_instructions):
        if index < artifact_indexes[0] and kind == "COPY" and (
            args.endswith((" /usr/local/bin/resdet", " /usr/share/doc/resdet/"))
        ):
            raise SbomError(f"{source} final resdet artifacts must have one source")
    build = resdet["build"]
    if build["commit"] in dockerfile or build["archiveSha256"] in dockerfile:
        raise SbomError(f"{source} duplicates the resdet build pin from {NATIVE_DEPENDENCIES_PATH}")


def _pinned_image(reference: str, source: str, line: int, role: str) -> dict[str, str]:
    match = DOCKER_IMAGE_REF.fullmatch(reference)
    if match is None:
        raise SbomError(
            f"{source} line {line} references {reference!r} without a sha256 digest; "
            "an SBOM cannot record a floating image reference"
        )
    return {"image": match["image"], "digest": match["digest"], "role": role}


def _pypi_package(entry: dict[str, str]) -> dict[str, Any]:
    return {
        "SPDXID": _spdx_id("Package", "pypi", entry["name"], entry["version"]),
        "name": entry["name"],
        "versionInfo": entry["version"],
        "downloadLocation": NOASSERTION,
        "filesAnalyzed": False,
        "supplier": NOASSERTION,
        "licenseConcluded": NOASSERTION,
        "licenseDeclared": NOASSERTION,
        "copyrightText": NOASSERTION,
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": f"pkg:pypi/{entry['name']}@{entry['version']}",
            }
        ],
    }


def _npm_package(entry: dict[str, Any]) -> dict[str, Any]:
    declared = entry["license"] or NOASSERTION
    package = {
        "SPDXID": _spdx_id("Package", "npm", entry["name"], entry["version"]),
        "name": entry["name"],
        "versionInfo": entry["version"],
        "downloadLocation": NOASSERTION,
        "filesAnalyzed": False,
        "supplier": NOASSERTION,
        "licenseConcluded": NOASSERTION,
        "licenseDeclared": declared,
        "copyrightText": NOASSERTION,
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": (
                    f"pkg:npm/{quote(entry['name'], safe='/')}"
                    f"@{quote(entry['version'], safe='')}"
                ),
            }
        ],
    }
    if entry["dev"]:
        package["comment"] = "Build-time only; not present in the published image."
    else:
        package["comment"] = (
            "node_modules is not copied into the published image; this package's "
            "code reaches the image only insofar as the bundler emitted it into "
            "/app/static."
        )
    return package


def _image_package(entry: dict[str, str]) -> dict[str, Any]:
    role = {
        "runtime": "Final base image of the published container.",
        "base": "Intermediate build-stage base image; not published.",
        "build": "Pulled during the build to copy a tool out of; not published.",
    }[entry["role"]]
    repository, tag = entry["image"], None
    if ":" in repository.rsplit("/", 1)[-1]:
        repository, tag = repository.rsplit(":", 1)
    first_fragment = repository.split("/", 1)[0]
    if "." not in first_fragment and ":" not in first_fragment and first_fragment != "localhost":
        repository = (
            f"docker.io/{repository}"
            if "/" in repository
            else f"docker.io/library/{repository}"
        )
    repository = repository.lower()
    name = repository.rsplit("/", 1)[-1]
    qualifiers = {"repository_url": repository}
    if tag is not None:
        qualifiers["tag"] = tag
    qualifier_string = "&".join(
        f"{key}={quote(value, safe='')}" for key, value in sorted(qualifiers.items())
    )

    return {
        "SPDXID": _spdx_id("Package", "oci", entry["image"], entry["digest"][7:19]),
        "name": entry["image"],
        "versionInfo": entry["digest"],
        "downloadLocation": NOASSERTION,
        "filesAnalyzed": False,
        "supplier": NOASSERTION,
        "licenseConcluded": NOASSERTION,
        "licenseDeclared": NOASSERTION,
        "copyrightText": NOASSERTION,
        "checksums": [{"algorithm": "SHA256", "checksumValue": entry["digest"][7:]}],
        "comment": (
            f"{role} Its own OS package set is NOT enumerated by this document, "
            "and the Dockerfile applies OS security upgrades on top of it at "
            "build time."
        ),
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": (
                    f"pkg:oci/{quote(name, safe='')}@{entry['digest']}?{qualifier_string}"
                ),
            }
        ],
    }


def _native_package(entry: dict[str, str]) -> dict[str, Any]:
    package = {
        "SPDXID": _spdx_id("Package", "native", entry["id"], entry["version"]),
        "name": entry["name"],
        "versionInfo": entry["version"],
        "downloadLocation": entry["downloadLocation"],
        "filesAnalyzed": False,
        "supplier": NOASSERTION,
        "licenseConcluded": NOASSERTION,
        "licenseDeclared": entry["license"],
        "copyrightText": NOASSERTION,
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": entry["purl"],
            }
        ],
    }
    if "sha256" in entry:
        package["checksums"] = [{"algorithm": "SHA256", "checksumValue": entry["sha256"]}]
    return package


def _alpine_runtime_native_inputs(root: Path, sources: dict[str, str]) -> list[dict[str, str]]:
    """Fingerprint the Alpine build inputs; APK inventories remain image evidence.

    The last owned identity projected here was gosu's, replaced by Alpine's
    su-exec (bead zazmk.2), so the list is empty; resdet's identity comes from
    sbom/native-dependencies.json. The return value stays the contract.
    """
    packages: list[dict[str, str]] = []
    # The owned librsvg build is removed (bead zazmk.3): nothing needs it.
    # FFmpeg and the codec/JPEG XL libraries only ECM's own FFmpeg needed are
    # Alpine packages since bead fvbx4. Their source identities travel with the
    # external APK source delivery, like every other packaged APK; the
    # historical SUSE recipe in docker/native is no Alpine build input.
    # BusyBox is Alpine's signed package since bead zazmk.1, and su-exec
    # replaces the owned gosu build since bead zazmk.2; their source
    # identities travel with the external APK source delivery as well. resdet,
    # the last owned build, is projected from sbom/native-dependencies.json.
    for relative in ("docker/alpine-native", "docker/trust"):
        base = root / relative
        if base.is_symlink():
            raise SbomError(f"native source input must not be a symlink: {base}")
        for path in sorted(base.rglob("*")):
            if path.is_symlink():
                raise SbomError(f"native source input must not be a symlink: {path}")
            if path.is_file():
                sources[path.relative_to(root).as_posix()] = sha256_file(path)
    # The input recipe copies scripts/ as a whole: fingerprint every copied
    # Python helper, not only the four entrypoints visible in its RUN lines.
    for path in sorted((root / "scripts").glob("*.py")):
        if path.is_symlink():
            raise SbomError(f"native source input must not be a symlink: {path}")
        sources[path.relative_to(root).as_posix()] = sha256_file(path)
    retained = root / "scripts/retained"
    if retained.is_symlink():
        raise SbomError(
            f"retained verification directory must not be a symlink: {retained}"
        )
    for path in sorted(retained.glob("*")):
        if path.is_symlink() or not path.is_file():
            raise SbomError(f"regular retained verification input required: {path}")
        sources[path.relative_to(root).as_posix()] = sha256_file(path)
    return packages


def _runtime_native_inputs(root: Path, sources: dict[str, str]) -> list[dict[str, str]]:
    """Project identities from the builder's existing manifest, not a second lock."""
    manifest = _read_json(root / NATIVE_RUNTIME_MANIFEST_PATH)
    if not isinstance(manifest, dict) or manifest.get("base_image") != SUSE_BASE_IMAGE:
        raise SbomError(f"{NATIVE_RUNTIME_MANIFEST_PATH} does not match the reviewed SUSE base")
    packages = []
    for key, name, purl in (
        ("ffmpeg", "FFmpeg", "pkg:generic/ffmpeg"),
        ("gosu", "gosu", "pkg:github/tianon/gosu"),
    ):
        entry = manifest.get(key)
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("version"), str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", entry["version"]) is None
            or not isinstance(entry.get("sha256"), str)
            or SHA256.fullmatch(entry["sha256"]) is None
        ):
            raise SbomError(f"{NATIVE_RUNTIME_MANIFEST_PATH} has malformed {key} identity")
        _validate_https_url(entry.get("url"), NATIVE_RUNTIME_MANIFEST_PATH, "ecm", 0)
        packages.append({
            "id": key, "name": name, "version": entry["version"],
            # This manifest pins source identities, not SPDX license conclusions.
            "purl": f"{purl}@{entry['version']}", "license": NOASSERTION,
            "downloadLocation": entry["url"], "sha256": entry["sha256"],
        })
    for directory in ("docker/native", "docker/trust"):
        native_root = root / directory
        if native_root.is_symlink():
            raise SbomError(f"native source input must not be a symlink: {native_root}")
        for path in sorted(native_root.rglob("*")):
            if path.is_symlink():
                raise SbomError(f"native source input must not be a symlink: {path}")
            if path.is_file():
                sources[path.relative_to(root).as_posix()] = sha256_file(path)
    certificate = _read_text(root / "docker/trust/emsign-ecc-root-ca-g3.pem")
    try:
        der = ssl.PEM_cert_to_DER_cert(certificate)
    except ValueError as exc:
        raise SbomError("SUSE blacklist requires the exact compromised G3 certificate") from exc
    if (
        certificate.count("-----BEGIN CERTIFICATE-----") != 1
        or hashlib.sha256(der).hexdigest()
        != "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"
    ):
        raise SbomError("SUSE blacklist requires the exact compromised G3 certificate")
    for relative in ("scripts/build_native_runtime.py", "scripts/collect_native_sources.py"):
        path = root / relative
        if path.is_symlink():
            raise SbomError(f"native source input must not be a symlink: {path}")
        sources[relative] = sha256_file(path)
    return packages


def _relationship(source: str, kind: str, target: str) -> dict[str, str]:
    return {
        "spdxElementId": source,
        "relationshipType": kind,
        "relatedSpdxElement": target,
    }


def build_document(
    *,
    subject: str,
    subject_name: str,
    version: str,
    created: str,
    pypi: list[dict[str, str]],
    npm: list[dict[str, Any]],
    images: list[dict[str, str]],
    native_packages: list[dict[str, Any]] | None = None,
    native_relationships: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    root_id = _spdx_id("Package", subject)
    packages: list[dict[str, Any]] = [
        {
            "SPDXID": root_id,
            "name": subject_name,
            "versionInfo": version,
            "downloadLocation": NOASSERTION,
            "filesAnalyzed": False,
            "supplier": NOASSERTION,
            "licenseConcluded": NOASSERTION,
            "licenseDeclared": NOASSERTION,
            "copyrightText": NOASSERTION,
            "primaryPackagePurpose": "CONTAINER",
        }
    ]
    relationships: list[dict[str, str]] = [
        _relationship("SPDXRef-DOCUMENT", "DESCRIBES", root_id)
    ]

    for entry in images:
        package = _image_package(entry)
        packages.append(package)
        kind = "CONTAINS" if entry["role"] == "runtime" else "BUILD_DEPENDENCY_OF"
        if kind == "CONTAINS":
            relationships.append(_relationship(root_id, "CONTAINS", package["SPDXID"]))
        else:
            relationships.append(_relationship(package["SPDXID"], kind, root_id))

    for entry in pypi:
        package = _pypi_package(entry)
        packages.append(package)
        relationships.append(
            _relationship(package["SPDXID"], "RUNTIME_DEPENDENCY_OF", root_id)
        )

    for entry in npm:
        package = _npm_package(entry)
        packages.append(package)
        kind = "DEV_DEPENDENCY_OF" if entry["dev"] else "BUILD_DEPENDENCY_OF"
        relationships.append(_relationship(package["SPDXID"], kind, root_id))

    native_ids = {subject: root_id}
    for entry in native_packages or []:
        package = _native_package(entry)
        packages.append(package)
        native_ids[entry["id"]] = package["SPDXID"]
    for entry in native_relationships or []:
        relationships.append(
            _relationship(
                native_ids[entry["source"]],
                entry["type"],
                native_ids[entry["target"]],
            )
        )

    package_ids = [package["SPDXID"] for package in packages]
    duplicate_ids = sorted(
        package_id for package_id in set(package_ids) if package_ids.count(package_id) > 1
    )
    if duplicate_ids:
        raise SbomError(f"document has duplicate package SPDXIDs: {', '.join(duplicate_ids)}")

    packages[1:] = sorted(packages[1:], key=lambda item: item["SPDXID"])
    relationships[1:] = sorted(
        relationships[1:],
        key=lambda item: (item["relationshipType"], item["spdxElementId"]),
    )
    document = {
        "spdxVersion": SPDX_VERSION,
        "dataLicense": DATA_LICENSE,
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"{subject}-{version}",
        "documentNamespace": "",
        "creationInfo": {
            "created": created,
            "creators": [
                f"Tool: scripts/generate_sbom.py-{GENERATOR_FORMAT_VERSION}"
            ],
            "comment": CREATION_COMMENT,
        },
        "documentDescribes": [root_id],
        "packages": packages,
        "relationships": relationships,
    }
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
    document["documentNamespace"] = (
        f"{NAMESPACE_ROOT}/v{version}/{subject}-{fingerprint}"
    )
    return document


SUBJECTS = {
    "ecm": {
        "subject_name": "enhanced-channel-manager",
        "dockerfile": "Dockerfile",
        "requirements": "backend/requirements.txt",
        "lockfile": "frontend/package-lock.json",
    },
    "mcp": {
        "subject_name": "enhanced-channel-manager-mcp",
        "dockerfile": "mcp-server/Dockerfile",
        "requirements": "mcp-server/requirements.txt",
        "lockfile": None,
    },
}


def read_version(root: Path) -> str:
    document = _read_json(root / "frontend" / "package.json")
    version = document.get("version") if isinstance(document, dict) else None
    if not isinstance(version, str) or not version:
        raise SbomError("frontend/package.json has no version string")
    return version


def channel_for(version: str) -> str:
    """Return the channel a version string belongs to, or reject the string.

    This is the *only* place the release/dev judgement is made. An unrecognised
    shape is rejected rather than defaulted, because both defaults are wrong:
    calling a dev build a release puts a transient snapshot in the permanent
    namespace (which is how ``sbom/v0.18.1-0144/`` happened), and calling a
    release a dev build silently declines to keep the record that matters.
    """
    if RELEASE_VERSION.fullmatch(version):
        return CHANNEL_RELEASE
    if DEV_VERSION.fullmatch(version):
        return CHANNEL_DEV
    raise SbomError(
        f"{version!r} is neither a release version (X.Y.Z) nor a dev build "
        "(X.Y.Z-NNNN); see docs/versioning.md"
    )


def directory_for(root: Path, version: str) -> Path:
    """Return the directory a version's SBOM belongs in, derived from its channel."""
    if channel_for(version) == CHANNEL_DEV:
        return root / "sbom" / DEV_DIRNAME
    return root / "sbom" / f"v{version}"


def committed_directories(root: Path) -> list[Path]:
    """Return every SBOM directory in the tree: the release records and the snapshot.

    One definition, used by both ``audit --all`` and the repository tests, so a
    directory cannot be audited by one and skipped by the other.
    """
    sbom_root = root / "sbom"
    if not sbom_root.is_dir():
        return []
    found = sorted(path for path in sbom_root.glob("v*") if path.is_dir())
    snapshot = sbom_root / DEV_DIRNAME
    if snapshot.is_dir():
        found.append(snapshot)
    return found


def render(root: Path, version: str, created: str) -> dict[str, Any]:
    """Return ``{relative path: serialized bytes}`` for the whole SBOM directory."""
    sources: dict[str, str] = {}
    documents: dict[str, dict[str, Any]] = {}
    native_document = _read_json(root / NATIVE_DEPENDENCIES_PATH)
    sources[NATIVE_DEPENDENCIES_PATH] = sha256_file(root / NATIVE_DEPENDENCIES_PATH)
    dockerfile = _read_text(root / "Dockerfile")
    validate_resdet_docker_contract(native_document, dockerfile, "Dockerfile")
    runtime_packages = (
        _alpine_runtime_native_inputs(root, sources)
        if any(stage["alias"] == "application-candidate" for stage in _docker_stages(dockerfile, "Dockerfile"))
        else _runtime_native_inputs(root, sources)
        if any(stage["alias"] == "native-builder" for stage in _docker_stages(dockerfile, "Dockerfile"))
        else []
    )

    for subject, spec in SUBJECTS.items():
        requirements_path = spec["requirements"]
        dockerfile_path = spec["dockerfile"]
        pypi = parse_pinned_requirements(
            _read_text(root / requirements_path), requirements_path
        )
        images = parse_dockerfile_images(_read_text(root / dockerfile_path), dockerfile_path)
        sources[requirements_path] = sha256_file(root / requirements_path)
        sources[dockerfile_path] = sha256_file(root / dockerfile_path)
        npm: list[dict[str, Any]] = []
        if spec["lockfile"]:
            npm = parse_lockfile_packages(
                _read_json(root / spec["lockfile"]), spec["lockfile"]
            )
            sources[spec["lockfile"]] = sha256_file(root / spec["lockfile"])
        native_packages, native_relationships = parse_native_dependencies(
            native_document, subject, NATIVE_DEPENDENCIES_PATH
        )
        if subject == "ecm":
            native_packages.extend(runtime_packages)
            native_relationships.extend(
                {"source": "ecm", "type": "CONTAINS", "target": package["id"]}
                for package in runtime_packages
            )
        documents[subject] = build_document(
            subject=subject,
            subject_name=spec["subject_name"],
            version=version,
            created=created,
            pypi=pypi,
            npm=npm,
            images=images,
            native_packages=native_packages,
            native_relationships=native_relationships,
        )

    rendered: dict[str, str] = {
        f"{subject}.spdx.json": _serialize(document)
        for subject, document in documents.items()
    }
    channel = channel_for(version)
    document_native_graph = {}
    for subject, document in documents.items():
        native_ids = {
            package["SPDXID"]
            for package in document["packages"]
            if package["SPDXID"].startswith("SPDXRef-Package-native-")
        }
        document_native_graph[subject] = {
            "packages": sorted(native_ids),
            "relationships": sorted(
                (
                    relationship["spdxElementId"],
                    relationship["relationshipType"],
                    relationship["relatedSpdxElement"],
                )
                for relationship in document["relationships"]
                if relationship["spdxElementId"] in native_ids
                or relationship["relatedSpdxElement"] in native_ids
            ),
        }
    index = {
        "schema": INDEX_SCHEMA,
        "version": version,
        "created": created,
        "kind": "source-manifest",
        "channel": channel,
        "permanent": channel == CHANNEL_RELEASE,
        "channelNote": CHANNEL_NOTE[channel],
        "subject": {
            "type": "source-tree",
            "note": (
                "These documents describe the dependency manifests of the release "
                "source tree. They do NOT describe a container image and assert no "
                "subject image digest. Digest-pinned base and build image references "
                "are recorded; see sbom/README.md."
            ),
        },
        "coverage": {
            "includes": list(COVERAGE_INCLUDES) + ([
                 ("Source-built native identities from the active runtime recipes; "
                  "native recipe assets and copied Python build/source helpers are fingerprinted"),
            ] if runtime_packages else []),
            "excludes": ([
                 ("Operating-system packages resolved at build time by the distribution package manager are not "
                 "enumerated by this source-manifest SBOM; use the runtime image inventory"),
                *COVERAGE_EXCLUDES[1:],
            ] if runtime_packages else list(COVERAGE_EXCLUDES)),
        },
        "sources": {path: f"sha256:{digest}" for path, digest in sorted(sources.items())},
        "documents": [
            {
                "path": name,
                "subject": name.split(".", 1)[0],
                "packages": len(documents[name.split(".", 1)[0]]["packages"]),
                "relationships": len(documents[name.split(".", 1)[0]]["relationships"]),
                "nativeGraph": document_native_graph[name.split(".", 1)[0]],
                "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            }
            for name, payload in sorted(rendered.items())
        ],
    }
    rendered["index.json"] = _serialize(index)
    return rendered


def _serialize(document: Any) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def committed_created(directory: Path) -> str:
    """Return the ``created`` stamp of an already-committed SBOM directory.

    A timestamp cannot be re-derived from the tree, so ``verify`` reuses the
    committed one and re-derives every other byte. The stamp is therefore the
    one field this check does not police, which is stated rather than hidden.
    """
    index = _read_json(directory / "index.json")
    if not isinstance(index, dict):
        raise SbomError(f"{directory}/index.json is not a JSON object")
    created = index.get("created")
    if not isinstance(created, str) or not created:
        raise SbomError(f"{directory}/index.json has no 'created' stamp")
    return created


def audit_placement(directory: Path, index: dict[str, Any]) -> list[str]:
    """Return every disagreement between a directory's name and its own index.

    This is the check that stops a transient dev snapshot from being read as a
    release record, which is the specific failure ``sbom/v0.18.1-0144/``
    produced. ``audit`` walks every committed directory, so without it a dev
    snapshot sitting in the release namespace would audit clean and then be
    quoted to somebody holding a CVE as though a release contained it.
    """
    problems: list[str] = []
    name = directory.name
    version = index.get("version")
    channel = index.get("channel")
    if channel not in (CHANNEL_RELEASE, CHANNEL_DEV):
        return [f"{name}/index.json declares no recognised channel ({channel!r})"]
    if not isinstance(version, str) or not version:
        return [f"{name}/index.json has no version string"]
    try:
        expected = channel_for(version)
    except SbomError as exc:
        return [f"{name}/index.json: {exc}"]
    if channel != expected:
        problems.append(
            f"{name}/index.json declares channel {channel!r} but version "
            f"{version!r} is a {expected} version"
        )
    if name == DEV_DIRNAME:
        if channel != CHANNEL_DEV:
            problems.append(
                f"{name}/ is the transient dev snapshot but its index claims "
                f"channel {channel!r}"
            )
    elif name.startswith("v"):
        if channel != CHANNEL_RELEASE:
            problems.append(
                f"{name}/ sits in the permanent release namespace but its index "
                f"claims channel {channel!r}; a dev snapshot belongs in sbom/{DEV_DIRNAME}/"
            )
        elif name[1:] != version:
            problems.append(
                f"{name}/ is named for {name[1:]!r} but its index records {version!r}"
            )
    else:
        problems.append(
            f"{name}/ is neither sbom/{DEV_DIRNAME}/ nor sbom/vX.Y.Z/"
        )
    return problems


def audit(directory: Path) -> list[str]:
    """Return every internal inconsistency in a committed SBOM directory.

    This checks a document against its own index only, so it also applies to a
    *past* release whose source tree is no longer checked out. It catches the
    thing an archive is most likely to suffer: somebody hand-editing a document
    long after the release, leaving the index's recorded hash behind.
    """
    problems: list[str] = []
    index = _read_json(directory / "index.json")
    if not isinstance(index, dict):
        return [f"{directory.name}/index.json is not a JSON object"]
    if index.get("schema") != INDEX_SCHEMA:
        problems.append(f"{directory.name}/index.json schema is {index.get('schema')!r}")
    problems.extend(audit_placement(directory, index))
    entries = index.get("documents")
    if not isinstance(entries, list) or not entries:
        return problems + [f"{directory.name}/index.json lists no documents"]
    listed = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            problems.append(f"{directory.name}/index.json has a malformed document entry")
            continue
        name = entry["path"]
        listed.add(name)
        target = directory / name
        if not target.is_file():
            problems.append(f"{directory.name}/{name} is listed but missing")
            continue
        payload = _read_text(target)
        if hashlib.sha256(payload.encode("utf-8")).hexdigest() != entry.get("sha256"):
            problems.append(f"{directory.name}/{name} does not match its recorded sha256")
            continue
        document = json.loads(payload)
        if document.get("spdxVersion") != SPDX_VERSION:
            problems.append(f"{directory.name}/{name} is not {SPDX_VERSION}")
        if len(document.get("packages") or []) != entry.get("packages"):
            problems.append(f"{directory.name}/{name} package count differs from the index")
        if "relationships" in entry and len(document.get("relationships") or []) != entry["relationships"]:
            problems.append(f"{directory.name}/{name} relationship count differs from the index")
        expected_graph = entry.get("nativeGraph")
        if expected_graph is not None:
            native_ids = sorted(
                package["SPDXID"]
                for package in document.get("packages") or []
                if isinstance(package, dict)
                and isinstance(package.get("SPDXID"), str)
                and package["SPDXID"].startswith("SPDXRef-Package-native-")
            )
            native_id_set = set(native_ids)
            relationships = sorted(
                [
                    relationship.get("spdxElementId"),
                    relationship.get("relationshipType"),
                    relationship.get("relatedSpdxElement"),
                ]
                for relationship in document.get("relationships") or []
                if isinstance(relationship, dict)
                and (
                    relationship.get("spdxElementId") in native_id_set
                    or relationship.get("relatedSpdxElement") in native_id_set
                )
            )
            if expected_graph != {"packages": native_ids, "relationships": relationships}:
                problems.append(f"{directory.name}/{name} native graph differs from the index")
    present = {path.name for path in directory.iterdir() if path.is_file()}
    for name in sorted(present - listed - {"index.json"}):
        problems.append(f"{directory.name}/{name} is present but not listed in the index")
    return problems


def generate(root: Path, directory: Path, version: str, created: str) -> list[str]:
    rendered = render(root, version, created)
    directory.mkdir(parents=True, exist_ok=True)
    for name, payload in sorted(rendered.items()):
        (directory / name).write_text(payload, encoding="utf-8")
    return sorted(rendered)


def verify(root: Path, directory: Path, version: str) -> list[str]:
    """Return the list of drifted files; empty means the committed SBOM is current."""
    if not directory.is_dir():
        raise SbomError(
            f"no SBOM committed at {directory}; run "
            f"'python scripts/generate_sbom.py generate --version {version}'"
        )
    channel = channel_for(version)
    index = _read_json(directory / "index.json")
    if not isinstance(index, dict):
        raise SbomError(f"{directory}/index.json is not a JSON object")
    if index.get("channel") != channel:
        raise SbomError(
            f"{directory}/index.json declares channel {index.get('channel')!r} "
            f"but {version} is a {channel} version"
        )
    declared = read_version(root)
    if channel == CHANNEL_RELEASE:
        if declared != version:
            raise SbomError(
                f"frontend/package.json is {declared} but the SBOM directory demands {version}"
            )
        effective = version
    else:
        # A dev snapshot records the build it was taken at, not what dev carries
        # now. The build counter moves on nearly every PR and re-cutting the
        # inventory each time is a tax that buys nothing, because the binding
        # that matters is the source-manifest hashes compared below: change a
        # dependency and this goes red, move only the build counter and it does
        # not. Release currency is a different and stricter question, and it is
        # the branch above.
        if channel_for(declared) != CHANNEL_DEV:
            raise SbomError(
                f"frontend/package.json is {declared}, a release version; "
                f"sbom/{DEV_DIRNAME}/ describes dev builds only"
            )
        effective = index.get("version")
        if not isinstance(effective, str) or channel_for(effective) != CHANNEL_DEV:
            raise SbomError(f"{directory}/index.json records no dev version")
    rendered = render(root, effective, committed_created(directory))
    present = {path.name for path in directory.iterdir() if path.is_file()}
    drifted = sorted(set(rendered) ^ present)
    for name, payload in sorted(rendered.items()):
        target = directory / name
        if not target.is_file():
            continue
        if _read_text(target) != payload and name not in drifted:
            drifted.append(name)
    return sorted(drifted)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate or verify the release SBOM.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root (defaults to this script's parent).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("generate", "verify", "audit"):
        sub = subparsers.add_parser(name)
        sub.add_argument(
            "--version",
            help="Release version; defaults to frontend/package.json.",
        )
        sub.add_argument(
            "--out",
            type=Path,
            help=(
                "SBOM directory; defaults to <repo-root>/sbom/v<version> for a "
                "release version and <repo-root>/sbom/dev for a dev build."
            ),
        )
        if name == "audit":
            sub.add_argument(
                "--all",
                action="store_true",
                help="Audit every committed directory under sbom/ instead of one.",
            )
        if name == "generate":
            sub.add_argument(
                "--created",
                help="SPDX creation timestamp; defaults to the current UTC time.",
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root: Path = args.repo_root
    try:
        version = args.version or read_version(root)
        directory = args.out or directory_for(root, version)
        if args.command == "audit" and getattr(args, "all", False):
            directories = committed_directories(root)
            if not directories:
                print("SBOM FAIL: nothing committed under sbom/", file=sys.stderr)
                return 1
            failed = False
            for candidate in directories:
                problems = audit(candidate)
                if problems:
                    failed = True
                    print("SBOM FAIL: " + "; ".join(problems), file=sys.stderr)
                else:
                    print(f"SBOM PASS: {candidate} is internally consistent")
            return 1 if failed else 0
        if args.command == "generate":
            created = args.created or datetime.now(UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            for name in generate(root, directory, version, created):
                print(f"wrote {directory}/{name}")
            return 0
        if args.command == "audit":
            problems = audit(directory)
            if problems:
                print("SBOM FAIL: " + "; ".join(problems), file=sys.stderr)
                return 1
            print(f"SBOM PASS: {directory} is internally consistent")
            return 0
        drifted = verify(root, directory, version)
        if drifted:
            print(
                f"SBOM FAIL: {directory} does not match the source tree: "
                f"{', '.join(drifted)}",
                file=sys.stderr,
            )
            print(
                "Regenerate with "
                f"'python scripts/generate_sbom.py generate --version {version}' "
                "and commit the result.",
                file=sys.stderr,
            )
            return 1
        print(f"SBOM PASS: {directory} matches the source tree")
        return 0
    except SbomError as exc:
        print(f"SBOM INPUT FAIL: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
