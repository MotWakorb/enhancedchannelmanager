"""Config-persistence preflight tests (bead enhancedchannelmanager-ebl4n).

Same field case as ``test_entrypoint_interpreter.py``. While diagnosing why
that operator's container would not start, ``docker inspect --format
'{{json .Mounts}}'`` came back as ``[]`` — no bind mount, no named volume.
Everything ECM persists (``settings.json``, ``journal.db``, uploaded logos,
TLS material) lived only in the container's writable layer, while preflight
cheerfully reported::

    ✓ Config directory exists
    ✓ Config directory is writable

Both statements are true and both are dangerously reassuring: the container
recreate that fixes their startup problem would also have destroyed every
byte of their data. Preflight now says so — loudly, and non-fatally, because
a first-run or throwaway container legitimately has no mount.

Detection reads ``/proc/self/mountinfo`` (field 5 is the mount point), which
is the only place both bind mounts and named volumes reliably show up from
inside the container. The fixtures under ``tests/fixtures/mountinfo/`` are
**recorded from real containers** of the published image — no-mount, named
volume, bind mount, and a volume mounted at a parent of CONFIG_DIR — rather
than hand-written shapes.

Layer note: shell-level behavioral tests over the real ``entrypoint.sh``,
driven by recorded real ``mountinfo`` files.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENTRYPOINT = BACKEND_DIR / "entrypoint.sh"
MOUNTINFO_FIXTURES = BACKEND_DIR / "tests" / "fixtures" / "mountinfo"
SH = shutil.which("sh") or "/bin/sh"


# The exact operator guidance for an unmounted config directory. Pinned
# verbatim: a --rm container is deleted on stop, so wording that says "stop"
# or "back up" loses the operator's data.
EXPECTED_COPY_OUT_ADVICE = (
    "  Before recreating, if this container already holds data you care about:",
    "  copy the whole /config directory out while the container is still running,",
    "  for example 'docker cp <container>:/config ./ecm-config-copy'.",
    "  Do NOT stop the container first: a container started with --rm is",
    "  deleted when it stops, and its data goes with it. A backup from",
    "  Settings -> Backup & Restore is not enough on its own, because it does not",
    "  restore ECM accounts, rules or schedules.",
)


def _prelude():
    script = ENTRYPOINT.read_text()
    marker = "check_filesystem() {"
    assert marker in script, "entrypoint.sh check_filesystem moved — update test"
    return script[: script.index(marker)]


def _run_shell(call, args, config_dir, extra_env=None):
    """Run ``call`` after the real entrypoint.sh prelude, with ``args`` as "$@"."""
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "CONFIG_DIR": config_dir,
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [SH, "-c", _prelude() + "\n" + call + ' "$@"\n', "sh", *map(str, args)],
        capture_output=True, text=True, env=env,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _run_check(config_dir, mountinfo=None, extra_env=None):
    """Execute the real check_config_persistence() out of entrypoint.sh.

    The mountinfo path is a function argument (bead nz8q4 item 2), not an
    environment variable, so a test seam cannot become runtime surface.
    """
    args = [] if mountinfo is None else [mountinfo]
    return _run_shell("check_config_persistence", args, config_dir, extra_env)


def _fixture(name):
    path = MOUNTINFO_FIXTURES / f"{name}.txt"
    assert path.exists(), f"missing recorded mountinfo fixture: {path}"
    return path


class TestMountedConfigStaysQuiet:
    """A correctly-mounted container must not be nagged."""

    @pytest.mark.parametrize(
        "fixture",
        ["container_named_volume", "container_bind_mount"],
    )
    def test_named_volume_and_bind_mount_are_recognised(self, fixture):
        rc, out = _run_check("/config", _fixture(fixture))
        assert rc == 0
        assert "DATA IS NOT PERSISTENT" not in out
        assert "persists" in out

    def test_mount_on_a_parent_directory_counts(self):
        # CONFIG_DIR=/srv/ecm/config under a volume mounted at /srv/ecm:
        # the data IS durable, so warning here would be crying wolf.
        rc, out = _run_check("/srv/ecm/config", _fixture("container_mounted_parent"))
        assert rc == 0
        assert "DATA IS NOT PERSISTENT" not in out

    def test_unreadable_mountinfo_does_not_warn(self, tmp_path):
        # If we cannot tell, stay quiet — a false "your data is ephemeral"
        # is worse than no message.
        rc, out = _run_check("/config", tmp_path / "nope")
        assert rc == 0
        assert "DATA IS NOT PERSISTENT" not in out


class TestUnmountedConfigWarnsLoudly:
    """The field case: no mounts at all."""

    def test_writable_layer_only_is_reported(self):
        rc, out = _run_check("/config", _fixture("container_no_mount"))
        # Non-fatal: a first-run/throwaway container is legitimate.
        assert rc == 0, "the mount warning must never fail preflight"
        assert "DATA IS NOT PERSISTENT" in out
        assert "/config" in out
        # Says what is at stake, in the operator's vocabulary...
        assert "settings.json" in out
        assert "journal.db" in out
        # ...names the exact event that destroys it...
        assert "recreate" in out.lower()
        # ...and tells them how to fix it, plus to copy /config out before
        # doing the container recreate that fix calls for.
        assert "-v ecm-config:/config" in out
        # A Configuration backup restores no accounts, rules or schedules, so
        # the old "back up first" advice alone loses data.
        assert "Back up first" not in out
        for line in EXPECTED_COPY_OUT_ADVICE:
            assert line in out

    def test_copy_out_advice_is_advisory_not_fatal(self):
        rc, _ = _run_check("/config", _fixture("container_no_mount"))
        assert rc == 0

    def test_sibling_mounts_are_not_mistaken_for_config(self):
        # The no-mount fixture still contains /proc, /dev, /etc/hosts and
        # friends — a naive substring match over mountinfo would call that
        # a mounted /config.
        _, out = _run_check("/config", _fixture("container_no_mount"))
        assert "DATA IS NOT PERSISTENT" in out

    def test_config_dir_prefix_collision_does_not_count(self, tmp_path):
        # /config-backup must not satisfy the check for /config.
        mountinfo = tmp_path / "mountinfo"
        mountinfo.write_text(
            "1 0 0:1 / / rw - overlay overlay rw\n"
            "2 1 0:2 / /config-backup rw - ext4 /dev/sda1 rw\n"
        )
        _, out = _run_check("/config", mountinfo)
        assert "DATA IS NOT PERSISTENT" in out


class TestPreflightWiring:
    def test_check_runs_as_part_of_preflight(self):
        script = ENTRYPOINT.read_text()
        preflight = script[script.index("run_preflight_checks() {"):]
        assert "check_config_persistence" in preflight

    def test_check_cannot_fail_preflight(self):
        # It must not be chained into FAILED=1 like the fatal checks.
        script = ENTRYPOINT.read_text()
        preflight = script[script.index("run_preflight_checks() {"):]
        line = next(
            l for l in preflight.splitlines() if "check_config_persistence" in l
        )
        assert "FAILED=1" not in line, (
            "the mount warning is advisory — a container without a mount is "
            "legitimate and must still start"
        )


class TestMountinfoIsAParameterNotAnEnvSeam:
    """Bead enhancedchannelmanager-nz8q4 item 2.

    ``ECM_MOUNTINFO`` was a test seam shipped as a public environment
    variable on a rolling image. Setting it once, or inheriting it through a
    copied container environment, silently disabled real mount detection,
    because an unreadable path fails open.
    """

    def test_mountinfo_path_is_taken_from_the_argument(self):
        rc, out = _run_shell(
            "check_config_persistence", [_fixture("container_named_volume")], "/config",
        )
        assert rc == 0
        assert "persists" in out
        assert "DATA IS NOT PERSISTENT" not in out

    def test_an_inherited_ecm_mountinfo_is_ignored(self):
        # The env var points at a "mounted" recording, the argument at the
        # real (unmounted) one. Only the argument may count.
        rc, out = _run_check(
            "/config",
            _fixture("container_no_mount"),
            extra_env={"ECM_MOUNTINFO": str(_fixture("container_named_volume"))},
        )
        assert rc == 0
        assert "DATA IS NOT PERSISTENT" in out

    def test_entrypoint_no_longer_reads_ecm_mountinfo(self):
        code = [
            line
            for line in ENTRYPOINT.read_text().splitlines()
            if not line.lstrip().startswith("#")
        ]
        assert [line for line in code if "ECM_MOUNTINFO" in line] == []

    def test_production_call_reads_the_kernel_mountinfo(self):
        script = ENTRYPOINT.read_text()
        assert "/proc/self/mountinfo" in script
        preflight = script[script.index("run_preflight_checks() {"):]
        line = next(
            l for l in preflight.splitlines() if "check_config_persistence" in l
        )
        # No argument in production: the function defaults to the kernel's.
        assert line.strip() == "check_config_persistence"
