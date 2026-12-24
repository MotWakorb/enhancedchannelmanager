"""Regression coverage for the MCP publication supply-chain gate."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "check_mcp_supply_chain.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("check_mcp_supply_chain", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _copy_policy_files(gate, destination_root: Path) -> None:
    for path in gate.POLICY_FILES:
        destination = destination_root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (REPO_ROOT / path).read_text(encoding="utf-8"), encoding="utf-8"
        )


def test_repository_satisfies_mcp_publication_policy():
    gate = _load_gate()
    assert gate.check_repository(REPO_ROOT) == []


@pytest.mark.parametrize("package", ["musl", "musl-utils"])
@pytest.mark.parametrize("replacement", ["", "{package}", "'{package}>=1.2.6-r2'"])
def test_policy_enforces_both_vendor_fixed_musl_packages(tmp_path, package, replacement):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text()
    required = f"'{package}>=1.2.6-r3'"
    assert required in contents
    dockerfile.write_text(
        contents.replace(required, replacement.format(package=package), 1)
    )
    assert any(
        "musl package floor" in failure for failure in gate.check_repository(tmp_path)
    )


def test_commented_musl_floors_do_not_satisfy_the_policy(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text()
    for package in ("musl", "musl-utils"):
        required = f"'{package}>=1.2.6-r3'"
        assert required in contents
        contents = contents.replace(required, package, 1) + f"\n# {required}\n"
    dockerfile.write_text(contents)
    assert sum(
        "musl package floor" in failure for failure in gate.check_repository(tmp_path)
    ) == 2


def _use_common_base(root: Path) -> Path:
    dockerfile = root / "Dockerfile"
    dockerfile.write_text(
        (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return dockerfile


def test_policy_accepts_reviewed_self_contained_alpine_graph(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    _use_common_base(tmp_path)
    assert gate.check_repository(tmp_path) == []


@pytest.mark.parametrize(("old", "new"), [
    ("FROM runtime-base AS apk-source-builder", "FROM python-builder AS apk-source-builder"),
    ("FROM apk-source-builder AS rust-source-builder", "FROM runtime-base AS rust-source-builder"),
    ("--runtime-inventory /proof/runtime-inventory.json", "--runtime-inventory /tmp/stale-inventory.json"),
    ("install_alpine_native.py --arch", "echo install_alpine_native.py --arch"),
    ("'busybox>=1.37.0-r35' busybox-binsh", "busybox busybox-binsh"),
    ("/usr/share/ecm/sources/apk/", "/tmp/withheld-sources/"),
    # input-preparer's first recipe COPY (it copied docker/native/ before fvbx4).
    (
        "COPY docker/alpine-native/ /proof/source/",
        "ENV LD_PRELOAD=/tmp/evil.so\nCOPY docker/alpine-native/ /proof/source/",
    ),
])
def test_policy_enforces_the_reviewed_ecm_native_contract(tmp_path, old, new):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    assert gate.check_repository(tmp_path) == []
    dockerfile = tmp_path / "Dockerfile"
    contents = dockerfile.read_text()
    assert old in contents
    dockerfile.write_text(contents.replace(old, new, 1))
    failures = gate.check_repository(tmp_path)
    assert any("reviewed ECM native contract" in failure for failure in failures), failures


@pytest.mark.parametrize(("old", "new"), [
    ("AS python-builder", "AS future"),
    ("COPY --from=proof-wheels /", "COPY --from=floating:latest /"),
    ("FROM scratch AS proof-wheels", "FROM future AS proof-wheels"),
    ("AS resdet-builder", "AS runtime-base"),
    ("AS runtime-base", "AS Runtime-Base"),
    ("FROM runtime-base AS application-candidate\n", "from floating:latest\n"),
    ("FROM runtime-base AS application-candidate\n", "FROM\truntime-base ignored\n"),
])
def test_policy_alias_support_does_not_allow_external_or_ambiguous_refs(tmp_path, old, new):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = _use_common_base(tmp_path)
    contents = dockerfile.read_text(encoding="utf-8")
    assert old in contents
    dockerfile.write_text(contents.replace(old, new, 1), encoding="utf-8")
    assert gate.check_repository(tmp_path)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("apk add --no-cache", "apk add --simulate --no-cache"),
        ("apk add --no-cache", "apk add --no-cache --help"),
        ("RUN apk upgrade", "RUN true || apk upgrade"),
        ("RUN apk upgrade", "RUN exit 0; apk upgrade"),
        ("&& apk add", "|| apk add"),
        ("&& apk add", "; false && apk add"),
        ("&& apk add", "&& echo apk add"),
        ("RUN pip install", "RUN apk del libssl3 libcrypto3\nRUN pip install"),
        ("RUN chown", "RUN apk add --simulate libssl3\nRUN chown"),
        ("WORKDIR /app", 'SHELL ["/bin/true"]\nWORKDIR /app'),
        ("WORKDIR /app", "ENV PATH=/app\nWORKDIR /app"),
        ("COPY . .", "COPY . /usr"),
        ("RUN apk upgrade", "RUN --mount=type=cache,target=/lib apk upgrade"),
        ("'libssl3>=3.5.8-r0'", "libssl3>=3.5.8-r0"),
        ("'libssl3>=3.5.8-r0'", '"libssl3>=3.5.8-r0$(true)"'),
        ("'libssl3>=3.5.8-r0'", "'libssl3>=3.5.8-r0' # ignored remainder"),
        ("&& apk add", "'&&' apk add"),
        ("&& apk add", '"&&" apk add'),
        ("RUN apk upgrade", "RUN (apk upgrade"),
        ("RUN apk upgrade", "RUN 'apk upgrade"),
        ("FROM python", "# escape=`\nFROM python"),
        ("FROM python", "# syntax=unknown/frontend\nFROM python"),
    ],
)
def test_canonical_mcp_policy_rejects_ineffective_or_unknown_instructions(tmp_path, old, new):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    assert old in contents
    dockerfile.write_text(contents.replace(old, new, 1), encoding="utf-8")
    assert gate.check_repository(tmp_path), "unsafe Docker policy mutation accepted"


def test_canonical_mcp_policy_accepts_comments_and_whitespace(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    dockerfile.write_text(
        "# apk del libssl3; $(false) is comment data\n\n"
        + contents.replace("apk add --no-cache", "apk   add    --no-cache"),
        encoding="utf-8",
    )
    assert gate.check_repository(tmp_path) == []


def test_mcp_image_removes_exactly_the_base_pip_after_the_requirements_install():
    """Bead f88y3.6: the published MCP image ships no pip."""
    gate = _load_gate()
    dockerfile = (REPO_ROOT / "mcp-server/Dockerfile").read_text(encoding="utf-8")
    install = dockerfile.index("RUN pip install --no-cache-dir -r requirements.txt")
    removal = dockerfile.index("RUN rm -r /usr/local/bin/pip ")
    assert install < removal
    for path in (
        "/usr/local/bin/pip3.12",
        "/usr/local/lib/python3.12/site-packages/pip-25.0.1.dist-info",
        "/usr/local/lib/python3.12/ensurepip/_bundled/pip-25.0.1-py3-none-any.whl",
    ):
        assert path in gate.MCP_PIP_REMOVAL
    assert gate.check_repository(REPO_ROOT) == []


def _without_removal(contents: str) -> str:
    start = contents.index("RUN rm -r /usr/local/bin/pip ")
    end = contents.index("\n", contents.index("find_spec", start))
    return contents[:start] + contents[end + 1 :]


@pytest.mark.parametrize(
    "mutation",
    ["dropped", "forced", "seed-kept", "before-install", "check-dropped"],
)
def test_policy_rejects_a_missing_or_weakened_mcp_pip_removal(tmp_path, mutation):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    if mutation == "dropped":
        contents = _without_removal(contents)
    elif mutation == "forced":
        contents = contents.replace("RUN rm -r /usr/local", "RUN rm -rf /usr/local", 1)
    elif mutation == "seed-kept":
        contents = contents.replace(
            "        /usr/local/lib/python3.12/ensurepip/_bundled/pip-25.0.1-py3-none-any.whl \\\n",
            "",
            1,
        )
    elif mutation == "before-install":
        start = contents.index("RUN rm -r /usr/local/bin/pip ")
        end = contents.index("\n", contents.index("find_spec", start)) + 1
        block = contents[start:end]
        contents = _without_removal(contents).replace(
            "RUN pip install", block + "RUN pip install", 1
        )
    else:
        contents = contents.replace(
            " \\\n    && python -I -B -c 'import importlib.util, sys; "
            "sys.exit(importlib.util.find_spec(\"pip\") is not None)'",
            "",
            1,
        )
    assert contents != dockerfile.read_text(encoding="utf-8")
    dockerfile.write_text(contents, encoding="utf-8")
    failures = gate.check_repository(tmp_path)
    assert any("ship without pip" in failure for failure in failures), failures


def test_policy_pins_mcp_to_reviewed_alpine_base():
    gate = _load_gate()

    dockerfile = (REPO_ROOT / "mcp-server/Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.splitlines()[0] == f"FROM {gate.MCP_BASE_IMAGE}"
    assert gate.check_repository(REPO_ROOT) == []


def test_mcp_uses_the_same_release_qualified_python_base_as_ecm_alpine():
    gate = _load_gate()
    candidate = (REPO_ROOT / "docker/alpine-native/Dockerfile.candidate").read_text()
    assert gate.MCP_BASE_IMAGE.startswith("python:3.12-alpine3.24@sha256:")
    assert f"FROM {gate.MCP_BASE_IMAGE} AS runtime-base" in candidate


def test_policy_enforces_fixed_mcp_openssl_package_floor(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")

    assert gate.MCP_OPENSSL_MINIMUM == "3.5.8-r0"
    for package in ("libcrypto3", "libssl3"):
        required = f"'{package}>={gate.MCP_OPENSSL_MINIMUM}'"
        assert required in contents
        dockerfile.write_text(
            contents.replace(required, f"'{package}>=3.5.7-r0'", 1)
        )

        failures = gate.check_repository(tmp_path)

        assert any("OpenSSL package floor" in failure for failure in failures), failures
        dockerfile.write_text(contents, encoding="utf-8")


def test_policy_rejects_comment_only_mcp_openssl_package_floors(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")

    comments = []
    for package in ("libcrypto3", "libssl3"):
        required = f"'{package}>={gate.MCP_OPENSSL_MINIMUM}'"
        assert required in contents
        contents = contents.replace(required, package, 1)
        comments.append(f"# Retain reviewed floor {required}")
    dockerfile.write_text("\n".join(comments) + "\n" + contents, encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert sum("OpenSSL package floor" in failure for failure in failures) == 2, failures


@pytest.mark.parametrize(
    "replacement",
    ["", "'libuuid>=2.42.1-r0'", "'libuuid>=2.42.3-r0'", "libuuid"],
)
def test_policy_enforces_fixed_mcp_libuuid_package_floor(tmp_path, replacement):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    required = "'libuuid>=2.42.3-r1'"
    assert required in contents
    assert gate.check_repository(tmp_path) == []
    dockerfile.write_text(
        f"# Retain reviewed floor {required}\n"
        + contents.replace(required, replacement, 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any("libuuid package floor" in failure for failure in failures), failures


@pytest.mark.parametrize(
    "replacement",
    [
        "",
        "'sqlite-libs>=3.53.4-r0'",
        "'sqlite-libs>=3.54.0-r0'",
        # The previous floor: it fixes the ten library CVEs but is not the
        # release whose secfixes list CVE-2026-119586 (bead 4izbc).
        "'sqlite-libs>=3.54.1-r0'",
        "sqlite-libs",
        # Lookalikes: a floor on a different package leaves sqlite-libs unfloored.
        "'sqlite-libs-dev>=3.54.1-r1'",
        "'sqlite>=3.54.1-r1'",
    ],
)
def test_policy_enforces_fixed_mcp_sqlite_libs_package_floor(tmp_path, replacement):
    # Alpine v3.24 sqlite-libs 3.54.1-r0 fixes CVE-2026-119373, CVE-2026-119374
    # and CVE-2026-119379; a stale 3.53.4-r0 layer failed both MCP Trivy scans.
    # 3.54.1-r1 is Alpine's release for CVE-2026-119586 (a CLI-only patch).
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    required = "'sqlite-libs>=3.54.1-r1'"
    assert required in contents
    assert gate.check_repository(tmp_path) == []
    dockerfile.write_text(
        f"# Retain reviewed floor {required}\n"
        + contents.replace(required, replacement, 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any("sqlite-libs package floor" in failure for failure in failures), failures



@pytest.mark.parametrize(
    "replacement",
    [
        "",
        "'busybox>=1.37.0-r32'",
        "'busybox>=1.37.0-r34'",
        "busybox",
        # Lookalikes: a floor on a different package leaves busybox unfloored.
        "'busybox-binsh>=1.37.0-r35'",
        "'busybox-extras>=1.37.0-r35'",
    ],
)
def test_policy_enforces_fixed_mcp_busybox_package_floor(tmp_path, replacement):
    # Alpine v3.24 busybox 1.37.0-r35 is the first release whose secfixes list
    # CVE-2025-60876 (bead yoq8i); the MCP base image ships busybox.
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    required = "'busybox>=1.37.0-r35'"
    assert required in contents
    assert gate.check_repository(tmp_path) == []
    dockerfile.write_text(
        f"# Retain reviewed floor {required}\n"
        + contents.replace(required, replacement, 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any("busybox package floor" in failure for failure in failures), failures

MCP_BUILD_JOBS = ("build-mcp-amd64", "build-mcp-arm64")


def _job_section(workflow: str, job: str) -> tuple[int, int]:
    start = workflow.index(f"\n  {job}:\n") + 1
    following = re.search(r"^  [A-Za-z0-9_-]+:[ \t]*$", workflow[start + 1 :], re.MULTILINE)
    end = start + 1 + following.start() if following else len(workflow)
    return start, end


def test_mcp_image_builds_never_reuse_layer_cache():
    """Bead wf6dq.23: a cached `apk upgrade` layer goes stale.

    BuildKit keys that layer on the base digest and the RUN text, never on the
    Alpine package index, so a cached layer silently skips every Alpine fix
    released after it was written. Both MCP builds must run uncached.
    """
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    )
    for job in MCP_BUILD_JOBS:
        steps = [
            step
            for step in workflow["jobs"][job]["steps"]
            if str(step.get("uses", "")).startswith("docker/build-push-action@")
        ]
        assert len(steps) == 1, job
        settings = steps[0]["with"]
        assert settings.get("no-cache") is True, job
        assert "cache-from" not in settings, job
        assert "cache-to" not in settings, job


def _mutate_mcp_build(contents: str, job: str, mutation: str) -> str:
    start, end = _job_section(contents, job)
    section = contents[start:end]
    arch = job.rsplit("-", 1)[1]
    enabled = "          no-cache: true\n"
    assert section.count(enabled) == 1, job
    if mutation == "dropped":
        section = section.replace(enabled, "", 1)
    elif mutation == "false":
        section = section.replace(enabled, "          no-cache: false\n", 1)
    elif mutation == "expression":
        section = section.replace(
            enabled,
            "          no-cache: ${{ github.event_name == 'push' }}\n",
            1,
        )
    elif mutation == "commented":
        section = section.replace(enabled, "          # no-cache: true\n", 1)
    elif mutation == "overridden":
        section = section.replace(enabled, enabled + "          no-cache: false\n", 1)
    elif mutation == "outside-build-step":
        section = section.replace(enabled, "", 1).replace(
            "        with:\n          driver-opts:",
            "        with:\n" + enabled + "          driver-opts:",
            1,
        )
    elif mutation == "cache-from":
        section = section.replace(
            enabled, enabled + f"          cache-from: type=gha,scope=mcp-{arch}\n", 1
        )
    elif mutation == "cache-to":
        section = section.replace(
            enabled,
            enabled
            + f"          cache-to: type=gha,mode=min,scope=mcp-{arch},ignore-error=true\n",
            1,
        )
    elif mutation == "run-step-cache":
        section = section.replace(
            "      - name: Capture non-empty OCI manifest digest\n",
            "      - name: Warm cache\n"
            f"        run: docker buildx build --cache-from type=gha,scope=mcp-{arch} ./mcp-server\n"
            "      - name: Capture non-empty OCI manifest digest\n",
            1,
        )
    elif mutation == "second-build":
        step_start = section.index("      - name: Build immutable MCP")
        step_end = section.index("      - name: Capture non-empty OCI manifest digest")
        second = section[step_start:step_end].replace(enabled, "", 1)
        section = section[:step_end] + second + section[step_end:]
    else:
        raise AssertionError(mutation)
    mutated = contents[:start] + section + contents[end:]
    assert mutated != contents
    return mutated


@pytest.mark.parametrize("job", MCP_BUILD_JOBS)
@pytest.mark.parametrize(
    "mutation",
    [
        "dropped",
        "false",
        "expression",
        "commented",
        "overridden",
        "outside-build-step",
        "cache-from",
        "cache-to",
        "run-step-cache",
        "second-build",
    ],
)
def test_policy_rejects_a_cached_mcp_image_build(tmp_path, job, mutation):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    assert gate.check_repository(tmp_path) == []
    workflow.write_text(_mutate_mcp_build(contents, job, mutation), encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any(
        f"{job} must build without layer cache" in failure for failure in failures
    ), failures


@pytest.mark.parametrize("job", MCP_BUILD_JOBS)
@pytest.mark.parametrize(
    "step",
    [
        "        run: docker buildx build --output type=oci,dest=/tmp/x.tar ./mcp-server\n",
        "        run: docker buildx bake --file mcp.hcl\n",
        "        run: docker build ./mcp-server\n",
        "        run: docker image build ./mcp-server\n",
        "        run: buildctl build --frontend dockerfile.v0 --local context=mcp-server\n",
        "        run: |\n          set -euo pipefail\n          docker buildx build ./mcp-server\n",
        "        uses: docker/bake-action@0000000000000000000000000000000000000000\n",
    ],
    ids=["buildx-build", "buildx-bake", "docker-build", "image-build", "buildctl", "multiline-run", "bake-action"],
)
def test_policy_rejects_an_out_of_band_build_command_in_an_mcp_build_job(
    tmp_path, job, step
):
    """A run step can rebuild the OCI archive from a stale cache that the
    `cache-from`/`cache-to` check never sees, e.g. a bake file setting cache-from."""
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    start, end = _job_section(contents, job)
    section = contents[start:end]
    marker = "      - name: Capture non-empty OCI manifest digest\n"
    assert section.count(marker) == 1
    section = section.replace(marker, "      - name: Rebuild\n" + step + marker, 1)
    workflow.write_text(contents[:start] + section + contents[end:], encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any(
        f"{job} must build without layer cache" in failure for failure in failures
    ), failures


@pytest.mark.parametrize(
    "needed", ["build-mcp-amd64", "build-mcp-arm64", "trivy-scan-mcp-amd64", "trivy-scan-mcp-arm64"]
)
def test_policy_matches_attestation_needs_exactly(tmp_path, needed):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    # Scope to the attestation job: other jobs (the transient-rerun request)
    # may list the same names in their own `needs`.
    start, end = _job_section(contents, "attest-image-candidates")
    section = contents[start:end]
    entry = f"      - {needed}\n"
    assert section.count(entry) == 1
    section = section.replace(entry, f"      - {needed}-fast\n", 1)
    workflow.write_text(contents[:start] + section + contents[end:], encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any("not gated by both MCP architectures" in failure for failure in failures), failures


_EXTRA_JOB_HEADER = (
    "  {name}:\n"
    "    runs-on: ubuntu-latest\n"
    "    permissions:\n"
    "      contents: read\n"
    "    steps:\n"
    "      - uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6\n"
)


@pytest.mark.parametrize(
    "name,steps",
    [
        (
            "build-mcp-amd64-fast",
            "      - uses: docker/build-push-action@53b7df96c91f9c12dcc8a07bcb9ccacbed38856a # v7\n"
            "        with:\n"
            "          context: ./mcp-server\n"
            "          outputs: type=oci,dest=/tmp/mcp-amd64.oci.tar\n"
            "          cache-from: type=gha,scope=mcp-amd64\n",
        ),
        (
            "build-mcp-dockerfile",
            "      - uses: docker/build-push-action@53b7df96c91f9c12dcc8a07bcb9ccacbed38856a # v7\n"
            "        with:\n"
            "          context: .\n"
            "          file: mcp-server/Dockerfile\n",
        ),
        (
            "build-frontend-image",
            "      - uses: docker/build-push-action@53b7df96c91f9c12dcc8a07bcb9ccacbed38856a # v7\n"
            "        with:\n"
            "          context: ./frontend\n",
        ),
        (
            "rebuild-mcp",
            "      - run: docker buildx build --cache-from type=registry,ref=x ./mcp-server\n",
        ),
    ],
    ids=["mcp-context", "mcp-dockerfile", "other-image", "run-step"],
)
def test_policy_rejects_any_other_job_that_builds_an_image(tmp_path, name, steps):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    anchor = "\n  native-runtime-amd64:\n"
    assert contents.count(anchor) == 1
    workflow.write_text(
        contents.replace(anchor, "\n" + _EXTRA_JOB_HEADER.format(name=name) + steps + anchor, 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any(f"unreviewed image build in job {name}" in failure for failure in failures), failures


@pytest.mark.parametrize("job,platform", [("build-amd64", "amd64"), ("build-arm64", "arm64")])
def test_policy_rejects_an_ecm_build_job_that_builds_the_mcp_image(tmp_path, job, platform):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    old = f"          context: .\n          platforms: linux/{platform}\n"
    assert contents.count(old) == 1
    workflow.write_text(
        contents.replace(
            old, f"          context: .\n          file: mcp-server/Dockerfile\n          platforms: linux/{platform}\n", 1
        ),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any(f"unreviewed image build in job {job}" in failure for failure in failures), failures


def test_policy_rejects_a_missing_mcp_image_build_job(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    workflow.write_text(
        contents.replace("\n  build-mcp-arm64:\n", "\n  build-mcp-arm64-renamed:\n", 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any(
        "build-mcp-arm64 must build without layer cache" in failure for failure in failures
    ), failures


ECM_BUILD_JOBS = ("build-amd64", "build-arm64")
ECM_NONCE_LINE = (
    "            ECM_ALPINE_UPGRADE_NONCE=${{ github.run_id }}-${{ github.run_attempt }}\n"
)
ECM_NONCE_ARG = "ARG ECM_ALPINE_UPGRADE_NONCE\n"
ECM_NONCE_ECHO = '    echo "Alpine upgrade nonce: ${ECM_ALPINE_UPGRADE_NONCE:-unset}" \\\n    && '


def test_ecm_image_builds_pass_a_per_run_upgrade_nonce():
    """Bead wf6dq.24: the ECM runtime-base `apk upgrade` layer runs fresh.

    BuildKit keys that layer on the base digest, the RUN text and its mounts,
    never on the Alpine package index. A run-unique build-arg the RUN reads
    changes its cache key on every CI build, and with it every later layer.
    """
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    )
    for job in ECM_BUILD_JOBS:
        steps = [
            step
            for step in workflow["jobs"][job]["steps"]
            if str(step.get("uses", "")).startswith("docker/build-push-action@")
        ]
        assert len(steps) == 1, job
        build_args = steps[0]["with"]["build-args"].splitlines()
        assert (
            "ECM_ALPINE_UPGRADE_NONCE=${{ github.run_id }}-${{ github.run_attempt }}"
            in build_args
        ), job


def _ecm_freshness_failures(gate, root: Path, job: str) -> list[str]:
    return [
        failure
        for failure in gate.check_repository(root)
        if f"ECM image job {job} must run the runtime-base apk upgrade fresh" in failure
    ]


def _mutate_ecm_build(contents: str, job: str, mutation: str) -> str:
    start, end = _job_section(contents, job)
    section = contents[start:end]
    assert section.count(ECM_NONCE_LINE) == 1, job
    if mutation == "dropped":
        section = section.replace(ECM_NONCE_LINE, "", 1)
    elif mutation == "constant":
        section = section.replace(
            ECM_NONCE_LINE, "            ECM_ALPINE_UPGRADE_NONCE=fixed\n", 1
        )
    elif mutation == "per-commit":
        # Same value on a rerun of the same commit, so a rerun reuses the layer.
        section = section.replace(
            ECM_NONCE_LINE, "            ECM_ALPINE_UPGRADE_NONCE=${{ github.sha }}\n", 1
        )
    elif mutation == "run-id-only":
        section = section.replace(
            ECM_NONCE_LINE, "            ECM_ALPINE_UPGRADE_NONCE=${{ github.run_id }}\n", 1
        )
    elif mutation == "commented":
        section = section.replace(
            ECM_NONCE_LINE, "            # " + ECM_NONCE_LINE.lstrip(), 1
        )
    elif mutation == "overridden":
        # build-args is a multi-line list; a later duplicate wins.
        section = section.replace(
            ECM_NONCE_LINE, ECM_NONCE_LINE + "            ECM_ALPINE_UPGRADE_NONCE=\n", 1
        )
    elif mutation == "outside-build-args":
        section = section.replace(ECM_NONCE_LINE, "", 1).replace(
            "          platforms: linux/",
            "          ECM_ALPINE_UPGRADE_NONCE: ${{ github.run_id }}-${{ github.run_attempt }}\n"
            "          platforms: linux/",
            1,
        )
    elif mutation == "run-step-build":
        section = section.replace(
            "      - name: Capture non-empty OCI manifest digest\n",
            "      - name: Rebuild\n"
            "        run: docker buildx build --output type=oci,dest=/tmp/x.tar .\n"
            "      - name: Capture non-empty OCI manifest digest\n",
            1,
        )
    elif mutation == "second-build":
        step_start = section.index("      - name: Build immutable ECM")
        step_end = section.index("      - name: Capture non-empty OCI manifest digest")
        second = section[step_start:step_end].replace(ECM_NONCE_LINE, "", 1)
        section = section[:step_end] + second + section[step_end:]
    else:
        raise AssertionError(mutation)
    mutated = contents[:start] + section + contents[end:]
    assert mutated != contents
    return mutated


@pytest.mark.parametrize("job", ECM_BUILD_JOBS)
@pytest.mark.parametrize(
    "mutation",
    [
        "dropped",
        "constant",
        "per-commit",
        "run-id-only",
        "commented",
        "overridden",
        "outside-build-args",
        "run-step-build",
        "second-build",
    ],
)
def test_policy_rejects_an_ecm_build_that_can_reuse_a_stale_upgrade(tmp_path, job, mutation):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    assert _ecm_freshness_failures(gate, tmp_path, job) == []
    workflow.write_text(_mutate_ecm_build(contents, job, mutation), encoding="utf-8")

    assert _ecm_freshness_failures(gate, tmp_path, job), gate.check_repository(tmp_path)


def test_policy_rejects_a_missing_ecm_image_build_job(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    workflow.write_text(
        contents.replace("\n  build-arm64:\n", "\n  build-arm64-renamed:\n", 1),
        encoding="utf-8",
    )

    assert _ecm_freshness_failures(gate, tmp_path, "build-arm64")


def _runtime_base_freshness_failures(gate, root: Path) -> list[str]:
    return [
        failure
        for failure in gate.check_repository(root)
        if "runtime-base must declare ARG ECM_ALPINE_UPGRADE_NONCE" in failure
    ]


@pytest.mark.parametrize(
    "mutation",
    [
        "arg-dropped",
        "arg-after-upgrade",
        "arg-in-other-stage",
        "read-in-other-stage-only",
        "not-referenced",
        "arg-defaulted",
    ],
)
def test_policy_rejects_a_runtime_base_upgrade_without_the_nonce(tmp_path, mutation):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    assert _runtime_base_freshness_failures(gate, tmp_path) == []
    assert contents.count(ECM_NONCE_ARG) == 1
    assert contents.count(ECM_NONCE_ECHO) == 1
    if mutation == "arg-dropped":
        mutated = contents.replace(ECM_NONCE_ARG, "", 1)
    elif mutation == "arg-after-upgrade":
        mutated = contents.replace(ECM_NONCE_ARG, "", 1).replace(
            "RUN --network=none --mount=type=bind,source=scripts,target=/build-scripts \\\n"
            "    --mount=type=bind,from=native-packages,target=/native-packages \\\n"
            '    case "$(uname -m)" in',
            ECM_NONCE_ARG
            + "RUN --network=none --mount=type=bind,source=scripts,target=/build-scripts \\\n"
            "    --mount=type=bind,from=native-packages,target=/native-packages \\\n"
            '    case "$(uname -m)" in',
            1,
        )
    elif mutation == "arg-in-other-stage":
        mutated = contents.replace(ECM_NONCE_ARG, "", 1).replace(
            "AS python-builder\n", "AS python-builder\n" + ECM_NONCE_ARG, 1
        )
    elif mutation == "read-in-other-stage-only":
        # Another stage's upgrade reads the nonce; runtime-base's does not.
        builder_upgrade = (
            "AS python-builder\n"
            "COPY scripts/alpine_repository_policy.py /proof/source/scripts/alpine_repository_policy.py\n"
            "RUN python /proof/source/scripts/alpine_repository_policy.py \\\n"
        )
        assert contents.count(builder_upgrade) == 1
        mutated = (
            contents.replace(ECM_NONCE_ARG, "", 1)
            .replace(ECM_NONCE_ECHO, "    ", 1)
            .replace(
                builder_upgrade,
                "AS python-builder\n"
                + ECM_NONCE_ARG
                + "COPY scripts/alpine_repository_policy.py /proof/source/scripts/alpine_repository_policy.py\n"
                "RUN echo ${ECM_ALPINE_UPGRADE_NONCE} && python /proof/source/scripts/alpine_repository_policy.py \\\n",
                1,
            )
        )
    elif mutation == "not-referenced":
        mutated = contents.replace(ECM_NONCE_ECHO, "    ", 1)
    elif mutation == "arg-defaulted":
        # The reviewed form has no default; any other form is a recipe change.
        mutated = contents.replace(
            ECM_NONCE_ARG, "ARG ECM_ALPINE_UPGRADE_NONCE=static\n", 1
        )
    else:
        raise AssertionError(mutation)
    assert mutated != contents
    dockerfile.write_text(mutated, encoding="utf-8")

    assert _runtime_base_freshness_failures(gate, tmp_path), gate.check_repository(tmp_path)


def test_policy_rejects_a_different_digest_pinned_mcp_base(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    dockerfile = tmp_path / "mcp-server/Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")
    assert gate.MCP_BASE_IMAGE in contents
    dockerfile.write_text(
        contents.replace(gate.MCP_BASE_IMAGE, "python:3.12-slim@sha256:" + "0" * 64),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any("reviewed Alpine base digest" in failure for failure in failures), failures


def test_policy_rejects_publication_without_exact_sha_authorization(
    tmp_path,
):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/publish-images.yml"
    contents = workflow.read_text(encoding="utf-8")
    trigger = "decision=$(python scripts/image_publish_policy.py"
    assert contents.count(trigger) == 2
    workflow.write_text(contents.replace(trigger, "python -c 'print(1)'", 1), encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any("exact-SHA policy" in failure for failure in failures), failures


def test_policy_rejects_mcp_scans_that_ignore_unfixed_high_findings(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    trigger = "          vuln-type: os,library\n"
    assert contents.count(trigger) >= 2
    scan_start = contents.index("  trivy-scan-mcp-amd64:")
    prefix, mcp_scans = contents[:scan_start], contents[scan_start:]
    unsafe_setting = "          ignore-unfixed: true\n" + trigger
    workflow.write_text(
        prefix + mcp_scans.replace(trigger, unsafe_setting, 1),
        encoding="utf-8",
    )

    failures = gate.check_repository(tmp_path)

    assert any("unfixed Critical/High" in failure for failure in failures), failures


def test_policy_rejects_deleting_the_ecm_amd64_image_scan(tmp_path):
    """The four-scan floor must fail on the mutation it exists to catch.

    build.yml documents this floor in a comment that quotes the very literals
    the floor counts. A whole-file count therefore scored those comment lines
    as scans, and deleting the ECM amd64 scan job outright still left four
    matches, so the floor passed on three real scans. The gate strips comment
    lines before counting; this pins that.
    """
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    scan_start = contents.index("  trivy-scan:\n")
    scan_end = contents.index("  trivy-scan-arm64:\n")
    without_amd64_scan = contents[:scan_start] + contents[scan_end:]
    assert "  trivy-scan:\n" not in without_amd64_scan
    workflow.write_text(without_amd64_scan, encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any("exit-code: '1'" in failure for failure in failures), failures
    assert any("severity: 'CRITICAL,HIGH'" in failure for failure in failures), failures


def test_policy_rejects_brittle_vulnerable_fixture_output_matcher(tmp_path):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)
    workflow = tmp_path / ".github/workflows/build.yml"
    contents = workflow.read_text(encoding="utf-8")
    robust = "^starlette[[:space:]]+0\\.27\\.0[[:space:]]+[^[:space:]]+"
    brittle = "starlette[[:space:]]+0\\.27\\.0[[:space:]]+[1-9][0-9]*"
    assert contents.count(robust) == 1
    workflow.write_text(contents.replace(robust, brittle, 1), encoding="utf-8")

    failures = gate.check_repository(tmp_path)

    assert any("output-format brittle" in failure for failure in failures), failures


@pytest.mark.parametrize(
    ("relative_path", "old", "new", "expected"),
    [
        (
            ".github/workflows/build.yml",
            "pip-audit -r mcp-server/requirements.txt",
            "echo audit-disabled",
            "MCP dependency audit",
        ),
        (
            ".github/workflows/build.yml",
            "pip-audit -r backend/tests/fixtures/mcp_vulnerable_requirements.txt",
            "echo vulnerable-fixture-disabled",
            "vulnerable-fixture self-test",
        ),
        (
            ".github/workflows/publish-images.yml",
            "workflows: [Tests, Build and Push Docker Image]",
            "workflows: [Build and Push Docker Image]",
            "both verification workflows",
        ),
        (
            ".github/workflows/build.yml",
            "- trivy-scan-mcp-arm64",
            "- omitted-mcp-arm64-scan",
            "both MCP architectures",
        ),
        (
            ".github/workflows/build.yml",
            "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25",
            "aquasecurity/trivy-action@master",
            "immutable action",
        ),
        (
            "mcp-server/Dockerfile",
            "python:3.12-alpine3.24@sha256:",
            "python:3.12-alpine3.24 # sha256:",
            "reviewed Alpine base digest",
        ),
        (
            "Dockerfile",
            "RUN npm ci",
            "RUN npm install",
            "npm production build",
        ),
        (
            ".github/workflows/release-cut-gate.yml",
            "ref: beads",
            "ref: dev",
            "authoritative board branch",
        ),
    ],
)
def test_policy_mutations_fail_closed(tmp_path, relative_path, old, new, expected):
    gate = _load_gate()
    _copy_policy_files(gate, tmp_path)

    target = tmp_path / relative_path
    original = target.read_text(encoding="utf-8")
    assert old in original, f"mutation trigger missing from {relative_path}"
    target.write_text(original.replace(old, new, 1), encoding="utf-8")

    failures = gate.check_repository(tmp_path)
    assert any(expected in failure for failure in failures), failures
