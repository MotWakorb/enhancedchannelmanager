"""Bead vqnrh: every pass-only ``except`` in ``routers/backup.py`` says why.

Bead bad4o explained the two handlers CodeQL's ``py/empty-except`` flagged
and held those two methods to a comment. Six more pass-only handlers in the
module had none; they now do, with their behaviour unchanged. This check
covers the whole module, so a new pass-only handler needs a comment inside it
(on the ``except`` line, the ``pass`` line or between them).
"""
import ast
import io
import tokenize
from pathlib import Path

import routers.backup as backup

_SOURCE_PATH = Path(backup.__file__)


def _comment_lines(source: str) -> set[int]:
    return {
        tok.start[0]
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.COMMENT
    }


def _pass_only_handlers(source: str) -> list[ast.ExceptHandler]:
    return [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ExceptHandler)
        and len(node.body) == 1
        and isinstance(node.body[0], ast.Pass)
    ]


def test_every_pass_only_except_in_backup_router_says_why():
    source = _SOURCE_PATH.read_text(encoding="utf-8")
    comments = _comment_lines(source)
    handlers = _pass_only_handlers(source)
    # The check is not vacuous: the module has pass-only handlers to hold.
    assert len(handlers) >= 9
    unexplained = [
        handler.lineno
        for handler in handlers
        if not any(
            line in comments
            for line in range(handler.lineno, handler.body[0].end_lineno + 1)
        )
    ]
    assert unexplained == [], (
        "pass-only except blocks without a comment at lines: %s" % unexplained
    )


def test_the_check_catches_an_unexplained_handler():
    """Smoke test: the same check flags a bare handler and passes a commented one."""
    bare = "try:\n    x()\nexcept OSError:\n    pass\n"
    explained = "try:\n    x()\nexcept OSError:\n    # why\n    pass\n"
    for source, expected in ((bare, [3]), (explained, [])):
        comments = _comment_lines(source)
        found = [
            h.lineno for h in _pass_only_handlers(source)
            if not any(line in comments for line in range(h.lineno, h.body[0].end_lineno + 1))
        ]
        assert found == expected
