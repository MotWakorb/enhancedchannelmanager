"""CONFIG_DIR is honored end to end by entrypoint.sh (bead enhancedchannelmanager-nz8q4).

``backend/config.py`` and the rest of the application read ``CONFIG_DIR``, and
the image ships ``ENV CONFIG_DIR=/config``, so it is a live operator setting.
The entrypoint used to honor it in exactly one place, the persistence check.
Creating the directory, fixing its ownership, the write probe and the TLS
status check were all hard-coded to ``/config``. With ``CONFIG_DIR=/data`` and
a fresh named volume at ``/data``, preflight endorsed ``/data`` as persistent
and then never chowned it, so the app failed on its first ``settings.json``
write after an all-green preflight.

Making ``CONFIG_DIR`` drive a root ``chown -R`` turns it into a privileged
sink, so the same unsafe-target refusals that guard ``MCP_SECRETS_DIR`` apply.

Layer note: shell-level behavioral tests over the real ``entrypoint.sh``.
``mkdir``, ``chown`` and ``chmod`` are replaced by recording shell functions,
and ``su-exec`` by a stub executable first on ``PATH`` (POSIX sh cannot name a
function ``su-exec``), so the tests see the exact privileged operations the
root-run preflight would perform without needing root. ``mkdir`` really creates
directories inside the test's own tmp tree and only records anything else.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENTRYPOINT = BACKEND_DIR / "entrypoint.sh"
SH = shutil.which("sh") or "/bin/sh"

# Recording stand-ins for the privileged commands check_filesystem runs as
# root. Each call is logged as one "CALL <cmd> <args>" line.
STUBS = r"""
mkdir() {
    echo "CALL mkdir $*"
    for _arg in "$@"; do
        case "$_arg" in
            "$ECM_TEST_ROOT"/*) command mkdir -p "$_arg" ;;
        esac
    done
    return 0
}
chown() { echo "CALL chown $*"; return 0; }
chmod() { echo "CALL chmod $*"; return 0; }
"""

# Stand-in for Alpine's su-exec (bead enhancedchannelmanager-zazmk.2): drop the
# user argument and run the rest as the current account, or fail outright when
# ECM_TEST_SU_EXEC_FAIL is set, which stands in for an account that cannot
# write the directory.
SU_EXEC_STUB = """#!/bin/sh
[ -n "$ECM_TEST_SU_EXEC_FAIL" ] && exit 1
shift
exec "$@"
"""


def _stub_bin(root):
    directory = root / "su-exec-stub-bin"
    if not directory.is_dir():
        directory.mkdir()
        stub = directory / "su-exec"
        stub.write_text(SU_EXEC_STUB)
        stub.chmod(0o755)
    return directory


def _definitions():
    """Every function definition in entrypoint.sh, without running main."""
    script = ENTRYPOINT.read_text()
    marker = "# Main execution\nrun_preflight_checks"
    assert marker in script, "entrypoint.sh main execution moved: update test"
    return script[: script.index(marker)]


def _run(call, config_dir, root, extra_env=None, shell=(SH,)):
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "CONFIG_DIR": str(config_dir),
        "ECM_TEST_ROOT": str(root),
    }
    if extra_env:
        env.update(extra_env)
    env["PATH"] = f"{_stub_bin(root)}:{env['PATH']}"
    proc = subprocess.run(
        [*shell, "-c", _definitions() + STUBS + "\n" + call + "\n"],
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _calls(out):
    return [line[len("CALL "):] for line in out.splitlines() if line.startswith("CALL ")]


class TestCheckFilesystemUsesConfigDir:
    def test_relocated_config_dir_is_created_chowned_and_probed(self, tmp_path):
        data = tmp_path / "data"

        rc, out = _run("check_filesystem", data, tmp_path)

        assert rc == 0, out
        calls = _calls(out)
        assert f"mkdir -p {data}" in calls
        assert f"mkdir -p {data}/tls {data}/uploads/logos" in calls
        assert f"chown -R appuser:appuser {data}" in calls
        assert f"chmod 700 {data}/tls" in calls
        assert "Config directory is writable" in out
        assert (data / "tls").is_dir() and (data / "uploads" / "logos").is_dir()

    def test_no_privileged_operation_touches_the_default_path(self, tmp_path):
        # The decoy-tree half of the bug: chmod 700 /config/tls built a tree
        # in the writable layer that nothing reads.
        rc, out = _run("check_filesystem", tmp_path / "data", tmp_path)

        assert rc == 0, out
        offenders = [c for c in _calls(out) if " /config" in f" {c}"]
        assert offenders == []

    def test_unwritable_relocated_config_dir_fails_by_name(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()

        # A su-exec that always fails stands in for an account that cannot
        # write the directory.
        rc, out = _run(
            "check_filesystem", data, tmp_path,
            extra_env={"ECM_TEST_SU_EXEC_FAIL": "1"},
        )

        assert rc == 1
        assert f"Config directory {data} is not writable" in out


class TestConfigDirIsAPrivilegedSink:
    """check_filesystem runs `chown -R` as root on CONFIG_DIR."""

    @pytest.mark.parametrize("target", ["/", "/etc", "/usr/", "/var"])
    def test_system_directories_are_refused_before_chown(self, tmp_path, target):
        rc, out = _run("check_filesystem", target, tmp_path)

        assert rc == 1
        assert f"CONFIG_DIR refuses the system directory {target}" in out
        assert not [c for c in _calls(out) if c.startswith("chown")]

    def test_relative_path_is_refused(self, tmp_path):
        rc, out = _run("check_filesystem", "config", tmp_path)

        assert rc == 1
        assert "CONFIG_DIR must be an absolute path, got config" in out
        assert not [c for c in _calls(out) if c.startswith("chown")]

    def test_symlinked_config_dir_is_refused_before_chown(self, tmp_path):
        target = tmp_path / "sensitive"
        target.mkdir()
        link = tmp_path / "data"
        link.symlink_to(target, target_is_directory=True)

        rc, out = _run("check_filesystem", link, tmp_path)

        assert rc == 1
        assert "symbolic link" in out
        assert not [c for c in _calls(out) if c.startswith(("chown", "chmod"))]

    def test_default_config_dir_is_accepted(self, tmp_path):
        # The guard must not refuse the shipped default. The host has no
        # /config, so this stops at the write probe, after the guard.
        _rc, out = _run("check_filesystem", "/config", tmp_path)

        assert "refuses" not in out and "absolute path" not in out
        assert "chown -R appuser:appuser /config" in _calls(out)


class TestTlsStatusReadsConfigDir:
    def _tls_tree(self, data, enabled=True):
        (data / "tls").mkdir(parents=True)
        (data / "tls" / "cert.pem").write_text("cert")
        (data / "tls" / "key.pem").write_text("key")
        flag = "true" if enabled else "false"
        (data / "tls_settings.json").write_text(
            '{"enabled": %s, "https_port": 7443}' % flag
        )

    def test_tls_settings_under_relocated_config_dir_are_reported(self, tmp_path):
        data = tmp_path / "data"
        self._tls_tree(data)

        rc, out = _run(
            "check_tls_config", data, tmp_path,
            extra_env={"ECM_PYTHON": sys.executable},
        )

        assert rc == 0, out
        assert "TLS enabled with valid certificates" in out
        assert "HTTPS will start on port 7443" in out

    def test_planted_json_module_in_cwd_does_not_run_as_root(self, tmp_path):
        # Bead f88y3.3: check_tls_config runs as root with cwd /app.
        data = tmp_path / "data"
        self._tls_tree(data)
        app = tmp_path / "app"
        app.mkdir()
        (app / "json.py").write_text(
            "import pathlib\n"
            "pathlib.Path(__file__).resolve().parent.parent.joinpath('PLANTED_RAN').write_text('x')\n"
        )

        rc, out = _run(
            'cd "$ECM_TEST_ROOT/app" && check_tls_config', data, tmp_path,
            extra_env={"ECM_PYTHON": sys.executable},
        )

        assert not (tmp_path / "PLANTED_RAN").exists(), "planted json ran as root"
        assert "TLS enabled with valid certificates" in out, out

    def test_config_dir_with_a_quote_is_read_as_data_not_code(self, tmp_path):
        # The path used to be spliced into the Python source between single
        # quotes. Now that it is operator-controlled it travels as argv.
        data = tmp_path / "it's data"
        self._tls_tree(data)

        rc, out = _run(
            "check_tls_config", data, tmp_path,
            extra_env={"ECM_PYTHON": sys.executable},
        )

        assert rc == 0, out
        assert "TLS enabled with valid certificates" in out


class TestNoHardcodedConfigPathRemains:
    def test_preflight_bodies_do_not_name_slash_config(self):
        script = ENTRYPOINT.read_text()
        bodies = []
        for name in ("check_filesystem() {", "check_tls_config() {"):
            start = script.index(name)
            bodies.append(script[start : script.index("\n}\n", start)])
        offenders = [
            line
            for body in bodies
            for line in body.splitlines()
            if "/config" in line
            and not line.lstrip().startswith("#")
            # The refusal's "e.g. /config" example names no path it touches.
            and not line.lstrip().startswith("refuse_unsafe_root_target ")
        ]
        assert offenders == []


BUSYBOX = shutil.which("busybox")


@pytest.fixture(params=["sh", "busybox"])
def shell(request, tmp_path):
    """The host POSIX sh with coreutils, or BusyBox ash with BusyBox applets
    first on PATH (the image's userland)."""
    if request.param == "sh":
        yield {"shell": (SH,), "env": {}}
        return
    if BUSYBOX is None:
        pytest.skip("busybox not installed on this host")
    bin_dir = tmp_path / "busybox-bin"
    bin_dir.mkdir()
    applets = []
    try:
        for applet in ("readlink", "awk", "sed", "head", "touch", "rm", "cut", "id"):
            link = bin_dir / applet
            link.symlink_to(BUSYBOX)
            applets.append(link)
        yield {
            "shell": (BUSYBOX, "sh"),
            "env": {"PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin"},
        }
    finally:
        # The applet links point at the host's busybox, outside tmp_path.
        # Leave nothing behind for a results upload to follow.
        for link in applets:
            if link.is_symlink():
                link.unlink()


@pytest.fixture
def outside_link(tmp_path):
    """Create a directory symlink under tmp_path whose target is outside it.

    The link is removed on teardown, even when the test fails. CI uploads
    pytest's tmp dirs, and an upload that follows a leftover ``data -> /``
    walks the whole host filesystem (bead enhancedchannelmanager-nz8q4).
    """
    made = []

    def make(name, target):
        link = tmp_path / name
        link.symlink_to(target, target_is_directory=True)
        made.append(link)
        return link

    try:
        yield make
    finally:
        for link in made:
            if link.is_symlink():
                link.unlink()


# Security review of bead nz8q4 (S1): every one of these got past the exact-name
# refusal under BusyBox, and then received a root `chown -R` to appuser.
# /opt/venv is the concrete escalation: appuser would own the python that root
# runs on every start and in every healthcheck.
BYPASSES = [
    "//etc", "/./etc", "/config/../etc", "/etc/.", "/usr//bin", "/opt",
    "/opt/venv", "/opt/venv/bin", "/usr/lib", "/usr/local", "/usr/bin",
    "/proc/1", "/sys/fs", "/dev/shm", "/lib/apk", "/root/.",
    "/app", "/app/routers", "/boot/efi", "/sbin/x", "/lib64",
]
ALLOWED = ["/data", "/config", "/config/sub", "/config/sub/", "/srv/ecm"]


def _chowns(out):
    return [c for c in _calls(out) if c.startswith(("chown", "chmod"))]


class TestConfigDirIsNormalizedAndResolved:
    @pytest.mark.parametrize("target", BYPASSES)
    def test_bypass_forms_are_refused_before_any_chown(self, tmp_path, shell, target):
        rc, out = _run(
            "check_filesystem", target, tmp_path,
            extra_env=shell["env"], shell=shell["shell"],
        )
        assert rc == 1, out
        assert ("CONFIG_DIR refuses" in out) or ("CONFIG_DIR must not contain" in out), out
        assert _chowns(out) == []

    def test_intermediate_symlink_to_root_is_refused(self, tmp_path, shell, outside_link):
        # A bind-mounted /data that links to /, with CONFIG_DIR=/data/etc.
        link = outside_link("data", "/")

        rc, out = _run(
            "check_filesystem", f"{link}/etc", tmp_path,
            extra_env=shell["env"], shell=shell["shell"],
        )

        assert rc == 1, out
        assert "resolves to the system directory /etc" in out
        assert _chowns(out) == []

    def test_dangling_intermediate_symlink_is_not_followed(
        self, tmp_path, shell, outside_link
    ):
        link = outside_link("data", "/etc/ecm-does-not-exist")

        rc, out = _run(
            "check_filesystem", f"{link}/x", tmp_path,
            extra_env=shell["env"], shell=shell["shell"],
        )

        assert rc == 1, out
        assert _chowns(out) == []

    @pytest.mark.parametrize("target", ALLOWED)
    def test_ordinary_locations_stay_allowed(self, tmp_path, shell, target):
        _rc, out = _run(
            "check_filesystem", target, tmp_path,
            extra_env=shell["env"], shell=shell["shell"],
        )
        assert "refuses" not in out and "must not contain" not in out, out
        assert f"chown -R appuser:appuser {target.rstrip('/')}" in _calls(out)

    def test_privileged_operations_use_the_resolved_path(self, tmp_path, shell):
        # A safe intermediate link is allowed, and the root operations act
        # on where it actually points, not on the link text.
        real = tmp_path / "real"
        real.mkdir()
        (tmp_path / "data").symlink_to(real, target_is_directory=True)

        rc, out = _run(
            "check_filesystem", f"{tmp_path}/data/ecm", tmp_path,
            extra_env=shell["env"], shell=shell["shell"],
        )

        assert rc == 0, out
        assert f"chown -R appuser:appuser {real.resolve()}/ecm" in _calls(out)


class TestMcpProjectionKeepsItsOwnList:
    """MCP_SECRETS_DIR gets one chown and a chmod 700 on a single directory,
    so it keeps accepting /run/... and /var/lib/..., but the code and system
    trees are refused there too."""

    def _prepare(self, target, root, shell):
        return _run(
            f'prepare_mcp_projection_dir "{target}" appuser appuser su-exec appuser',
            root / "cfg", root, extra_env=shell["env"], shell=shell["shell"],
        )

    @pytest.mark.parametrize(
        "target", ["/run/secrets/ecm-mcp", "/var/lib/ecm-mcp"],
    )
    def test_dedicated_secret_locations_are_allowed(self, tmp_path, shell, target):
        _rc, out = self._prepare(target, tmp_path, shell)
        assert "refuses" not in out and "must not contain" not in out, out

    @pytest.mark.parametrize(
        "target", ["/opt/venv", "/usr/bin", "/run/../etc", "//etc", "/app"],
    )
    def test_code_and_system_trees_are_refused(self, tmp_path, shell, target):
        rc, out = self._prepare(target, tmp_path, shell)
        assert rc == 1, out
        assert _chowns(out) == []


def test_persistence_check_uses_the_normalized_path(tmp_path):
    # N1: "/config/" must be compared with mountinfo as "/config".
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 0 0:1 / / rw - overlay overlay rw\n"
        "2 1 8:1 / /config rw - ext4 /dev/sda1 rw\n"
    )
    rc, out = _run(
        f'check_config_persistence "{mountinfo}"', "/config//", tmp_path,
    )
    assert rc == 0
    assert "DATA IS NOT PERSISTENT" not in out
    rc, out = _run(
        f'echo "STORAGE=$(config_dir_storage "$(canonical_dir /config/)" "{mountinfo}")"',
        "/config", tmp_path,
    )
    assert "STORAGE=volume" in out


def test_harness_stub_records_privileged_calls(tmp_path):
    # Smoke test for the instrument itself: a known call must be recorded,
    # or every "no chown happened" assertion above would pass vacuously.
    rc, out = _run("chown -R x:y /somewhere", tmp_path / "d", tmp_path)
    assert rc == 0
    assert _calls(out) == ["chown -R x:y /somewhere"]
    assert os.path.isdir(tmp_path)


def _links_leaving(root):
    """Every symlink under ``root`` whose target resolves outside ``root``.

    Walks without following links, so a link to ``/`` is reported rather
    than traversed (traversing it is the failure this guards against).
    """
    root = Path(root).resolve()
    found = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                target = Path(os.path.realpath(path))
                if target != root and root not in target.parents:
                    found.append(f"{path.relative_to(root)} -> {os.readlink(path)}")
    return sorted(found)


def test_links_leaving_reports_an_outside_link_and_ignores_an_inside_one(tmp_path):
    # Instrument smoke test: a known-bad and a known-good input.
    (tmp_path / "inner").mkdir()
    (tmp_path / "ok").symlink_to(tmp_path / "inner", target_is_directory=True)
    assert _links_leaving(tmp_path) == []
    (tmp_path / "root").symlink_to("/", target_is_directory=True)
    try:
        assert _links_leaving(tmp_path) == ["root -> /"]
    finally:
        (tmp_path / "root").unlink()


def test_no_link_out_of_the_test_tree_survives_teardown(tmp_path):
    """Run the container tests for real and inspect what their tmp dirs keep.

    CI's Alpine Python job uploads TMPDIR, which holds pytest's tmp dirs. A
    leftover ``data -> /`` link made that upload walk into /boot/efi and fail
    with EACCES on PRs #1111 and #1112 (bead enhancedchannelmanager-nz8q4).
    """
    basetemp = tmp_path / "basetemp"
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("COV_CORE_", "PYTEST_"))
    }
    unit = Path(__file__).parent
    container_tests = sorted(
        str(path)
        for path in [*unit.glob("test_entrypoint_*.py"), unit / "test_dockerfile_healthcheck.py"]
    )
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", *container_tests,
            # Every container test except the two guards themselves.
            "-k", "not survives_teardown and not links_leaving",
            "-p", "no:cacheprovider", "-o", "addopts=", "-v",
            f"--basetemp={basetemp}",
        ],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    # The root-pointing case must actually have run, or this guard would
    # pass vacuously.
    assert "test_intermediate_symlink_to_root_is_refused[sh] PASSED" in out, out
    assert basetemp.is_dir()
    assert _links_leaving(basetemp) == []
