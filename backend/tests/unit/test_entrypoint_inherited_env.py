"""Stale inherited container environment (bead enhancedchannelmanager-v7n0d).

PR #753's field case: the operator's container carried ``ECM_VERSION=0.8.4-0007``
on a current image, because Portainer/Unraid/Watchtower "update/recreate"
copies the OLD container's environment onto the NEW image. ``ECM_VERSION`` is
live (``/api/health``, ``/api/version``, the build-info metric), so every such
container reports a version that is not the code it runs. ``PATH`` is copied
the same way, which is what hid ``/opt/venv`` in the first place.

The entrypoint now:

- puts the image virtualenv back at the front of ``PATH`` and exports it, so
  every later lookup (preflight, ``su-exec``, the ``uvicorn`` process and the
  app's own ``ffprobe``/``ffmpeg`` resolution) sees it;
- warns when ``ECM_VERSION`` disagrees with the version baked into the code
  (``APP_VERSION`` in ``routers/backup.py``, one of the version touchpoints
  ``test_version_touchpoint_consistency.py`` keeps equal to
  ``frontend/package.json``, which CI passes as the ``ECM_VERSION`` build arg);
- warns when the container's ``PATH`` did not include the virtualenv;
- adds ``PYTHONHOME``, ``PYTHONPATH`` and ``VIRTUAL_ENV`` to the interpreter
  diagnostics, since a stale ``PYTHONHOME`` breaks the venv interpreter
  regardless of the pin.

Layer note: shell-level behavioral tests over the real ``entrypoint.sh``.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
ENTRYPOINT = BACKEND_DIR / "entrypoint.sh"
SH = shutil.which("sh") or "/bin/sh"
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
STALE_VERSION = "0.8.4-0007"


def _prelude():
    script = ENTRYPOINT.read_text()
    marker = "check_filesystem() {"
    assert marker in script, "entrypoint.sh check_filesystem moved: update test"
    return script[: script.index(marker)]


def _run(call, env, args=()):
    full_env = {"PATH": BASE_PATH}
    full_env.update(env)
    proc = subprocess.run(
        [SH, "-c", _prelude() + "\n" + call + "\n", "sh", *map(str, args)],
        capture_output=True,
        text=True,
        env=full_env,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _code_version():
    return json.loads((REPO_ROOT / "frontend" / "package.json").read_text())["version"]


class TestPathIsRepaired:
    def test_venv_is_put_first_on_a_stripped_path(self):
        rc, out = _run('echo "PATH=$PATH"', {"PATH": BASE_PATH})
        assert rc == 0, out
        assert f"PATH=/opt/venv/bin:{BASE_PATH}" in out

    def test_repaired_path_is_exported_to_children(self):
        # su-exec, uvicorn and the app inherit the environment, not shell vars.
        rc, out = _run(
            "sh -c 'echo \"CHILD=$PATH\"'", {"PATH": BASE_PATH},
        )
        assert rc == 0, out
        assert f"CHILD=/opt/venv/bin:{BASE_PATH}" in out

    def test_diagnostics_show_the_containers_own_path(self, tmp_path):
        # The operator edits the container's PATH, so that is what the
        # diagnostics report, not the repaired one.
        rc, out = _run(
            "print_python_diagnostics", {"PATH": BASE_PATH},
        )
        assert f"PATH            : {BASE_PATH}" in out


class TestStaleVersionIsReported:
    def test_code_version_source_matches_the_canonical_version(self):
        # If the parse ever stops finding APP_VERSION, the check goes quiet
        # rather than wrong. This pins that it finds the real value.
        rc, out = _run(
            'echo "CODE=$(ecm_code_version "$1")"', {}, args=[BACKEND_DIR],
        )
        assert rc == 0, out
        assert f"CODE={_code_version()}" in out

    def test_inherited_old_version_warns_with_both_values(self):
        rc, out = _run(
            'check_inherited_environment "$1"',
            {"ECM_VERSION": STALE_VERSION},
            args=[BACKEND_DIR],
        )
        assert rc == 0, "the check is advisory"
        assert "carried over from an older ECM container" in out
        assert STALE_VERSION in out
        assert _code_version() in out
        for name in ("ECM_VERSION", "GIT_COMMIT", "RELEASE_CHANNEL"):
            assert name in out
        assert "environment variables" in out
        assert "recreate the container" in out

    def test_matching_version_is_quiet(self):
        _rc, out = _run(
            'check_inherited_environment "$1"',
            {"ECM_VERSION": _code_version()},
            args=[BACKEND_DIR],
        )
        assert "carried over" not in out

    def test_local_build_default_is_quiet(self):
        # A build without build args bakes ECM_VERSION=unknown.
        _rc, out = _run(
            'check_inherited_environment "$1"',
            {"ECM_VERSION": "unknown"},
            args=[BACKEND_DIR],
        )
        assert "carried over" not in out

    def test_unset_version_is_quiet(self):
        _rc, out = _run(
            'check_inherited_environment "$1"', {}, args=[BACKEND_DIR],
        )
        assert "carried over" not in out

    def test_unreadable_code_version_is_quiet(self, tmp_path):
        _rc, out = _run(
            'check_inherited_environment "$1"',
            {"ECM_VERSION": STALE_VERSION},
            args=[tmp_path],
        )
        assert "carried over" not in out


class TestStalePathIsReported:
    def _venv(self, tmp_path):
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        return venv_bin

    def test_path_without_the_venv_warns(self, tmp_path):
        venv_bin = self._venv(tmp_path)
        rc, out = _run(
            f'VENV_BIN="{venv_bin}"; _ecm_container_path="$PATH"; '
            'check_inherited_environment "$1"',
            {"PATH": BASE_PATH},
            args=[BACKEND_DIR],
        )
        assert rc == 0
        assert f"does not include {venv_bin}" in out
        assert "environment variables" in out

    def test_path_with_the_venv_is_quiet(self, tmp_path):
        venv_bin = self._venv(tmp_path)
        _rc, out = _run(
            f'VENV_BIN="{venv_bin}"; _ecm_container_path="{venv_bin}:$PATH"; '
            'check_inherited_environment "$1"',
            {"PATH": BASE_PATH},
            args=[BACKEND_DIR],
        )
        assert "does not include" not in out

    def test_image_without_a_venv_is_quiet(self, tmp_path):
        # Custom images without /opt/venv are supported, not stale.
        _rc, out = _run(
            f'VENV_BIN="{tmp_path}/absent/bin"; _ecm_container_path="$PATH"; '
            'check_inherited_environment "$1"',
            {"PATH": BASE_PATH},
            args=[BACKEND_DIR],
        )
        assert "does not include" not in out


class TestDiagnosticsNamePythonEnvironment:
    def test_stale_pythonhome_is_shown(self):
        _rc, out = _run(
            "print_python_diagnostics",
            {"PYTHONHOME": "/usr/local", "PYTHONPATH": "/old/site", "VIRTUAL_ENV": "/old/venv"},
        )
        assert re.search(r"PYTHONHOME\s+: /usr/local", out)
        assert re.search(r"PYTHONPATH\s+: /old/site", out)
        assert re.search(r"VIRTUAL_ENV\s+: /old/venv", out)

    def test_unset_python_variables_say_so(self):
        _rc, out = _run("print_python_diagnostics", {})
        assert re.search(r"PYTHONHOME\s+: \(not set\)", out)


class TestWiring:
    def _preflight_line(self):
        script = ENTRYPOINT.read_text()
        preflight = script[script.index("run_preflight_checks() {"):]
        return next(
            l for l in preflight.splitlines() if "check_inherited_environment" in l
        )

    def test_runs_in_preflight_and_is_advisory(self):
        line = self._preflight_line()
        assert line.strip() == "check_inherited_environment"
        assert "FAILED=1" not in line
