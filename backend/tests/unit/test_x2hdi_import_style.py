"""One import of a module per file where CodeQL flagged two (bead x2hdi).

* ``log_utils`` imported ``obfuscate`` both as ``import obfuscate`` (inside
  functions) and ``from obfuscate import ...`` (CodeQL 2764,
  py/import-and-import-from). It now uses the module form only, read by
  attribute at call time, so a test that patches an ``obfuscate`` rule
  reaches every ``log_utils`` caller.
* ``tasks.channel_pipeline`` imported ``validator_refusal_text`` from
  ``log_utils`` inside a function while also importing ``log_utils`` at module
  top (the site of CodeQL 2770, py/cyclic-import). The name now comes from the
  module-top import; the cycle itself is the backend's large pre-existing one.
"""
import ast
from pathlib import Path

import log_utils
import obfuscate

BACKEND = Path(__file__).resolve().parents[2]


def _imports_of(path: Path, module: str) -> list[tuple[str, bool]]:
    """("import" | "from", at_module_top) for every import of ``module``."""
    tree = ast.parse(path.read_text())
    top = {id(node) for node in tree.body}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module and not node.level:
            found.append(("from", id(node) in top))
        elif isinstance(node, ast.Import) and any(a.name == module for a in node.names):
            found.append(("import", id(node) in top))
    return found


def test_log_utils_imports_obfuscate_once_as_a_module():
    assert _imports_of(BACKEND / "log_utils.py", "obfuscate") == [("import", True)]


def test_channel_pipeline_task_imports_log_utils_only_at_module_top():
    assert _imports_of(BACKEND / "tasks" / "channel_pipeline.py", "log_utils") == [("from", True)]


def test_a_patched_obfuscate_rule_reaches_log_utils(monkeypatch):
    """The module form binds at call time: a patched rule is the one that runs."""
    monkeypatch.setattr(obfuscate, "_redact_schemeless_url_paths", lambda text: "patched")

    result = log_utils._redact_persistent_rules("hooks.example.invalid/services/x")

    assert "patched" in result
