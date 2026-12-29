"""A crash while importing main.py is printed scrubbed (enhancedchannelmanager-f88y3.36).

Log redaction and the crash hooks used to be installed partway down main.py,
after FastAPI, the settings module, the database layer and every alert
method had been imported. A failure in any of those reached Python's default
``sys.excepthook``, which printed the raw traceback (exception message
included) to stderr: the container log. ``exit_diagnostics.install()`` now
runs before main.py's first heavy import.

Each test starts the app the way the container does (``uvicorn main:app``)
with a module on ``PYTHONPATH`` that shadows one of main.py's imports and
raises an error quoting a credential URL. The output must not hold the
credential, must carry the ``[EXIT-DIAG]`` line (proof the hook ran rather
than the text happening to be absent) and must keep the non-zero exit status.
The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
USER = "crash" + "User7"
PASSWORD = "Cr4sh" + "Pw" * 6
SECRET_URL = "http://%s:%s@prov.invalid/live/%s/%s/1.ts" % (USER, PASSWORD, USER, PASSWORD)


def _start_with_broken_module(tmp_path: Path, module: str) -> subprocess.CompletedProcess:
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / (module + ".py")).write_text(
        "raise RuntimeError(%r)\n" % ("could not reach " + SECRET_URL),
        encoding="utf-8",
    )
    env = dict(os.environ)
    # The shadow comes first. The working directory is NOT the backend: it
    # would be sys.path[0] and the real module would win over the shadow.
    env["PYTHONPATH"] = os.pathsep.join([str(shadow), str(BACKEND_DIR)])
    env["CONFIG_DIR"] = str(tmp_path / "config")
    return subprocess.run(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "0"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    "module",
    [
        # main.py's very first import.
        "fastapi",
        # An app module imported before the old install point.
        "dispatcharr_client",
    ],
)
def test_import_crash_output_is_scrubbed(tmp_path, module):
    result = _start_with_broken_module(tmp_path, module)
    output = result.stdout + result.stderr

    assert result.returncode != 0, output
    # Instrument check: the shadow, not the real module, was imported.
    assert "Application startup complete" not in output, output
    assert PASSWORD not in output, output
    assert USER not in output, output
    assert "[EXIT-DIAG]" in output, output
    assert "RuntimeError" in output, output
