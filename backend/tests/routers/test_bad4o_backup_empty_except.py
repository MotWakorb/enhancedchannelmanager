"""Bead bad4o: no unexplained empty ``except`` block in ``routers/backup.py``.

CodeQL's ``py/empty-except`` flagged two handlers (alerts 2754 and 2755):

* ``_RestoreUploadLease.cleanup`` swallowing ``FileNotFoundError`` when the
  restore upload copy is already gone;
* ``_RestoreUploadCopy.discard`` swallowing an ``OSError`` from closing the
  partial upload it is about to remove.

Both are deliberate, so each keeps its behaviour and says why. The static
check below holds those two methods to that: a handler whose body is only
``pass`` must carry a comment inside it. The behavioural tests pin that the
two handlers still swallow what they swallowed.
"""
import ast
import io
import os
import tokenize
from pathlib import Path
from unittest.mock import patch

import routers.backup as backup

_SOURCE_PATH = Path(backup.__file__)


def _comment_lines(source: str) -> set[int]:
    return {
        tok.start[0]
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.COMMENT
    }


_FLAGGED_METHODS = {
    ("_RestoreUploadLease", "cleanup"),
    ("_RestoreUploadCopy", "discard"),
}


def _bare_pass_handlers(source: str) -> dict[tuple[str, str], list[ast.ExceptHandler]]:
    tree = ast.parse(source)
    found: dict[tuple[str, str], list[ast.ExceptHandler]] = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for func in cls.body:
            if (cls.name, getattr(func, "name", None)) not in _FLAGGED_METHODS:
                continue
            found[(cls.name, func.name)] = [
                node for node in ast.walk(func)
                if isinstance(node, ast.ExceptHandler)
                and len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
            ]
    return found


def test_the_flagged_pass_only_excepts_say_why():
    source = _SOURCE_PATH.read_text(encoding="utf-8")
    comments = _comment_lines(source)
    handlers = _bare_pass_handlers(source)
    assert set(handlers) == _FLAGGED_METHODS
    unexplained = [
        (name, handler.lineno)
        for name, found in handlers.items()
        for handler in found
        if not any(
            line in comments
            for line in range(handler.lineno, handler.body[0].end_lineno + 1)
        )
    ]
    assert unexplained == [], (
        "pass-only except blocks without a comment: %s" % unexplained
    )


def test_lease_cleanup_ignores_an_already_removed_copy(tmp_path):
    copy = tmp_path / "ecm-restore-up-gone.zip"
    copy.write_bytes(b"x")
    fd = os.open(copy, os.O_RDONLY)
    lease = backup._RestoreUploadLease(copy, fd)
    with patch.object(backup, "_same_inode", return_value=True), \
            patch.object(Path, "unlink", side_effect=FileNotFoundError()):
        lease.cleanup()  # must not raise
    # The descriptor is still released.
    try:
        os.fstat(fd)
    except OSError:
        released = True
    else:
        released = False
    assert released


class _CloseFails:
    def close(self):
        raise OSError("close failed")


def test_discard_removes_the_copy_even_when_close_fails(tmp_path):
    with patch.object(backup, "_require_free_space"):
        upload = backup._RestoreUploadCopy(tmp_path, source="saved")
    upload.write(b"partial")
    upload._out.close()
    upload._out = _CloseFails()
    result = upload.discard(ValueError("boom"))
    assert result is None
    assert not upload.path.exists()
