"""Entrypoint interpreter-resolution tests (bead enhancedchannelmanager-0oi96).

Field report, 2026-07-27 (operator on 0.18.0, container would not start)::

    ✓ Python 3.12.13 found
    ✗ Required Python packages missing
    ...
    ModuleNotFoundError: No module named 'fastapi'

The published image was sound. ``backend/entrypoint.sh`` resolved its
interpreter purely through ``PATH``, so an operator-side ``PATH`` override
(or a bind mount shadowing ``/opt/venv``) silently demoted every preflight
check — and the ``uvicorn`` launch — to the Debian system interpreter, which
reports a healthy-looking version string while having none of ECM's packages.
Reproduced byte-for-byte with::

    docker run --rm -e PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin \\
        ghcr.io/motwakorb/enhancedchannelmanager:latest

The fix resolves ``ECM_PYTHON`` / ``ECM_UVICORN`` once, pinned to the image
virtualenv, and makes the failure branch self-diagnosing. These tests run the
*real* preflight code out of ``entrypoint.sh`` in a POSIX shell — same
extract-and-execute pattern as ``test_event_loop_selection.py`` — under the
operator's PATH: system directories present, ``/opt/venv/bin`` absent, and a
decoy ``python3`` standing in for the package-less system interpreter.

Layer note: these are shell-level behavioral tests over the real script. The
``/opt/venv`` default itself is pinned by a text guard here and verified at
container level against the published image (see the bead / PR).
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENTRYPOINT = BACKEND_DIR / "entrypoint.sh"
# Resolved from the real environment: the harness below hands the script a
# deliberately stripped PATH, which would otherwise hide the shell itself.
SH = shutil.which("sh") or "/bin/sh"
# The system half of the operator's stripped PATH — everything except the
# image virtualenv.
PATH_TAIL = "/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# A stand-in for the Debian system python3 the field case fell through to:
# answers --version with a reassuring string, can report sys.prefix, and has
# none of ECM's packages.
DECOY_PYTHON3 = """#!/bin/sh
# Root-run probes pass -I (bead f88y3.3); the decoy accepts it like python.
if [ "$1" = "-I" ]; then
    shift
fi
if [ "$1" = "--version" ]; then
    echo "Python 3.12.13"
    exit 0
fi
if [ "$1" = "-c" ]; then
    case "$2" in
        *sys.prefix*) echo "/usr"; exit 0 ;;
        *) echo "ModuleNotFoundError: No module named 'fastapi'" >&2; exit 1 ;;
    esac
fi
exit 1
"""


_ANSI = re.compile(r"(\x1b|\\033)\[[0-9;]*m")


def _plain_lines(out):
    """Output lines with colour codes removed, real or literal."""
    return [_ANSI.sub("", line) for line in out.splitlines()]


def _preflight_prelude():
    """Everything in entrypoint.sh up to (not including) check_filesystem:
    the print helpers, the interpreter-resolution block, the diagnostics
    helper, and check_python itself."""
    script = ENTRYPOINT.read_text()
    marker = "check_filesystem() {"
    assert marker in script, "entrypoint.sh check_filesystem moved — update test"
    return script[: script.index(marker)]


def _run_check_python(env):
    """Execute the real check_python() from entrypoint.sh under ``env``.

    ``env`` fully replaces the environment, so the PATH the script sees is
    exactly what the test declares — that is the whole point of the bug.
    """
    harness = _preflight_prelude() + "\ncheck_python\n"
    proc = subprocess.run(
        [SH, "-c", harness], capture_output=True, text=True, env=env,
    )
    return proc.returncode, proc.stdout + proc.stderr


@pytest.fixture
def decoy_bin(tmp_path):
    """A directory holding a package-less ``python3``, to be put first on
    PATH. Mirrors the field case: the standard system directories are still
    present (``cut``, ``sh`` and friends resolve fine) — it is only the
    virtualenv that PATH no longer points at."""
    bin_dir = tmp_path / "decoy-bin"
    bin_dir.mkdir()
    shim = bin_dir / "python3"
    shim.write_text(DECOY_PYTHON3)
    shim.chmod(0o755)
    return str(bin_dir)


@pytest.fixture
def decoy_path(decoy_bin):
    """The operator's stripped PATH: system directories, no ``/opt/venv/bin``,
    and a ``python3`` that has none of ECM's packages."""
    return f"{decoy_bin}:{PATH_TAIL}"


@pytest.fixture
def launcher_stub(tmp_path):
    """An executable stand-in for ``/opt/venv/bin/uvicorn``.

    The field container HAS the launcher — only ``PATH`` is stripped — but the
    test host has no ``/opt/venv``, so a scenario that means "the launcher is
    where it belongs" has to supply one (bead enhancedchannelmanager-wpzo6).
    """
    launcher = tmp_path / "uvicorn-stub"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    return str(launcher)


@pytest.fixture
def launcherless_path(tmp_path):
    """A PATH holding only the coreutils ``check_python`` shells out to.

    Guarantees the ``command -v uvicorn`` fallback finds nothing, whatever the
    test host happens to have installed — the host's own uvicorn must not be
    able to satisfy a check about the image virtualenv.
    """
    bin_dir = tmp_path / "launcherless-bin"
    bin_dir.mkdir()
    links = []
    try:
        for tool in ("cut",):
            src = shutil.which(tool)
            assert src, f"{tool} not found on the test host"
            (bin_dir / tool).symlink_to(src)
            links.append(bin_dir / tool)
        assert shutil.which("uvicorn", path=str(bin_dir)) is None
        yield str(bin_dir)
    finally:
        # Host-tool links point outside tmp_path; leave none for a results
        # upload to follow (bead enhancedchannelmanager-nz8q4).
        for link in links:
            if link.is_symlink():
                link.unlink()


class TestPreflightUnderStrippedPath:
    """The regression the field case proved: preflight must not depend on
    PATH to find ECM's interpreter."""

    def test_preflight_passes_when_path_hides_the_real_interpreter(
        self, decoy_path, launcher_stub
    ):
        # PATH resolves python3 to an interpreter with none of ECM's
        # packages — exactly the operator's `docker run -e PATH=...` case.
        # The pinned interpreter must win anyway.
        #
        # Both binaries are pinned because that is what the field case looks
        # like: /opt/venv is intact inside the image and only PATH is stripped.
        # The test host has no /opt/venv, so the launcher has to be supplied
        # explicitly (bead enhancedchannelmanager-wpzo6) — a container with no
        # usable uvicorn at all is a different scenario, and one that must
        # fail; see TestLauncherIsAsserted.
        rc, out = _run_check_python(
            {
                "PATH": decoy_path,
                "ECM_PYTHON": sys.executable,
                "ECM_UVICORN": launcher_stub,
            }
        )
        assert rc == 0, f"preflight failed under stripped PATH:\n{out}"
        assert "FastAPI and Uvicorn available" in out
        # Self-diagnosing on success too: the resolved paths are printed next
        # to the version, so a log paste always says which python ran and
        # which launcher the exec below will use.
        assert sys.executable in out
        assert launcher_stub in out

    def test_falls_back_to_path_when_pinned_interpreter_is_absent(self, decoy_bin, decoy_path):
        # No /opt/venv on the test host and no ECM_PYTHON override, so the
        # fallback must still find *an* interpreter rather than erroring out
        # — images without the venv keep their pre-fix behavior.
        rc, out = _run_check_python({"PATH": decoy_path})
        assert "Python 3.12.13 found at" in out
        assert f"{decoy_bin}/python3" in out
        # ...and that interpreter genuinely lacks the packages, so preflight
        # still fails — loudly, with diagnostics.
        assert rc == 1


class TestFailureDiagnostics:
    """The highest-value half of the fix: one log paste has to be enough."""

    def test_missing_packages_emits_full_interpreter_diagnostics(self, decoy_bin, decoy_path):
        rc, out = _run_check_python({"PATH": decoy_path})
        assert rc == 1
        assert "Required Python packages missing from" in out
        # Which interpreter actually ran
        assert f"resolved python : {decoy_bin}/python3" in out
        assert "resolved uvicorn:" in out
        # Where it thinks it lives
        assert "sys.prefix      : /usr" in out
        # The environment that chose it
        assert f"PATH            : {decoy_path}" in out
        # Whether the image virtualenv is still where ECM expects it
        assert "/opt/venv/bin/python: MISSING" in out
        # And what the operator should do about it
        assert "volume mounted over /opt/venv" in out

    def test_dump_lines_are_detail_not_routine_status(self, decoy_path):
        # Bead 4ysp0 (2): every diagnostic line used the blue "→" routine
        # status glyph, a wall of FYI under the one red line that mattered.
        # The dump is now indented detail belonging to the error above it.
        _rc, out = _run_check_python({"PATH": decoy_path})
        lines = _plain_lines(out)
        dump = [l for l in lines if "resolved python :" in l or "sys.prefix" in l]
        assert dump and all(l.startswith("  ") for l in dump)

    def test_fix_is_a_warning_that_says_where_the_override_lives(self, decoy_path):
        # "Remove the override" never said WHERE. The field case was a stray
        # PATH in the container's Environment Variables, carried over by an
        # update flow.
        _rc, out = _run_check_python({"PATH": decoy_path})
        lines = _plain_lines(out)
        fix_start = next(i for i, l in enumerate(lines) if l.startswith("! Fix:"))
        fix = " ".join(lines[fix_start:])
        assert "environment variables" in fix
        assert "Portainer" in fix and "Unraid" in fix
        assert "'environment:' in compose" in fix
        assert "recreate the container" in fix
        assert "ECM_PYTHON and ECM_UVICORN" in fix

    def test_sys_prefix_says_what_a_good_value_looks_like(self, decoy_path):
        _rc, out = _run_check_python({"PATH": decoy_path})
        line = next(l for l in _plain_lines(out) if "sys.prefix" in l)
        assert "/usr" in line
        assert "/opt/venv" in line

    def test_unrunnable_interpreter_is_reported_not_silently_skipped(self, tmp_path):
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        rc, out = _run_check_python(
            {"PATH": str(empty), "ECM_PYTHON": "/nonexistent/python"}
        )
        assert rc == 1
        assert "Python 3 not found" in out
        assert "/nonexistent/python" in out
        assert "resolved python :" in out


class TestLauncherIsAsserted:
    """Bead enhancedchannelmanager-wpzo6 (1). ``check_python`` probed the
    uvicorn *module* but never the launcher it is about to exec, so preflight
    printed all-green and ``exec su-exec appuser "$ECM_UVICORN"`` then died with a
    bare not-found and no diagnostics — the exact failure class the pin exists
    to eliminate."""

    def test_absent_default_pin_fails_preflight(self, launcherless_path):
        # The field image-without-venv case: nothing at /opt/venv/bin/uvicorn
        # and nothing on PATH to fall back to. Preflight must own this, not
        # the exec line 300 lines later.
        rc, out = _run_check_python(
            {"PATH": launcherless_path, "ECM_PYTHON": sys.executable}
        )
        assert rc == 1, f"preflight passed with no usable uvicorn:\n{out}"
        assert "Uvicorn launcher not executable: /opt/venv/bin/uvicorn" in out

    def test_unusable_launcher_emits_interpreter_diagnostics(self, launcherless_path):
        # print_python_diagnostics already computes the answer for this case
        # ("NOT EXECUTABLE — the app launch would fail here too") but was
        # reachable only from branches that could never be this one.
        rc, out = _run_check_python(
            {
                "PATH": launcherless_path,
                "ECM_PYTHON": sys.executable,
                "ECM_UVICORN": "/nonexistent/uvicorn",
            }
        )
        assert rc == 1
        assert "Uvicorn launcher not executable: /nonexistent/uvicorn" in out
        assert "resolved uvicorn: /nonexistent/uvicorn (NOT EXECUTABLE" in out
        assert f"resolved python : {sys.executable}" in out

    def test_module_import_alone_does_not_satisfy_the_check(self, launcherless_path):
        # The distinction the bug rested on: `import uvicorn` succeeding says
        # nothing about the launcher script being present and executable.
        rc, out = _run_check_python(
            {
                "PATH": launcherless_path,
                "ECM_PYTHON": sys.executable,
                "ECM_UVICORN": "/nonexistent/uvicorn",
            }
        )
        assert "FastAPI and Uvicorn available" in out, (
            "precondition: the uvicorn MODULE must be importable here, so that "
            "the failure below is attributable to the launcher alone"
        )
        assert rc == 1


class TestDiscardedOverrideIsReported:
    """Bead enhancedchannelmanager-wpzo6 (2). The ``[ ! -x ]`` fallback cannot
    tell "the default pin is absent" (fall back — correct) from "the operator
    set this explicitly and typo'd it" (fall back — wrong). Silently resolving
    something else hands the operator back the same diagnostics that told them
    to set the variable in the first place."""

    def test_typoed_python_override_is_reported(self, decoy_bin, decoy_path):
        rc, out = _run_check_python(
            {"PATH": decoy_path, "ECM_PYTHON": "/nonexistent/pyhton"}
        )
        assert "ECM_PYTHON=/nonexistent/pyhton is not executable" in out
        # ...and the log still says what actually ran instead.
        assert f"{decoy_bin}/python3" in out
        assert rc == 1

    def test_typoed_uvicorn_override_is_reported(self, launcherless_path):
        rc, out = _run_check_python(
            {
                "PATH": launcherless_path,
                "ECM_PYTHON": sys.executable,
                "ECM_UVICORN": "/nonexistent/uvicron",
            }
        )
        assert "ECM_UVICORN=/nonexistent/uvicron is not executable" in out
        assert rc == 1

    def test_absent_default_pin_is_not_reported_as_a_discarded_override(
        self, decoy_path
    ):
        # The half that makes the warning worth anything: an image without
        # /opt/venv is a supported configuration, not an operator mistake, and
        # must fall back silently. A warning that always fires says nothing.
        _rc, out = _run_check_python({"PATH": decoy_path})
        assert "is not executable — falling back" not in out

    def test_working_override_is_not_reported(self, decoy_path, launcher_stub):
        # An override that resolves is not a discarded one.
        rc, out = _run_check_python(
            {
                "PATH": decoy_path,
                "ECM_PYTHON": sys.executable,
                "ECM_UVICORN": launcher_stub,
            }
        )
        assert rc == 0
        assert "is not executable — falling back" not in out


class TestInterpreterPinningIsStructural:
    """Text-level guards so a future edit cannot reintroduce a PATH-resolved
    interpreter (same belt-and-suspenders convention as the quoting guards in
    test_event_loop_selection.py)."""

    def test_defaults_pin_the_image_virtualenv(self):
        script = ENTRYPOINT.read_text()
        assert "VENV_BIN=/opt/venv/bin" in script
        assert 'ECM_PYTHON="${ECM_PYTHON:-${VENV_BIN}/python}"' in script
        assert 'ECM_UVICORN="${ECM_UVICORN:-${VENV_BIN}/uvicorn}"' in script

    def test_launch_execs_the_resolved_uvicorn(self):
        # uvicorn exists ONLY in /opt/venv/bin, so fixing preflight alone
        # would just move the field failure one line down.
        script = ENTRYPOINT.read_text()
        assert 'exec su-exec appuser "$ECM_UVICORN" main:app' in script
        assert "exec su-exec appuser uvicorn" not in script

    def test_no_bare_interpreter_invocations_remain(self):
        # Matches an interpreter being *invoked* (`python3 -c`, `python --version`)
        # rather than merely named (`command -v python3`, comments).
        invocation = re.compile(r"(?<![\w/$\"-])python3?\s+(-c|--version)\b")
        offenders = [
            (n, line)
            for n, line in enumerate(ENTRYPOINT.read_text().splitlines(), 1)
            if invocation.search(line) and not line.lstrip().startswith("#")
        ]
        assert not offenders, (
            "entrypoint.sh must invoke \"$ECM_PYTHON\", never a PATH-resolved "
            f"interpreter (bead 0oi96). Offending lines: {offenders}"
        )

    def test_dockerfile_healthcheck_defaults_to_the_venv_interpreter(self):
        # Behavior, fallback and parity with this script are covered in
        # test_dockerfile_healthcheck.py (bead enhancedchannelmanager-6gwju).
        dockerfile = (BACKEND_DIR.parent / "Dockerfile").read_text()
        healthcheck = dockerfile[dockerfile.index("\nHEALTHCHECK"):]
        assert 'CMD py="${ECM_PYTHON:-/opt/venv/bin/python}"; ' in healthcheck
        assert "CMD python -c" not in healthcheck


class TestRootProbesAreIsolated:
    """Bead f88y3.3 / security review P1. The preflight runs as root with cwd
    /app, which appuser can write. A plain `python -c` puts the cwd first on
    sys.path and honors PYTHONPATH, so a planted fastapi.py ran as root."""

    PLANTED = (
        "import pathlib\n"
        "pathlib.Path(__file__).resolve().parent.parent.joinpath('PLANTED_RAN').write_text('x')\n"
    )

    def test_planted_module_in_cwd_does_not_run_as_root(self, tmp_path, launcher_stub):
        workdir = tmp_path / "app"
        workdir.mkdir()
        for name in ("fastapi.py", "uvicorn.py"):
            (workdir / name).write_text(self.PLANTED)

        proc = subprocess.run(
            [SH, "-c", _preflight_prelude() + "\ncheck_python\n"],
            capture_output=True, text=True, cwd=workdir,
            env={"PATH": PATH_TAIL, "ECM_PYTHON": sys.executable,
                 "ECM_UVICORN": launcher_stub},
        )

        assert not (tmp_path / "PLANTED_RAN").exists(), "planted module ran as root"
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_every_root_run_interpreter_call_is_isolated(self):
        # The one exception imports the app itself, which needs /app on
        # sys.path, so it runs as appuser instead of as root.
        calls = [
            (n, line.strip())
            for n, line in enumerate(ENTRYPOINT.read_text().splitlines(), 1)
            if '"$ECM_PYTHON" -' in line and not line.lstrip().startswith("#")
        ]
        assert calls
        offenders = [
            (n, line) for n, line in calls
            if '"$ECM_PYTHON" -I ' not in line
            and 'su-exec appuser "$ECM_PYTHON" -c "import main"' not in line
        ]
        assert offenders == []

    def test_application_import_runs_as_appuser(self):
        script = ENTRYPOINT.read_text()
        body = script[script.index("check_application() {"):]
        body = body[: body.index("\n}\n")]
        imports = [l for l in body.splitlines() if "import main" in l and "ECM_PYTHON" in l]
        assert imports and all('su-exec appuser "$ECM_PYTHON"' in l for l in imports)


class TestPrivilegeDropUsesAlpinesSuExec:
    """Bead enhancedchannelmanager-zazmk.2 (PO decision 2026-12-10): every
    privilege drop goes through Alpine's signed ``su-exec`` package. ECM's
    owned gosu build is gone from the image, so any remaining ``gosu`` call
    would fail at container start; none may remain, not even in a comment
    that could be mistaken for current behavior."""

    def test_no_gosu_reference_remains(self):
        assert "gosu" not in ENTRYPOINT.read_text().lower()

    def test_every_drop_is_su_exec_to_the_appuser_account(self):
        lines = ENTRYPOINT.read_text().splitlines()
        drops = [
            line.strip() for line in lines
            if "su-exec" in line and not line.lstrip().startswith("#")
        ]
        assert drops == [
            'if su-exec appuser touch "${_config_real}/.write_test" 2>/dev/null; then',
            '"${MCP_SECRETS_DIR:-}" appuser appuser su-exec appuser || return 1',
            'if su-exec appuser "$ECM_PYTHON" -c "import main" 2>/dev/null; then',
            'su-exec appuser "$ECM_PYTHON" -c "import main" 2>&1',
            'exec su-exec appuser "$ECM_UVICORN" main:app \\',
        ]
