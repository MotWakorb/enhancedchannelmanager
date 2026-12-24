"""The outbound chokepoint imports nothing from ECM (bead 8mpbh, CodeQL py/cyclic-import).

``dispatcharr_client`` imports ``security.ssrf`` and ``security.stream_outbound``.
Any ECM module either of them imports, even inside a function, can lead back
to the client (``config`` and ``log_utils`` both do), which CodeQL reports as
an import cycle beginning at the client. So the two modules import only the
standard library, third-party packages and each other; ``config`` hands
``security.ssrf`` its settings reader instead of being imported by it.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
CHOKEPOINT = ("security/ssrf.py", "security/stream_outbound.py")


def _ecm_top_level_names() -> set[str]:
    names = {p.stem for p in BACKEND.glob("*.py")}
    names |= {p.parent.name for p in BACKEND.glob("*/__init__.py")}
    return names - {"conftest"}


def _imported_names(source: str) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found.append((node.lineno, "." * node.level + (node.module or "")))
            else:
                found.append((node.lineno, node.module))
    return found


def _ecm_imports(source: str) -> list[str]:
    ecm = _ecm_top_level_names()
    bad = []
    for line, name in _imported_names(source):
        if name.startswith("."):
            bad.append(f"{line}: relative import {name}")
            continue
        top = name.split(".")[0]
        if top == "security" and name in {"security", "security.ssrf", "security.stream_outbound"}:
            continue
        if top in ecm:
            bad.append(f"{line}: {name}")
    return bad


@pytest.mark.parametrize("relative", CHOKEPOINT)
def test_the_chokepoint_imports_no_ecm_module(relative):
    assert _ecm_imports((BACKEND / relative).read_text()) == []


@pytest.mark.parametrize(
    "source",
    [
        "from config import get_settings\n",
        "def f():\n    from config import get_settings\n",
        "def f():\n    import log_utils\n",
        "from security.redaction import x\n",
        "from . import ssrf\n",
    ],
)
def test_the_check_catches_an_ecm_import(source):
    assert _ecm_imports(source) != []


def test_the_dispatcharr_client_does_not_import_media_connection_errors():
    # media_connection_errors lazily imports log_utils, which imports the
    # client back; the client takes OutboundRefusedError from security.ssrf.
    names = [name for _, name in _imported_names((BACKEND / "dispatcharr_client.py").read_text())]
    assert "media_connection_errors" not in names


def test_importing_the_chokepoint_loads_no_ecm_module():
    probe = (
        "import sys, security.stream_outbound\n"
        "print(sorted(m for m in ('config', 'log_utils', 'dispatcharr_client',"
        " 'media_connection_errors') if m in sys.modules))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=BACKEND, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out == "[]"


def test_config_registers_the_settings_reader_the_mode_follows():
    import config
    from unittest.mock import patch

    from security import ssrf
    from security.ssrf import SSRFMode

    class _Settings:
        ssrf_outbound_mode = "public_only"

    with patch.object(config, "get_settings", lambda: _Settings()):
        assert ssrf.get_ssrf_mode() is SSRFMode.PUBLIC_ONLY


def test_the_mode_fails_closed_when_no_settings_are_loaded(monkeypatch):
    from security import ssrf

    monkeypatch.setattr(ssrf, "_settings_reader", None)
    with pytest.raises(ssrf.SSRFError):
        ssrf.get_ssrf_mode()
