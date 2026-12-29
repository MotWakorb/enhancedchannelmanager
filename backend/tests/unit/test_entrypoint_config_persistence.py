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

Bead enhancedchannelmanager-bvic4 added two recordings from throwaway
``--rm`` containers: ``container_tmpfs_config`` (``--tmpfs /config``) and
``container_bind_mount_with_space`` (a bind mount at ``/my config``, which the
kernel writes as ``/my\\040config``). Two edits were made to those recordings:
the bind source root (field 4) is replaced with ``/srv/ecm-bind``, and the
recording image's own ``VOLUME /data`` line is dropped, because an ECM
container has neither.

Layer note: shell-level behavioral tests over the real ``entrypoint.sh``,
driven by recorded real ``mountinfo`` files.
"""
import re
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
# or "back up" loses the operator's data. Condensed by bead
# enhancedchannelmanager-4ysp0 with the meaning bead 0ichz set: copy the whole
# directory out while running, do not stop a --rm container, and a Settings
# backup alone is not enough.
EXPECTED_COPY_OUT_ADVICE = (
    "  Already have data here? Copy the whole /config directory out while the container is still running:",
    "  'docker cp <container>:/config ./ecm-config-copy'. Do NOT stop the container first: a container",
    "  started with --rm is deleted when it stops, and its data goes with it. A Settings -> Backup & Restore",
    "  backup is not enough on its own: it does not restore ECM accounts, rules or schedules.",
)

# The step-by-step recovery article ("No mounted config: rescue your data" in
# docs/user_guide/troubleshooting/container-wont-start.md), on the published
# user guide. Runbooks are excluded from the public site, so the operator link
# is the user-guide article, not docs/runbooks/container-preflight-failure.md.
RECOVERY_ARTICLE_PATH = (
    "user_guide/troubleshooting/container-wont-start/"
    "#no-mounted-config-rescue-your-data"
)
EXPECTED_RECOVERY_LINK = (
    "  Step-by-step recovery: https://motwakorb.github.io/enhancedchannelmanager/"
    + RECOVERY_ARTICLE_PATH
)

_ANSI = re.compile(r"(\x1b|\\033)\[[0-9;]*m")


def _plain_lines(out):
    """Output lines with colour codes removed, real or literal."""
    return [_ANSI.sub("", line) for line in out.splitlines()]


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

    def test_unreadable_mountinfo_does_not_claim_persistence_either(self, tmp_path):
        # Bead bvic4: "cannot tell" used to print the reassuring
        # "data persists" line. Unknown is unknown in both directions.
        rc, out = _run_check("/config", tmp_path / "nope")
        assert rc == 0
        assert "persists" not in out
        assert "Could not tell whether /config is on a mounted volume" in out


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

    @pytest.mark.parametrize(
        "fixture", ["container_no_mount", "container_tmpfs_config"],
    )
    def test_warning_links_the_recovery_article(self, fixture):
        # Bead mevqr: the warning's last line points at the full rescue
        # sequence (copy out, verify, mount, recreate, verify recovery).
        _rc, out = _run_check("/config", _fixture(fixture))
        lines = _plain_lines(out)
        assert lines[-1] == EXPECTED_RECOVERY_LINK

    def test_recovery_link_is_on_the_published_user_guide(self):
        # The link must use mkdocs.yml's site_url, and must not point into a
        # directory exclude_docs keeps off the public site.
        mkdocs = (BACKEND_DIR.parent / "mkdocs.yml").read_text()
        site_url = re.search(r"^site_url:\s*(\S+)\s*$", mkdocs, re.M).group(1)
        assert EXPECTED_RECOVERY_LINK.strip() == (
            "Step-by-step recovery: " + site_url + RECOVERY_ARTICLE_PATH
        )
        assert "\n  /user_guide/\n" not in mkdocs
        assert "\n  /runbooks/\n" in mkdocs

    def test_copy_out_advice_is_advisory_not_fatal(self):
        rc, _ = _run_check("/config", _fixture("container_no_mount"))
        assert rc == 0

    @pytest.mark.parametrize(
        "fixture", ["container_no_mount", "container_tmpfs_config"],
    )
    def test_warning_is_one_headline_not_a_wall_of_glyphs(self, fixture):
        # Bead 4ysp0 (1): twelve stacked "!" lines on every startup earn a
        # "yeah yeah" on day one. One glyph carries the severity; the rest
        # are indented detail lines that belong to it.
        _rc, out = _run_check("/config", _fixture(fixture))
        lines = _plain_lines(out)
        assert [l for l in lines if l.startswith("! ")] == [
            next(l for l in lines if "DATA IS NOT PERSISTENT" in l)
        ]
        details = [l for l in lines if l.startswith("  ")]
        assert len(details) <= 8
        assert len(lines) == len(details) + 1

    def test_in_memory_warning_keeps_the_same_copy_out_advice(self):
        _rc, out = _run_check("/config", _fixture("container_tmpfs_config"))
        assert "stops, restarts or is recreated" in out
        for line in EXPECTED_COPY_OUT_ADVICE:
            assert line in out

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


# The image's awk is BusyBox; developer hosts usually have gawk or mawk. The
# escape handling and ENVIRON lookup must behave the same in all three.
_AWKS = {
    "gawk": shutil.which("gawk"),
    "mawk": shutil.which("mawk"),
    "busybox": shutil.which("busybox"),
}


@pytest.fixture(params=sorted(_AWKS))
def awk_env(request, tmp_path):
    """A PATH whose first ``awk`` is the parametrized implementation."""
    binary = _AWKS[request.param]
    if binary is None:
        pytest.skip(f"{request.param} not installed on this host")
    bin_dir = tmp_path / f"awk-{request.param}"
    bin_dir.mkdir()
    # BusyBox dispatches on argv[0], so a symlink named awk selects its applet.
    link = bin_dir / "awk"
    link.symlink_to(binary)
    try:
        yield {"PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin"}
    finally:
        # The link points outside tmp_path; leave nothing for a results
        # upload to follow (bead enhancedchannelmanager-nz8q4).
        if link.is_symlink():
            link.unlink()


def _mountinfo(tmp_path, *lines):
    path = tmp_path / "mountinfo"
    path.write_text(
        "1 0 0:1 / / rw - overlay overlay rw\n" + "".join(l + "\n" for l in lines)
    )
    return path


class TestInMemoryMountsAreNotPersistence:
    """Bead bvic4 (1): a tmpfs at CONFIG_DIR is a mount, but it is lost on
    every restart, never mind a recreate. Reporting it as "data persists" is
    the false reassurance the persistence check exists to prevent."""

    def test_recorded_tmpfs_config_warns(self, awk_env):
        rc, out = _run_check("/config", _fixture("container_tmpfs_config"), awk_env)
        assert rc == 0, "the warning stays advisory"
        assert "DATA IS NOT PERSISTENT" in out
        assert "in-memory" in out and "tmpfs" in out
        assert "persists across" not in out

    def test_ramfs_warns(self, tmp_path, awk_env):
        mi = _mountinfo(tmp_path, "2 1 0:2 / /config rw - ramfs ramfs rw")
        _rc, out = _run_check("/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out and "ramfs" in out

    def test_tmpfs_on_a_parent_warns(self, tmp_path, awk_env):
        mi = _mountinfo(tmp_path, "2 1 0:2 / /srv rw - tmpfs tmpfs rw")
        _rc, out = _run_check("/srv/ecm/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out

    def test_volume_below_a_tmpfs_parent_counts(self, tmp_path, awk_env):
        # The mount nearest CONFIG_DIR is the one that holds the data.
        mi = _mountinfo(
            tmp_path,
            "2 1 0:2 / /srv rw - tmpfs tmpfs rw",
            "3 2 8:1 / /srv/ecm rw - ext4 /dev/sda1 rw",
        )
        _rc, out = _run_check("/srv/ecm/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" not in out
        assert "persists" in out

    def test_tmpfs_below_a_volume_parent_warns(self, tmp_path, awk_env):
        mi = _mountinfo(
            tmp_path,
            "2 1 8:1 / /srv rw - ext4 /dev/sda1 rw",
            "3 2 0:2 / /srv/config rw - tmpfs tmpfs rw",
        )
        _rc, out = _run_check("/srv/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out

    def test_a_tmpfs_stacked_over_a_volume_wins(self, tmp_path, awk_env):
        # Same mount point twice: the later line is mounted on top.
        mi = _mountinfo(
            tmp_path,
            "2 1 8:1 / /config rw - ext4 /dev/sda1 rw",
            "3 2 0:2 / /config rw - tmpfs tmpfs rw",
        )
        _rc, out = _run_check("/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out

    def test_optional_fields_do_not_shift_the_fstype(self, tmp_path, awk_env):
        # Field 7 onward is a variable-length list of optional fields ended
        # by "-"; the filesystem type is the field after the separator.
        mi = _mountinfo(
            tmp_path,
            "2 1 0:2 / /config rw shared:1 master:2 - tmpfs tmpfs rw",
        )
        _rc, out = _run_check("/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out


class TestKernelEscapedMountPoints:
    """Bead bvic4 (2): the kernel octal-escapes space, tab, newline and
    backslash in the mount point field; CONFIG_DIR is the raw path."""

    def test_recorded_bind_mount_with_a_space_counts(self, awk_env):
        rc, out = _run_check(
            "/my config", _fixture("container_bind_mount_with_space"), awk_env,
        )
        assert rc == 0
        assert "DATA IS NOT PERSISTENT" not in out
        assert "persists" in out

    def test_escaped_parent_with_a_tab_counts(self, tmp_path, awk_env):
        mi = _mountinfo(tmp_path, "2 1 8:1 / /srv/a\\011b rw - ext4 /dev/sda1 rw")
        _rc, out = _run_check("/srv/a\tb/config", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" not in out

    def test_escaped_backslash_counts(self, tmp_path, awk_env):
        mi = _mountinfo(tmp_path, "2 1 8:1 / /a\\134b rw - ext4 /dev/sda1 rw")
        _rc, out = _run_check("/a\\b", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" not in out

    def test_a_literal_backslash_sequence_is_not_unescaped_twice(
        self, tmp_path, awk_env
    ):
        # A directory literally named "/a\040b" is written "/a\134040b". It
        # must not be confused with "/a b".
        mi = _mountinfo(tmp_path, "2 1 8:1 / /a\\134040b rw - ext4 /dev/sda1 rw")
        _rc, out = _run_check("/a b", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" in out
        _rc, out = _run_check("/a\\040b", mi, awk_env)
        assert "DATA IS NOT PERSISTENT" not in out

    def test_unescaped_neighbour_is_still_not_a_match(self, awk_env):
        # The space fixture has /my\040config; plain /my is not under it.
        _rc, out = _run_check(
            "/my", _fixture("container_bind_mount_with_space"), awk_env,
        )
        assert "DATA IS NOT PERSISTENT" in out
