"""The image HEALTHCHECK resolves its interpreter like entrypoint.sh (bead enhancedchannelmanager-6gwju).

The HEALTHCHECK was a build-time literal, ``CMD /opt/venv/bin/python -c ...``,
with no ``ECM_PYTHON`` override and no fallback. ``entrypoint.sh`` does both,
and its diagnostics tell operators to set ``ECM_PYTHON`` when the virtualenv
lives elsewhere. An operator who followed that advice got an app that started
and served, and a container reported unhealthy forever. The MCP overlay waits
on ``condition: service_healthy``, so the sidecar never started either, with
nothing in any log pointing at the healthcheck.

These tests take the HEALTHCHECK command out of the real Dockerfile and run it
with ``/bin/sh -c``, which is what Docker does for the shell form
(``CMD-SHELL``), against a local HTTP server standing in for ``/api/health``.
The parity test runs the entrypoint's resolution and the healthcheck's
resolution under the same environments and requires the same interpreter.

Container-level counterpart: ``scripts/native_image_gate.py`` execs this same
string inside the built image in CI, and the bead's report records a run in a
throwaway ``python:3.12-alpine`` container with and without ``/opt/venv``.
"""
import http.server
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
ENTRYPOINT = BACKEND_DIR / "entrypoint.sh"
SH = shutil.which("sh") or "/bin/sh"
PYTHON_DIR = str(Path(sys.executable).parent)


def _healthcheck(dockerfile):
    """The shell-form command of the HEALTHCHECK instruction."""
    text = dockerfile.read_text()
    start = text.index("\nHEALTHCHECK ") + 1
    lines = []
    for line in text[start:].splitlines():
        lines.append(line.rstrip("\\").strip())
        if not line.endswith("\\"):
            break
    instruction = " ".join(lines)
    assert " CMD " in instruction, instruction
    return instruction.split(" CMD ", 1)[1]


HEALTHCHECK = _healthcheck(REPO_ROOT / "Dockerfile")


@pytest.fixture
def health_server():
    """A local /api/health that answers 200, like a running ECM."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/api/health" else 404)
            self.end_headers()
            self.wfile.write(b'{"status":"healthy"}')

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_healthcheck(env):
    proc = subprocess.run(
        [SH, "-c", HEALTHCHECK], capture_output=True, text=True, env=env, timeout=30,
    )
    return proc.returncode, proc.stdout + proc.stderr


@pytest.fixture
def python3_only_path(tmp_path):
    """A PATH whose only python3 is the test interpreter."""
    bin_dir = tmp_path / "py-bin"
    bin_dir.mkdir()
    link = bin_dir / "python3"
    link.symlink_to(sys.executable)
    try:
        yield f"{bin_dir}:/usr/bin:/bin"
    finally:
        # The link points outside tmp_path; leave nothing for a results
        # upload to follow (bead enhancedchannelmanager-nz8q4).
        if link.is_symlink():
            link.unlink()


class TestHealthcheckHonorsTheEntrypointContract:
    """The test host has no /opt/venv, which is exactly the custom-image case."""

    def test_ecm_python_override_is_used(self, health_server):
        rc, out = _run_healthcheck(
            {"PATH": "/usr/bin:/bin", "ECM_PORT": str(health_server),
             "ECM_PYTHON": sys.executable}
        )
        assert rc == 0, out

    def test_falls_back_to_python3_on_path_without_the_venv(
        self, health_server, python3_only_path
    ):
        rc, out = _run_healthcheck(
            {"PATH": python3_only_path, "ECM_PORT": str(health_server)}
        )
        assert rc == 0, out

    def test_unusable_override_falls_back_like_the_entrypoint(
        self, health_server, python3_only_path
    ):
        rc, out = _run_healthcheck(
            {"PATH": python3_only_path, "ECM_PORT": str(health_server),
             "ECM_PYTHON": "/nonexistent/python"}
        )
        assert rc == 0, out

    def test_unhealthy_app_still_fails(self, python3_only_path):
        rc, _out = _run_healthcheck(
            {"PATH": python3_only_path, "ECM_PORT": str(_closed_port()),
             "ECM_PYTHON": sys.executable}
        )
        assert rc == 1

    def test_no_interpreter_at_all_fails(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        rc, _out = _run_healthcheck({"PATH": str(empty)})
        assert rc == 1


STUB = "#!/bin/sh\necho \"RESOLVED=$0\"\n"


class TestParityWithEntrypointResolution:
    """Both must pick the same interpreter for the same environment."""

    @pytest.fixture
    def stubs(self, tmp_path):
        path_bin = tmp_path / "path-bin"
        path_bin.mkdir()
        (path_bin / "python3").write_text(STUB)
        (path_bin / "python3").chmod(0o755)
        override = tmp_path / "custom" / "python"
        override.parent.mkdir()
        override.write_text(STUB)
        override.chmod(0o755)
        return {"path_bin": str(path_bin), "override": str(override)}

    def _entrypoint_choice(self, env):
        script = ENTRYPOINT.read_text()
        prelude = script[: script.index("check_filesystem() {")]
        proc = subprocess.run(
            [SH, "-c", prelude + '\necho "RESOLVED=$ECM_PYTHON"\n'],
            capture_output=True, text=True, env=env,
        )
        return [l for l in proc.stdout.splitlines() if l.startswith("RESOLVED=")][-1]

    def _healthcheck_choice(self, env):
        _rc, out = _run_healthcheck(env)
        return [l for l in out.splitlines() if l.startswith("RESOLVED=")][-1]

    @pytest.mark.parametrize("case", ["default_absent", "override", "bad_override"])
    def test_same_interpreter(self, stubs, case):
        env = {"PATH": f"{stubs['path_bin']}:/usr/bin:/bin"}
        if case == "override":
            env["ECM_PYTHON"] = stubs["override"]
        elif case == "bad_override":
            env["ECM_PYTHON"] = "/nonexistent/python"
        expected = {
            "default_absent": f"RESOLVED={stubs['path_bin']}/python3",
            "override": f"RESOLVED={stubs['override']}",
            "bad_override": f"RESOLVED={stubs['path_bin']}/python3",
        }[case]
        assert self._entrypoint_choice(env) == expected
        assert self._healthcheck_choice(env) == expected


# os only: pathlib itself imports urllib, which would recurse into the plant.
PLANTED_URLLIB = (
    "import os\n"
    "_d = os.path.dirname\n"
    "open(os.path.join(_d(_d(_d(os.path.abspath(__file__)))), 'PLANTED_RAN'), 'w').write('x')\n"
    "raise SystemExit(0)\n"
)


class TestHealthcheckIsIsolated:
    """Bead f88y3.3 / security review P1. Docker runs the healthcheck as root
    with cwd /app (WORKDIR), and appuser can write /app. Without -I, a planted
    /app/urllib/__init__.py runs as root every 30 seconds."""

    def test_command_runs_python_isolated(self):
        assert '"$py" -I -c ' in HEALTHCHECK

    def test_planted_module_in_the_working_directory_does_not_run(
        self, tmp_path, health_server
    ):
        workdir = tmp_path / "app"
        (workdir / "urllib").mkdir(parents=True)
        (workdir / "urllib" / "__init__.py").write_text(PLANTED_URLLIB)

        proc = subprocess.run(
            [SH, "-c", HEALTHCHECK],
            capture_output=True, text=True, timeout=30, cwd=workdir,
            env={"PATH": "/usr/bin:/bin", "ECM_PORT": str(health_server),
                 "ECM_PYTHON": sys.executable},
        )

        assert not (tmp_path / "PLANTED_RAN").exists(), "planted urllib ran"
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_planted_module_via_pythonpath_does_not_run(self, tmp_path, health_server):
        planted = tmp_path / "lib"
        (planted / "urllib").mkdir(parents=True)
        (planted / "urllib" / "__init__.py").write_text(PLANTED_URLLIB)

        _run_healthcheck(
            {"PATH": "/usr/bin:/bin", "ECM_PORT": str(health_server),
             "ECM_PYTHON": sys.executable, "PYTHONPATH": str(planted)}
        )

        assert not (tmp_path / "PLANTED_RAN").exists()


class TestHealthcheckStructure:
    def test_default_is_the_image_virtualenv(self):
        assert HEALTHCHECK.startswith('py="${ECM_PYTHON:-/opt/venv/bin/python}"; ')

    def test_generated_dockerfile_matches_the_candidate_recipe(self):
        # The root Dockerfile is generated from Dockerfile.candidate; both
        # must carry the same command.
        candidate = REPO_ROOT / "docker" / "alpine-native" / "Dockerfile.candidate"
        assert _healthcheck(candidate) == HEALTHCHECK

    def test_timing_is_unchanged(self):
        text = (REPO_ROOT / "Dockerfile").read_text()
        assert (
            "HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3"
            in text
        )
