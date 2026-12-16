"""CI pulls Docker Hub images through mirror.gcr.io, by digest only.

GitHub-hosted runners carry a preconfigured Docker Hub login. When Docker Hub
rejects it (actions/runner-images#15549, "unauthorized: incorrect username or
password"), every pull from docker.io fails, including the BuildKit daemon
image and every base image a Dockerfile names. CI therefore reaches Docker Hub
content through Google's pull-through mirror, mirror.gcr.io. The mirror cannot
change what is built, because every Docker Hub reference CI uses is pinned to a
digest. The policy pinned here:

* every setup-buildx-action step gives BuildKit a registry mirror for
  docker.io: `buildkitd-config-inline` with `[registry."docker.io"]` and
  `mirrors = ["mirror.gcr.io"]`, over HTTPS. BuildKit tries the mirror first
  and falls back to docker.io when the mirror does not have the image. (The
  daemon image itself is pinned in test_buildkit_daemon_pin.py.)
* every external image in a FROM line of a Dockerfile that a workflow builds is
  pinned to a sha256 digest, so mirror and origin can only serve the same bytes.
* nothing else in a workflow pulls through the runner's own Docker daemon:
  no `docker pull`, no service containers, no job `container:`, and every
  `docker run` / `docker create` passes `--pull never`.

Run: python -m pytest --no-cov tests/unit/test_ci_registry_mirror.py
"""

from __future__ import annotations

import copy
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from .test_buildkit_daemon_pin import _inputs, _setup_buildx_steps, _workflow_files

ROOT = Path(__file__).resolve().parents[3]
MIRROR = "mirror.gcr.io"
MIRROR_CONFIG = '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]\n'
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


# ---------------------------------------------------------------- BuildKit


def mirror_violations(documents: dict[str, dict]) -> list[str]:
    violations = []
    for where, step in _setup_buildx_steps(documents):
        settings = step.get("with") or {}
        if _inputs(settings, "buildkitd-config"):
            violations.append(f"{where}: a buildkitd-config file would compete with the inline mirror config")
        inline = _inputs(settings, "buildkitd-config-inline")
        if len(inline) != 1:
            violations.append(f"{where}: needs exactly one buildkitd-config-inline, found {len(inline)}")
            continue
        try:
            config = tomllib.loads(inline[0])
        except tomllib.TOMLDecodeError as error:
            violations.append(f"{where}: buildkitd-config-inline is not TOML: {error}")
            continue
        registries = config.get("registry") or {}
        hub = registries.get("docker.io") or {}
        if hub.get("mirrors") != [MIRROR]:
            violations.append(f"{where}: docker.io mirrors are {hub.get('mirrors')!r}, not [{MIRROR!r}]")
        for host in ("docker.io", MIRROR):
            entry = registries.get(host) or {}
            for unsafe in ("http", "insecure"):
                if entry.get(unsafe):
                    violations.append(f"{where}: registry {host} sets {unsafe} = true")
    return violations


@pytest.fixture(scope="module")
def documents() -> dict[str, dict]:
    return _workflow_files()


def test_every_setup_buildx_step_mirrors_docker_hub(documents):
    steps = list(_setup_buildx_steps(documents))
    assert len(steps) >= 7, [where for where, _ in steps]
    assert mirror_violations(documents) == []


@pytest.fixture
def mirrored(documents) -> dict[str, dict]:
    mirrored = copy.deepcopy(documents)
    for _, step in _setup_buildx_steps(mirrored):
        step.setdefault("with", {})["buildkitd-config-inline"] = MIRROR_CONFIG
    return mirrored


def test_mirrored_copy_is_compliant(mirrored):
    assert mirror_violations(mirrored) == []


def _with_config(documents, value, **extra):
    mutated = copy.deepcopy(documents)
    step = next(step for where, step in _setup_buildx_steps(mutated) if where.startswith(".github/workflows/build.yml:"))
    settings = step.setdefault("with", {})
    if value is None:
        settings.pop("buildkitd-config-inline", None)
    else:
        settings["buildkitd-config-inline"] = value
    settings.update(extra)
    return mutated


@pytest.mark.parametrize(
    "value",
    [
        None,  # the pre-mirror configuration
        "",
        '[registry."docker.io"]\n  mirrors = []\n',
        '[registry."docker.io"]\n  mirrors = ["example.com"]\n',
        '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io", "example.com"]\n',
        '[registry."ghcr.io"]\n  mirrors = ["mirror.gcr.io"]\n',  # wrong registry
        '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]\n[registry."mirror.gcr.io"]\n  http = true\n',
        '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]\n[registry."mirror.gcr.io"]\n  insecure = true\n',
        "[registry.docker.io\n",  # not TOML
    ],
)
def test_mirror_check_rejects_missing_or_wrong_mirrors(mirrored, value):
    assert mirror_violations(_with_config(mirrored, value))


def test_mirror_check_rejects_a_competing_config_file(mirrored):
    assert mirror_violations(_with_config(mirrored, MIRROR_CONFIG, **{"buildkitd-config": "buildkitd.toml"}))


def test_mirror_check_accepts_extra_buildkitd_settings(mirrored):
    extra = MIRROR_CONFIG + '[worker.oci]\n  max-parallelism = 4\n'
    assert mirror_violations(_with_config(mirrored, extra)) == []


# ------------------------------------------------------- Dockerfile pins


def built_dockerfiles(documents: dict[str, dict]) -> set[str]:
    """Every Dockerfile a workflow builds, through build-push-action or buildx."""
    found = set()
    for path, document in documents.items():
        for job in ((document or {}).get("jobs") or {}).values():
            for step in job.get("steps") or []:
                uses = str(step.get("uses", "")).lower()
                settings = step.get("with") or {}
                if uses.startswith("docker/build-push-action@"):
                    if "file" in settings:
                        found.add(str(settings["file"]).removeprefix("./"))
                    else:
                        context = str(settings.get("context", ".")).removeprefix("./").rstrip("/")
                        found.add(f"{context}/Dockerfile" if context not in ("", ".") else "Dockerfile")
                for match in re.finditer(r"--file[ =](\S+)", str(step.get("run", ""))):
                    found.add(match.group(1).removeprefix("./"))
    return found


def from_violations(text: str, name: str) -> list[str]:
    violations, stages = [], set()
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].upper() != "FROM":
            continue
        words = [word for word in words[1:] if not word.startswith("--")]
        image = words[0]
        if len(words) >= 3 and words[1].upper() == "AS":
            stages.add(words[2].lower())
        if image.lower() == "scratch" or image.lower() in stages:
            continue
        if "$" in image:
            violations.append(f"{name}: FROM {image} cannot be checked for a digest")
        elif not DIGEST.search(image):
            violations.append(f"{name}: FROM {image} is not pinned to a sha256 digest")
    return violations


def test_ci_builds_the_expected_dockerfiles(documents):
    files = built_dockerfiles(documents)
    for expected in (
        "Dockerfile",
        "mcp-server/Dockerfile",
        "docker/alpine-native/Dockerfile.candidate",
        "docker/alpine-native/Dockerfile.backend-test",
    ):
        assert expected in files, sorted(files)


def test_every_base_image_ci_builds_from_is_digest_pinned(documents):
    violations, hub = [], 0
    for name in sorted(built_dockerfiles(documents)):
        text = (ROOT / name).read_text()
        violations += from_violations(text, name)
        hub += len(re.findall(r"^FROM (?:docker\.io/)?(?:library/)?(?:python|node):", text, re.M))
    assert violations == []
    assert hub > 0  # the check above covered real Docker Hub references


@pytest.mark.parametrize(
    "line",
    [
        "FROM python:3.12-alpine3.24",
        "FROM python:3.12-alpine3.24 AS builder",
        "FROM --platform=$BUILDPLATFORM node:22-alpine AS web",
        "FROM docker.io/library/python@sha256:abc",
        "FROM ${BASE_IMAGE}",
        "from python:latest",
    ],
)
def test_from_check_rejects_unpinned_images(line):
    assert from_violations(line, "Dockerfile")


def test_from_check_accepts_digests_stages_and_scratch():
    text = (
        f"FROM python:3.12-alpine3.24@sha256:{'e' * 64} AS base\n"
        "FROM base AS app\nFROM scratch AS out\n"
        f"FROM --platform=linux/amd64 node:22-alpine@sha256:{'1' * 64} AS web\n"
    )
    assert from_violations(text, "Dockerfile") == []


# ---------------------------------------------- runner's Docker daemon


def daemon_pull_violations(documents: dict[str, dict]) -> list[str]:
    violations = []
    for path, document in documents.items():
        for job_id, job in ((document or {}).get("jobs") or {}).items():
            for key in ("services", "container"):
                if job.get(key):
                    violations.append(f"{path}:{job_id}: `{key}:` pulls through the runner's Docker daemon")
            for index, step in enumerate(job.get("steps") or []):
                script = re.sub(r"\\\n", " ", str(step.get("run", "")))
                for line in script.splitlines():
                    words = _shell_words(line)
                    for at, word in enumerate(words[:-1]):
                        if word != "docker" or not _command_position(words, at):
                            continue
                        command = words[at + 1]
                        rest = words[at + 2 :]
                        where = f"{path}:{job_id}:step{index}"
                        if command == "pull" or command == "image" and rest[:1] == ["pull"]:
                            violations.append(f"{where}: docker pull")
                        if command in ("run", "create") and "never" not in _pull_values(rest):
                            violations.append(f"{where}: docker {command} without --pull never")
    return violations


_COMMAND_PREFIXES = frozenset({"then", "do", "else", "if", "while", "until", "!", "exec", "time"})


def _shell_words(line: str) -> list[str]:
    """Split one script line as a shell would, with ; & | ( ) as their own tokens."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return line.split()


def _command_position(words: list[str], at: int) -> bool:
    if at == 0:
        return True
    before = words[at - 1]
    return before in _COMMAND_PREFIXES or all(char in ";&|()" for char in before)


def _pull_values(words: list[str]) -> list[str]:
    values = []
    for at, word in enumerate(words):
        if word == "--pull" and at + 1 < len(words):
            values.append(words[at + 1])
        elif word.startswith("--pull="):
            values.append(word.split("=", 1)[1])
    return values


def test_workflows_do_not_pull_through_the_runner_daemon(documents):
    assert daemon_pull_violations(documents) == []


@pytest.mark.parametrize(
    "run",
    [
        "docker pull python:3.12",
        "docker image pull python:3.12",
        'docker run --rm "$image" true',
        "docker run --rm \\\n  --network none \\\n  python:3.12 true",
        "docker run --pull missing python:3.12 true",
        "docker create python:3.12",
        "true && docker pull python:3.12",
        'id=$(docker run --rm python:3.12 true)',
        "if docker run python:3.12 true; then :; fi",
    ],
)
def test_daemon_check_rejects_pulls(run):
    documents = {"w.yml": {"jobs": {"j": {"steps": [{"run": run}]}}}}
    assert daemon_pull_violations(documents)


@pytest.mark.parametrize("key", ["services", "container"])
def test_daemon_check_rejects_job_containers(key):
    documents = {"w.yml": {"jobs": {"j": {key: {"image": "postgres:16"}, "steps": []}}}}
    assert daemon_pull_violations(documents)


@pytest.mark.parametrize(
    "run",
    [
        'docker run --rm --pull never "$image" true',
        "docker run --rm \\\n  --pull=never \\\n  --network none image true",
        "echo docker run is documented here  # not a docker command",
        "docker image inspect x",
    ],
)
def test_daemon_check_accepts_local_only_runs(run):
    documents = {"w.yml": {"jobs": {"j": {"steps": [{"run": run}]}}}}
    assert daemon_pull_violations(documents) == []
