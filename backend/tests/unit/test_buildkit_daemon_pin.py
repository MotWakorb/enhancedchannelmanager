"""Pin the BuildKit daemon image that docker/setup-buildx-action starts.

Bead enhancedchannelmanager-wf6dq.15. Without `driver-opts`, the action's
docker-container builder pulls moby/buildkit:buildx-stable-1, a floating tag,
and that daemon builds the attested image. The policy pinned here:

* every setup-buildx-action step, in every workflow and composite action,
  passes `driver-opts` with
  `image=mirror.gcr.io/moby/buildkit:v<X.Y.Z>@sha256:<digest>`. The image
  comes from Google's Docker Hub mirror because the runners' Docker Hub
  login was rejected (actions/runner-images#15549); the digest fixes the
  content, so the mirror changes only where the bytes come from;
* the digest is the multi-arch index digest, so the AMD64 and ARM64 jobs
  share one pin;
* every step uses the same version and digest, and that pin is the one below,
  so a bump is a reviewed change to this file;
* no step switches to a driver that ignores the image option.

Matching is case-insensitive for the action name and its input names, and
each driver-opts line is split on commas as buildx does, since the last
image= option wins. Out of scope: `append:` nodes, raw `docker buildx create`
run steps, and composite actions deeper than .github/actions/*/.

Run: python -m pytest --no-cov tests/unit/test_buildkit_daemon_pin.py
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SETUP_BUILDX = "docker/setup-buildx-action@"  # compared case-insensitively

# Multi-arch OCI index digest of moby/buildkit:v0.35.1 on Docker Hub, served
# unchanged by mirror.gcr.io.
PINNED_VERSION = "v0.35.1"
PINNED_DIGEST = "sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"
PINNED_IMAGE = f"mirror.gcr.io/moby/buildkit:{PINNED_VERSION}@{PINNED_DIGEST}"

_IMAGE_VALUE = re.compile(
    r"^mirror\.gcr\.io/moby/buildkit:(?P<version>v\d+\.\d+\.\d+)@(?P<digest>sha256:[0-9a-f]{64})$"
)


def _workflow_files() -> dict[str, dict]:
    files = sorted((ROOT / ".github/workflows").glob("*.y*ml")) + sorted(
        (ROOT / ".github/actions").glob("*/action.y*ml")
    )
    return {str(path.relative_to(ROOT)): yaml.safe_load(path.read_text()) for path in files}


def _setup_buildx_steps(documents: dict[str, dict]):
    for path, document in documents.items():
        jobs = {job_id: job.get("steps") or [] for job_id, job in ((document or {}).get("jobs") or {}).items()}
        composite = ((document or {}).get("runs") or {}).get("steps")
        if composite:
            jobs["composite"] = composite
        for job_id, steps in jobs.items():
            for index, step in enumerate(steps):
                if str(step.get("uses", "")).strip().lower().startswith(SETUP_BUILDX):
                    yield f"{path}:{job_id}:step{index}", step


def _inputs(settings: dict, name: str) -> list[str]:
    """Every value given for an action input; Actions input names ignore case."""
    return [str(value) for key, value in settings.items() if str(key).lower() == name]


def pin_violations(documents: dict[str, dict]) -> list[str]:
    violations = []
    pins = set()
    for where, step in _setup_buildx_steps(documents):
        settings = step.get("with") or {}
        for driver in _inputs(settings, "driver"):
            if driver.strip() != "docker-container":
                violations.append(f"{where}: driver {driver!r} ignores the image option")
        # buildx splits every driver-opts line on commas; the last image= wins.
        fields = [
            field.strip()
            for value in _inputs(settings, "driver-opts")
            for line in value.splitlines()
            for field in line.split(",")
        ]
        pairs = [field.split("=", 1) for field in fields if "=" in field]
        images = [value.strip() for key, value in pairs if key.strip().lower() == "image"]
        if len(images) != 1:
            violations.append(f"{where}: needs exactly one driver-opts image=, found {images}")
            continue
        match = _IMAGE_VALUE.match(images[0])
        if not match:
            violations.append(
                f"{where}: image={images[0]!r} is not mirror.gcr.io/moby/buildkit:vX.Y.Z@sha256:<64 hex>"
            )
            continue
        pins.add((match.group("version"), match.group("digest")))
    if len(pins) > 1:
        violations.append(f"setup-buildx-action steps disagree on the BuildKit pin: {sorted(pins)}")
    if pins and pins != {(PINNED_VERSION, PINNED_DIGEST)}:
        violations.append(f"BuildKit pin {sorted(pins)} differs from the reviewed {PINNED_IMAGE}")
    return violations


@pytest.fixture(scope="module")
def documents() -> dict[str, dict]:
    return _workflow_files()


def test_setup_buildx_steps_exist(documents):
    where = [where for where, _ in _setup_buildx_steps(documents)]
    # build.yml alone has four; an empty scan would make the policy vacuous.
    assert len([w for w in where if w.startswith(".github/workflows/build.yml:")]) == 4, where


def test_every_setup_buildx_step_pins_the_buildkit_daemon(documents):
    assert pin_violations(documents) == []


@pytest.fixture
def pinned(documents) -> dict[str, dict]:
    """The real workflows with every setup-buildx-action step pinned.

    Each mutation below breaks exactly one step of this compliant copy, so the
    check is exercised whether or not the checked-in workflows already comply.
    """
    pinned = copy.deepcopy(documents)
    for _, step in _setup_buildx_steps(pinned):
        step.setdefault("with", {})["driver-opts"] = f"image={PINNED_IMAGE}"
    return pinned


def test_pinned_copy_is_compliant(pinned):
    assert pin_violations(pinned) == []


def _with_driver_opts(documents: dict[str, dict], value: str | None, **extra) -> dict[str, dict]:
    mutated = copy.deepcopy(documents)
    step = next(
        step for where, step in _setup_buildx_steps(mutated) if where.startswith(".github/workflows/build.yml:")
    )
    settings = step.setdefault("with", {})
    if value is None:
        settings.pop("driver-opts", None)
    else:
        settings["driver-opts"] = value
    settings.update(extra)
    return mutated


@pytest.mark.parametrize(
    "value",
    [
        None,  # the pre-fix default: buildx-stable-1
        "image=moby/buildkit:buildx-stable-1",
        f"image=moby/buildkit:{PINNED_VERSION}",  # version only
        f"image=moby/buildkit@{PINNED_DIGEST}",  # digest only
        f"image=moby/buildkit:latest@{PINNED_DIGEST}",
        f"image=mirror.gcr.io/moby/buildkit:{PINNED_VERSION}@sha256:{'0' * 63}",  # short digest
        f"image=example.com/buildkit:{PINNED_VERSION}@{PINNED_DIGEST}",  # another image
        # Docker Hub directly, which the runners cannot reach while their
        # preconfigured login is rejected
        f"image=moby/buildkit:{PINNED_VERSION}@{PINNED_DIGEST}",
        f"image=docker.io/moby/buildkit:{PINNED_VERSION}@{PINNED_DIGEST}",
        f"image=mirror.gcr.io/moby/buildkit:{PINNED_VERSION}",  # mirror without the digest
        "network=host",  # driver-opts without an image
        f"image={PINNED_IMAGE}\nimage=moby/buildkit:buildx-stable-1",  # two images
        f"image=mirror.gcr.io/moby/buildkit:v0.35.0@{PINNED_DIGEST}",  # disagrees with the others
        f"image=mirror.gcr.io/moby/buildkit:{PINNED_VERSION}@sha256:{'a' * 64}",  # disagrees with the others
        # buildx splits each line on commas and the last image= wins
        f"image={PINNED_IMAGE}\nnetwork=host,image=moby/buildkit:buildx-stable-1",
    ],
)
def test_pin_check_rejects_unpinned_or_inconsistent_images(pinned, value):
    assert pin_violations(_with_driver_opts(pinned, value))


def test_pin_check_rejects_a_bump_of_every_step_without_updating_this_file(pinned):
    bumped = copy.deepcopy(pinned)
    for _, step in _setup_buildx_steps(bumped):
        step["with"]["driver-opts"] = f"image=mirror.gcr.io/moby/buildkit:v9.9.9@sha256:{'b' * 64}"
    assert any("differs from the reviewed" in violation for violation in pin_violations(bumped))


@pytest.mark.parametrize("key", ["driver", "Driver", "DRIVER"])
def test_pin_check_rejects_a_driver_that_ignores_the_image(pinned, key):
    # Actions input names are case-insensitive.
    assert pin_violations(_with_driver_opts(pinned, f"image={PINNED_IMAGE}", **{key: "docker"}))


@pytest.mark.parametrize("action", ["Docker/setup-buildx-action", "DOCKER/SETUP-BUILDX-ACTION"])
def test_pin_check_sees_setup_buildx_in_any_case(pinned, action):
    mutated = copy.deepcopy(pinned)
    mutated[".github/workflows/build.yml"]["jobs"]["build-amd64"]["steps"].insert(
        1, {"uses": f"{action}@bb05f3f5519dd87d3ba754cc423b652a5edd6d2c"}
    )
    assert pin_violations(mutated)


def test_pin_check_accepts_extra_driver_options(pinned):
    assert pin_violations(_with_driver_opts(pinned, f"network=host\nimage={PINNED_IMAGE}")) == []
