"""No application code may write YAML with the full dumper (bead zmcuc).

Every YAML file ECM writes is read back by a safe loader, so ``yaml.dump`` /
``yaml.dump_all`` (or any ``Dumper=`` other than a Safe dumper) can only
produce ``!!python/...`` tags that ECM itself refuses. The check parses each
non-test ``.py`` file under ``backend/`` with ``ast``, so a comment or string
that mentions ``yaml.dump(`` does not count, and an aliased import does.
"""
from __future__ import annotations

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
_FULL_DUMPERS = {"dump", "dump_all"}
_SAFE_DUMPERS = {"SafeDumper", "CSafeDumper"}
_SKIP_PARTS = {"tests", "__pycache__", ".venv", "node_modules"}


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else "%s.%s" % (base, node.attr)
    return None


def find_unsafe_dumps(path: Path) -> list[str]:
    """Return ``"<path>:<line>: <reason>"`` for each unsafe dump call in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    yaml_modules = {"yaml"}
    dump_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "yaml":
                    yaml_modules.add(alias.asname or "yaml")
        elif isinstance(node, ast.ImportFrom) and node.module == "yaml":
            for alias in node.names:
                if alias.name in _FULL_DUMPERS:
                    dump_names.add(alias.asname or alias.name)

    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _FULL_DUMPERS
            and isinstance(func.value, ast.Name)
            and func.value.id in yaml_modules
        ):
            found.append("%s:%d: %s.%s()" % (path, node.lineno, func.value.id, func.attr))
        elif isinstance(func, ast.Name) and func.id in dump_names:
            found.append("%s:%d: %s() imported from yaml" % (path, node.lineno, func.id))
        for keyword in node.keywords:
            if keyword.arg != "Dumper":
                continue
            name = _dotted(keyword.value)
            if name is None or name.rsplit(".", 1)[-1] not in _SAFE_DUMPERS:
                found.append("%s:%d: Dumper=%s" % (path, node.lineno, name or "<expr>"))
    return found


def _application_files() -> list[Path]:
    return [
        path
        for path in sorted(BACKEND.rglob("*.py"))
        if not _SKIP_PARTS.intersection(path.relative_to(BACKEND).parts)
    ]


def test_no_application_code_uses_the_full_yaml_dumper():
    files = _application_files()
    # Not vacuous: the walk reaches the routers that write exports.
    assert BACKEND / "routers" / "backup.py" in files
    assert len(files) > 100
    offenders = [hit for path in files for hit in find_unsafe_dumps(path)]
    assert offenders == []


def test_the_guard_flags_each_unsafe_form(tmp_path):
    source = tmp_path / "unsafe.py"
    source.write_text(
        "import yaml\n"
        "import yaml as y\n"
        "from yaml import dump_all as everything\n"
        "yaml.dump(x)\n"
        "y.dump_all([x])\n"
        "everything([x])\n"
        "yaml.safe_dump(x, Dumper=yaml.Dumper)\n"
        "yaml.dump_all\n"  # a reference, not a call: not flagged
    )
    hits = find_unsafe_dumps(source)
    lines = {hit.split(":")[-2].rsplit(":", 1)[-1] for hit in hits}
    assert sorted(hit.split(": ", 1)[1] for hit in hits) == sorted([
        "yaml.dump()",
        "y.dump_all()",
        "everything() imported from yaml",
        "Dumper=yaml.Dumper",
    ])
    assert lines == {"4", "5", "6", "7"}


def test_the_guard_ignores_comments_strings_and_safe_dumpers(tmp_path):
    source = tmp_path / "safe.py"
    source.write_text(
        "import yaml\n"
        "# yaml.dump(x) in a comment\n"
        "NOTE = 'never call yaml.dump(x)'\n"
        "yaml.safe_dump(x)\n"
        "yaml.dump_all_documents = None\n"
        "yaml.safe_dump(x, Dumper=yaml.SafeDumper)\n"
        "yaml.safe_dump(x, Dumper=CSafeDumper)\n"
    )
    assert find_unsafe_dumps(source) == []
