"""Real native Python application gates cannot masquerade as whole-image approval."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_native_application_uses_hash_bound_wheels_and_the_unmodified_full_gate():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-python.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["application"]
    assert job["strategy"]["matrix"]["include"] == [
        {"arch": "amd64", "machine": "x86_64", "runner": "ubuntu-24.04"},
        {"arch": "arm64", "machine": "aarch64", "runner": "ubuntu-24.04-arm"},
    ]
    assert "not whole-image acceptance" in job["name"]
    steps = job["steps"]
    assert all(
        re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
        for step in steps
        if "uses" in step
    )
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "prepare_musllinux_wheels.py" in commands
    assert "--network none" in commands and "TMPDIR=/proof/results" in commands
    assert (
        "--subset" not in commands
        and "setup-qemu" not in commands
        and "docker push" not in commands
    )
    dockerfile = (ROOT / "docker/alpine-native/Dockerfile.backend-test").read_text()
    assert "--require-hashes" in dockerfile
    assert "inventory_musllinux_wheels.py --verify" in dockerfile
    assert "--site-packages /proof/venv/lib/python3.12/site-packages" in dockerfile
    assert 'CMD ["bash", "scripts/backend-gate.sh"]' in dockerfile
    assert "test ! -e /opt/venv" in dockerfile


def test_results_upload_never_follows_a_symlink_out_of_the_results_tree():
    """TMPDIR=/proof/results puts pytest's tmp dirs in the uploaded directory.

    upload-artifact follows symlinks, so one leftover ``data -> /`` from a test
    walked the runner's whole filesystem and failed with EACCES on
    /boot/efi (PRs #1111/#1112, bead enhancedchannelmanager-nz8q4). Every
    symlink in the results tree is deleted, not followed, before upload.
    """
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-python.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["application"]["steps"]
    upload = next(
        i for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert steps[upload]["with"]["path"] == "${{ runner.temp }}/python-results/"
    retain = steps[upload - 1]
    assert retain["name"] == "Retain installed-byte and complete backend test evidence"
    assert retain["if"] == "always()"
    lines = [line.strip() for line in retain["run"].splitlines()]
    prune = 'find "$RUNNER_TEMP/python-results" -type l -print -delete'
    assert prune in lines
    # After the copy that brings the pytest tmp dirs in, not before it.
    copy = 'docker cp ecm-alpine-python-gate:/proof/results/. "$RUNNER_TEMP/python-results/"'
    assert lines.index(prune) > lines.index(copy)
    # `find` without -L/-follow never descends through the links it deletes.
    assert " -L " not in retain["run"] and "-follow" not in retain["run"]


def _retain_step():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-python.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["application"]["steps"]
    upload = next(
        i for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    return steps[upload - 1]


def test_job_timeout_leaves_headroom_over_the_slowest_green_run():
    """A fully green 57-minute run was cancelled at the old 60-minute bound.

    Bead enhancedchannelmanager-wf6dq.5. 75 is a bounded stopgap, not a
    licence to grow without limit.
    """
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-python.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert workflow["jobs"]["application"]["timeout-minutes"] == "75"


def test_results_hold_no_pytest_basetemp_by_the_time_they_are_uploaded(tmp_path):
    """Run the retain step's real prune lines against a results tree.

    TMPDIR=/proof/results puts pytest's basetemp (pytest-of-*) in the uploaded
    directory; 121,604 such files ate the job's remaining time (bead
    enhancedchannelmanager-wf6dq.5). Evidence files must survive; every
    pytest-of-* tree must be gone. The docker steps are skipped, only the
    find/test lines that follow the copy are executed.
    """
    import os
    import subprocess

    retain = _retain_step()["run"].splitlines()
    # Everything after the `fi` that closes the docker-copy block.
    fi_at = next(i for i, line in enumerate(retain) if line.strip() == "fi")
    post_copy = "\n".join(
        line for line in retain[fi_at + 1:]
        if line.strip() and not line.strip().startswith("#")
    )
    assert "pytest-of-" in post_copy

    results = tmp_path / "python-results"
    base = results / "ecm-gate-abc" / "pytest-of-appuser" / "pytest-0" / "t1" / "lib64"
    base.mkdir(parents=True)
    (base / "fake.so").write_text("x")
    (results / "pytest-of-appuser" / "pytest-1").mkdir(parents=True)
    (results / "ecm-gate-abc" / "receipt.json").write_text("{}")
    (results / "junit.xml").write_text("<testsuites/>")
    (results / "backend-gate.log").write_text("ok")

    env = dict(os.environ, RUNNER_TEMP=str(tmp_path))
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", post_copy],
        env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert not list(results.rglob("pytest-of-*"))
    assert (results / "ecm-gate-abc" / "receipt.json").is_file()
    assert (results / "junit.xml").is_file()
    assert (results / "backend-gate.log").is_file()


def test_prune_guard_fails_loudly_when_a_pytest_basetemp_survives(tmp_path):
    """The check must be able to fail: a surviving pytest-of-* tree is an error."""
    import os
    import subprocess

    guard = next(
        line.strip() for line in _retain_step()["run"].splitlines()
        if line.strip().startswith("test -z") and "pytest-of-" in line
    )
    results = tmp_path / "python-results"
    (results / "pytest-of-appuser").mkdir(parents=True)
    env = dict(os.environ, RUNNER_TEMP=str(tmp_path))
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", guard], env=env)
    assert done.returncode != 0
