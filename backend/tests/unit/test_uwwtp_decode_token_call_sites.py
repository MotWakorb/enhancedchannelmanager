"""Inventory of bare ``decode_token`` callers (bead enhancedchannelmanager-uwwtp).

``auth.tokens.decode_token`` accepts any JWT the server signed, refresh tokens
included. Request authentication must go through
``auth.tokens.decode_access_token`` (or ``auth.dependencies.decode_token_safe``,
which wraps it), which refuses anything whose ``type`` is not ``"access"``.

This test walks the backend source and fails when a function not on the
allow-list calls the bare decode, so a new auth path cannot quietly regress to
accepting refresh tokens. Extending the allow-list means the new caller handles
the ``type`` claim itself; say how in the entry.
"""
import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]

# (path relative to backend/, enclosing function) -> why the bare decode is right.
ALLOWED_CALLERS = {
    ("auth/tokens.py", "decode_access_token"): "the type-checking wrapper itself",
    ("auth/tokens.py", "refresh_access_token"): "requires type == 'refresh'",
    ("auth/tokens.py", "rotate_refresh_token"): "requires type == 'refresh'",
    ("auth/routes.py", "refresh_tokens"): "requires type == 'refresh'",
}


def _bare_decode_callers() -> set[tuple[str, str]]:
    found = set()
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith(("tests/", ".venv/", "alembic/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                name = (
                    target.id if isinstance(target, ast.Name)
                    else target.attr if isinstance(target, ast.Attribute)
                    else None
                )
                if name == "decode_token":
                    found.add((rel, func.name))
    return found


def test_only_allow_listed_functions_call_the_bare_decode():
    callers = _bare_decode_callers()
    unexpected = callers - set(ALLOWED_CALLERS)
    assert not unexpected, (
        "These functions call auth.tokens.decode_token directly. Use "
        "decode_access_token for request authentication, or add an "
        f"allow-list entry saying how the type claim is checked: {sorted(unexpected)}"
    )


def test_allow_list_has_no_stale_entries():
    """Keeps the walk honest: every listed caller is actually found."""
    callers = _bare_decode_callers()
    stale = set(ALLOWED_CALLERS) - callers
    assert not stale, f"Allow-listed but no longer calling decode_token: {sorted(stale)}"
