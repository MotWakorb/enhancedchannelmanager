#!/usr/bin/env python3
"""Fail closed when MCP publication supply-chain controls drift.

Also guards the ECM image's freshness control (bead wf6dq.24): its
runtime-base `apk upgrade` layer must run fresh on every CI build.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_sbom import (
    SbomError,
    _docker_stages,
    parse_dockerfile_images,
    validate_native_runtime_docker_contract,
)

POLICY_FILES = (
    Path(".github/workflows/build.yml"),
    Path(".github/workflows/publish-images.yml"),
    Path(".github/workflows/release-cut-gate.yml"),
    Path("Dockerfile"),
    Path("mcp-server/Dockerfile"),
)

MCP_BASE_IMAGE = "python:3.12-alpine3.24@sha256:" + "".join(
    (
        "e064671c",
        "a452259b",
        "ab50e8e2",
        "c7bd896e",
        "39e9a343",
        "bb06ca25",
        "234adf6f",
        "e18d0fc7",
    )
)
MCP_OPENSSL_MINIMUM = "3.5.8-r0"
# Bead enhancedchannelmanager-f88y3.6: the published MCP image ships no pip.
# Exactly the base's pip 25.0.1 and its ensurepip seed wheel are removed after
# the requirements install; rm without -f fails if any path is missing.
MCP_PIP_REMOVAL = (
    "RUN rm -r /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.12 "
    "/usr/local/lib/python3.12/site-packages/pip "
    "/usr/local/lib/python3.12/site-packages/pip-25.0.1.dist-info "
    "/usr/local/lib/python3.12/ensurepip/_bundled/pip-25.0.1-py3-none-any.whl "
    "&& python -I -B -c 'import importlib.util, sys; "
    'sys.exit(importlib.util.find_spec("pip") is not None)\''
)

MCP_BUILD_JOBS = ("build-mcp-amd64", "build-mcp-arm64")
ECM_BUILD_JOBS = ("build-amd64", "build-arm64")
ATTESTATION_JOB = "attest-image-candidates"
ATTESTATION_MCP_NEEDS = (
    "trivy-scan-mcp-amd64",
    "trivy-scan-mcp-arm64",
    "build-mcp-amd64",
    "build-mcp-arm64",
)

# Bead wf6dq.24: a value unique to each run attempt. github.sha alone would
# repeat on a rerun of the same commit and reuse that commit's layer.
ECM_UPGRADE_NONCE = "ECM_ALPINE_UPGRADE_NONCE"
ECM_UPGRADE_NONCE_BUILD_ARG = (
    ECM_UPGRADE_NONCE + "=${{ github.run_id }}-${{ github.run_attempt }}"
)
ECM_UPGRADE_STAGE = "runtime-base"

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_JOB_HEADER = re.compile(r"^  [A-Za-z0-9_-]+:[ \t]*$")
_STEP_START = re.compile(r"^      - ")
# Image builds outside docker/build-push-action. Any of these can import a
# stale cache (a bake file, --cache-from, a buildkitd config) that the
# cache-from/cache-to check never sees, so none may run in an MCP build job,
# and none may run in a job that is not a reviewed image build.
_IMAGE_BUILD_COMMAND = re.compile(
    r"\b(?:docker\s+(?:image\s+)?build|docker\s+buildx|docker\s+compose\s+build"
    r"|buildctl|buildah|podman\s+(?:image\s+)?build|nerdctl\s+build|kaniko|bake)\b"
)
_USES = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)", re.MULTILINE)
_FROM = re.compile(r"^FROM\s+(\S+)", re.MULTILINE)


def _has_canonical_mcp_instructions(dockerfile: str) -> bool:
    """Recognize the reviewed recipe, not arbitrary Docker or shell semantics.

    Freeze the entire sequence: later RUN/COPY, SHELL, ENV or parser directives
    could otherwise undo or bypass an effective apk add. Quotes are significant;
    only horizontal whitespace, continuations and ordinary comments may vary.
    Final immutable-image scans still verify the resulting artifact.
    """
    expected = [
        f"FROM {MCP_BASE_IMAGE}",
        "WORKDIR /app",
        "RUN apk upgrade --no-cache && apk add --no-cache "
        f"'libcrypto3>={MCP_OPENSSL_MINIMUM}' 'libssl3>={MCP_OPENSSL_MINIMUM}' "
        "'libuuid>=2.42.3-r1' 'musl>=1.2.6-r3' 'musl-utils>=1.2.6-r3' "
        "'sqlite-libs>=3.54.1-r1' 'busybox>=1.37.0-r35' "
        "&& addgroup -g 1000 appgroup "
        "&& adduser -D -u 1000 -G appgroup appuser",
        "COPY requirements.txt .",
        "RUN pip install --no-cache-dir -r requirements.txt",
        MCP_PIP_REMOVAL,
        "COPY . .",
        "RUN chown -R appuser:appgroup /app",
        "ENV MCP_SECRETS_DIR=/run/secrets/ecm-mcp",
        "ENV ECM_URL=http://ecm:6100",
        "ENV MCP_PORT=6101",
        "ENV MCP_BIND_ADDRESS=127.0.0.1",
        "ENV HOME=/tmp",
        "EXPOSE 6101",
        "HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 "
        'CMD python -c "import urllib.request; '
        "urllib.request.urlopen('http://localhost:6101/health')\" || exit 1",
        "USER appuser:appgroup",
        'CMD ["python", "server.py"]',
    ]
    instructions: list[str] = []
    instruction_lines: list[str] = []
    for raw_line in dockerfile.split("\n"):
        line = raw_line.strip(" \t\r")
        if line.startswith("#"):
            if re.match(r"#\s*(syntax|escape|check)\s*=", line, re.IGNORECASE):
                return False
            continue
        if not instruction_lines and not line:
            continue

        instruction_lines.append(line.removesuffix("\\").rstrip())
        if line.endswith("\\"):
            continue

        instructions.append(re.sub(r"[ \t]+", " ", " ".join(instruction_lines)))
        instruction_lines = []
    return not instruction_lines and instructions == expected


def _workflow_jobs(workflow: str) -> dict[str, list[str]] | None:
    """Map each job id under top-level `jobs:` to its non-comment lines."""
    lines = workflow.split("\n")
    if "jobs:" not in lines:
        return None
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines[lines.index("jobs:") + 1 :]:
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        header = _JOB_HEADER.match(line)
        if header:
            current = jobs.setdefault(line.strip().removesuffix(":").strip(), [])
            continue
        if current is not None and not line.lstrip().startswith("#"):
            current.append(line)
    return jobs


def _attestation_needs(jobs: dict[str, list[str]]) -> set[str]:
    """The exact job ids the attestation job needs, from a block or flow list."""
    lines = jobs.get(ATTESTATION_JOB, [])
    needs: set[str] = set()
    for index, line in enumerate(lines):
        flow = re.match(r"^    needs:\s*\[(.*)\]\s*$", line)
        if flow:
            needs.update(item.strip() for item in flow.group(1).split(","))
        elif line.rstrip() == "    needs:":
            for entry in lines[index + 1 :]:
                item = re.match(r"^      - ([A-Za-z0-9_-]+)\s*$", entry)
                if not item:
                    break
                needs.add(item.group(1))
    return needs


def _unreviewed_image_build_jobs(jobs: dict[str, list[str]]) -> list[str]:
    """Jobs other than the four reviewed image builds that build an image,
    and ECM build jobs that reference the MCP server tree."""
    unreviewed = []
    for name, lines in jobs.items():
        if name in MCP_BUILD_JOBS:
            continue
        builds = any(
            "docker/build-push-action@" in line or _IMAGE_BUILD_COMMAND.search(line)
            for line in lines
        )
        if name in ECM_BUILD_JOBS:
            if any("mcp-server" in line for line in lines):
                unreviewed.append(name)
        elif builds:
            unreviewed.append(name)
    return unreviewed


def _job_lines(workflow: str, job: str) -> list[str] | None:
    """The job's non-comment lines, or None when the job is absent."""
    lines = workflow.split("\n")
    try:
        start = lines.index(f"  {job}:") + 1
    except ValueError:
        return None
    end = next(
        (i for i in range(start, len(lines)) if _JOB_HEADER.match(lines[i])),
        len(lines),
    )
    return [line for line in lines[start:end] if not line.lstrip().startswith("#")]


def _sole_build_push_settings(job_lines: list[str]) -> list[str] | None:
    """The `with:` lines of the job's only build-push step, else None."""
    build_steps = [
        i
        for i, line in enumerate(job_lines)
        if re.match(r"^      (- |  )uses: docker/build-push-action@", line)
    ]
    if len(build_steps) != 1:
        return None
    step_start = build_steps[0]
    while not _STEP_START.match(job_lines[step_start]):
        step_start -= 1
        if step_start < 0:
            return None
    step_end = next(
        (
            i
            for i in range(step_start + 1, len(job_lines))
            if _STEP_START.match(job_lines[i])
        ),
        len(job_lines),
    )
    step = job_lines[step_start:step_end]
    if "        with:" not in step:
        return None
    settings = step[step.index("        with:") + 1 :]
    return settings[
        : next(
            (i for i, line in enumerate(settings) if not line.startswith("          ")),
            len(settings),
        )
    ]


def _ecm_build_refreshes_upgrade(workflow: str, job: str) -> bool:
    """Bead wf6dq.24: every ECM build runs the runtime-base upgrade fresh.

    Require exactly one build-push step whose `build-args: |` block carries
    the literal per-run-attempt nonce line, the nonce name nowhere else in
    the job (a later duplicate build-arg wins), and no other image build
    command in any step. Comment lines are ignored; any other shape fails
    closed.
    """
    job_lines = _job_lines(workflow, job)
    if job_lines is None:
        return False
    if any(_IMAGE_BUILD_COMMAND.search(line) for line in job_lines):
        return False
    if sum(ECM_UPGRADE_NONCE in line for line in job_lines) != 1:
        return False
    settings = _sole_build_push_settings(job_lines)
    if settings is None or "          build-args: |" not in settings:
        return False
    block = settings[settings.index("          build-args: |") + 1 :]
    block = block[
        : next(
            (i for i, line in enumerate(block) if not line.startswith("            ")),
            len(block),
        )
    ]
    return "            " + ECM_UPGRADE_NONCE_BUILD_ARG in block


def _runtime_base_reads_upgrade_nonce(dockerfile: str) -> bool:
    """Bead wf6dq.24: the upgrade RUN's cache key includes the nonce.

    The runtime-base stage must declare exactly `ARG ECM_ALPINE_UPGRADE_NONCE`
    (no default) before every RUN that runs `apk upgrade`, and each such RUN
    must read the value.
    """
    try:
        stages = _docker_stages(dockerfile, "Dockerfile")
    except SbomError:
        return False
    declaring = [
        stage
        for stage in stages
        if any(
            kind == "ARG" and args.split("=", 1)[0] == ECM_UPGRADE_NONCE
            for kind, args, _line in stage["instructions"]
        )
    ]
    if [stage["alias"] for stage in declaring] != [ECM_UPGRADE_STAGE]:
        return False
    instructions = [(kind, args) for kind, args, _line in declaring[0]["instructions"]]
    declarations = [
        index
        for index, (kind, args) in enumerate(instructions)
        if kind == "ARG" and args.split("=", 1)[0] == ECM_UPGRADE_NONCE
    ]
    if len(declarations) != 1 or instructions[declarations[0]][1] != ECM_UPGRADE_NONCE:
        return False
    declared_at = declarations[0]
    upgrades = [
        index
        for index, (kind, args) in enumerate(instructions)
        if kind == "RUN" and "apk upgrade" in args
    ]
    return bool(upgrades) and all(
        index > declared_at
        and re.search(r"\$\{?" + ECM_UPGRADE_NONCE + r"\b", instructions[index][1])
        for index in upgrades
    )


def _mcp_build_is_uncached(workflow: str, job: str) -> bool:
    """Bead wf6dq.23: the MCP image build must not reuse BuildKit layer cache.

    BuildKit keys the `apk upgrade` layer on the base digest and the RUN text,
    never on the Alpine package index. A cached layer therefore silently skips
    every Alpine security fix released after it was written, until a scan
    blocks the publish. Require exactly one build-push step whose own `with:`
    block sets the literal `no-cache: true`, exactly one `no-cache` key in the
    job, no cache import or export anywhere in the job, and no other image
    build command (buildx, bake, docker build, buildctl and the like) in any
    of its steps. Comment lines are ignored; any other shape fails closed.
    """
    job_lines = _job_lines(workflow, job)
    if job_lines is None:
        return False
    if any("cache-from" in line or "cache-to" in line for line in job_lines):
        return False
    if any(_IMAGE_BUILD_COMMAND.search(line) for line in job_lines):
        return False
    if sum(line.strip().startswith("no-cache:") for line in job_lines) != 1:
        return False
    settings = _sole_build_push_settings(job_lines)
    return settings is not None and "          no-cache: true" in settings


def check_repository(root: Path) -> list[str]:
    failures: list[str] = []
    build = (root / POLICY_FILES[0]).read_text(encoding="utf-8")
    publish = (root / POLICY_FILES[1]).read_text(encoding="utf-8")
    release = (root / POLICY_FILES[2]).read_text(encoding="utf-8")
    dockerfile = (root / POLICY_FILES[3]).read_text(encoding="utf-8")
    mcp_dockerfile = (root / POLICY_FILES[4]).read_text(encoding="utf-8")

    mcp_base_images = _FROM.findall(mcp_dockerfile)
    if mcp_base_images != [MCP_BASE_IMAGE]:
        failures.append(
            "MCP image must use the reviewed Alpine base digest: "
            f"expected {MCP_BASE_IMAGE}, found {mcp_base_images}"
        )
    canonical_mcp = _has_canonical_mcp_instructions(mcp_dockerfile)
    for package in ("libcrypto3", "libssl3"):
        required = f"{package}>={MCP_OPENSSL_MINIMUM}"
        if not canonical_mcp:
            failures.append(
                "MCP image must enforce the reviewed OpenSSL package floor: "
                f"'{required}' requires the canonical MCP Docker instruction sequence"
            )
    if not canonical_mcp:
        failures.append(
            "MCP image must enforce the reviewed libuuid package floor: "
            "'libuuid>=2.42.3-r1' requires the canonical MCP Docker instruction sequence"
        )
        for package in ("musl", "musl-utils"):
            failures.append(
                "MCP image must enforce the reviewed musl package floor: "
                f"'{package}>=1.2.6-r3' requires the canonical MCP Docker instruction sequence"
            )
        failures.append(
            "MCP image must enforce the reviewed sqlite-libs package floor: "
            "'sqlite-libs>=3.54.1-r1' requires the canonical MCP Docker instruction sequence"
        )
        failures.append(
            "MCP image must enforce the reviewed busybox package floor: "
            "'busybox>=1.37.0-r35' requires the canonical MCP Docker instruction sequence"
        )
        failures.append(
            "MCP image must ship without pip: the exact pip removal after the "
            "requirements install requires the canonical MCP Docker instruction sequence"
        )

    if "pip-audit -r mcp-server/requirements.txt" not in build:
        failures.append("MCP dependency audit is absent from the publication workflow")
    if (
        "pip-audit -r backend/tests/fixtures/mcp_vulnerable_requirements.txt"
        not in build
        or "pip-audit accepted the deliberately vulnerable MCP fixture" not in build
    ):
        failures.append("MCP dependency audit vulnerable-fixture self-test is absent")
    robust_fixture_matcher = (
        "grep -Eq '^starlette[[:space:]]+0\\.27\\.0[[:space:]]+[^[:space:]]+'"
    )
    if robust_fixture_matcher not in build:
        failures.append("MCP vulnerable-fixture matcher is output-format brittle")
    if "workflows: [Tests, Build and Push Docker Image]" not in publish:
        failures.append("publication is not triggered by both verification workflows")
    # Both phases of the publish decision (run evidence, then the Build
    # attestation) go through the policy script. The docs-only successor
    # check (bead fapr2) is a third call: it only decides whether a moved
    # branch head leaves the candidate current, which both decision calls
    # re-judge themselves from the same compare evidence.
    decision_calls = re.findall(
        r"decision=\$\(python scripts/image_publish_policy\.py \\\n\s+--trigger ",
        publish,
    )
    if len(decision_calls) != 2:
        failures.append("publication does not enforce the exact-SHA policy")

    jobs = _workflow_jobs(build)
    if jobs is None:
        failures.append("build.yml has no top-level jobs: block")
        jobs = {}
    attestation_needs = _attestation_needs(jobs)
    for required in ATTESTATION_MCP_NEEDS:
        if required not in attestation_needs:
            failures.append("candidate attestation is not gated by both MCP architectures")
    for name in _unreviewed_image_build_jobs(jobs):
        failures.append(
            f"unreviewed image build in job {name}: only build-mcp-amd64 and "
            "build-mcp-arm64 may build the MCP image, and only build-amd64 and "
            "build-arm64 may build the ECM image"
        )
    for job in MCP_BUILD_JOBS:
        if not _mcp_build_is_uncached(build, job):
            failures.append(
                f"MCP image job {job} must build without layer cache: a cached "
                "'apk upgrade' layer skips Alpine security fixes; require "
                "'no-cache: true' on its one build-push step and no cache-from/cache-to"
            )
    for job in ECM_BUILD_JOBS:
        if not _ecm_build_refreshes_upgrade(build, job):
            failures.append(
                f"ECM image job {job} must run the runtime-base apk upgrade fresh: "
                "a cached 'apk upgrade' layer skips Alpine security fixes; require "
                f"'{ECM_UPGRADE_NONCE_BUILD_ARG}' once in the build-args of its one "
                "build-push step and no other image build command"
            )
    if not _runtime_base_reads_upgrade_nonce(dockerfile):
        failures.append(
            f"Dockerfile {ECM_UPGRADE_STAGE} must declare ARG {ECM_UPGRADE_NONCE} "
            "(no default) before its apk upgrade RUN and read it there, so each "
            "CI build's per-run nonce runs the upgrade fresh"
        )
    for job in ("trivy-scan-mcp-amd64:", "trivy-scan-mcp-arm64:"):
        if job not in build:
            failures.append(f"MCP image scan job missing: {job[:-1]}")
    mcp_scan_section = build[
        build.index("  trivy-scan-mcp-amd64:") : build.index("  attest-image-candidates:")
    ]
    if "ignore-unfixed:" in mcp_scan_section:
        failures.append("MCP image scans ignore unfixed Critical/High findings")
    # Four image scans: ECM amd64, ECM arm64, and both MCP architectures.
    # Every published architecture is scanned on the same bar, which is why
    # the floor is four and not three.
    #
    # Count settings, not prose. These literals also appear inside build.yml's
    # own comments describing the policy, and a raw whole-file count therefore
    # reads those comments as scans: with the comment block that documents this
    # very floor in place, deleting the ECM amd64 scan job outright still left
    # five `exit-code` and four `severity` matches, so the floor passed on three
    # real scans. Comment lines are stripped first so the count is of settings
    # a runner would actually apply.
    build_settings = "\n".join(
        line for line in build.splitlines() if not line.lstrip().startswith("#")
    )
    for setting in ("exit-code: '1'", "severity: 'CRITICAL,HIGH'"):
        if build_settings.count(setting) < 4:
            failures.append(f"MCP image scans do not enforce {setting}")
    if "outputs: type=oci" not in build or "candidate_image.py digest" not in build:
        failures.append("MCP candidates do not produce verified OCI digests")
    if "skopeo copy --preserve-digests" not in publish:
        failures.append("publication does not preserve verified candidate digests")
    if "docker/build-push-action" in publish:
        failures.append("publication rebuilds instead of promoting verified candidates")
    verification = build[build.index("  build-amd64:") :]
    if "packages: write" in verification or "docker/login-action" in verification:
        failures.append("verification jobs retain registry write authority")

    for workflow_name, workflow in (
        ("build.yml", build),
        ("publish-images.yml", publish),
        ("release-cut-gate.yml", release),
    ):
        for reference in _USES.findall(workflow):
            if reference.startswith("./"):
                continue
            _, separator, revision = reference.rpartition("@")
            if not separator or not _FULL_SHA.fullmatch(revision):
                failures.append(
                    f"immutable action requirement violated in {workflow_name}: {reference}"
                )

    for name, contents in (("Dockerfile", dockerfile), ("mcp-server/Dockerfile", mcp_dockerfile)):
        try:
            parse_dockerfile_images(contents, name)
        except SbomError as exc:
            failures.append(f"digest-pinned FROM/COPY requirement violated in {name}: {exc}")

    try:
        validate_native_runtime_docker_contract(dockerfile, "Dockerfile")
    except SbomError as exc:
        failures.append(f"reviewed ECM native contract violated: {exc}")

    if "RUN npm ci" not in dockerfile or "RUN npm install" in dockerfile:
        failures.append("npm production build must install from the lockfile with npm ci")

    if "ref: beads" not in release or "authoritative-board/.beads/issues.jsonl" not in release:
        failures.append("release gate does not read the authoritative board branch")

    return failures


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    failures = check_repository(root)
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print("MCP publication supply-chain policy: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
