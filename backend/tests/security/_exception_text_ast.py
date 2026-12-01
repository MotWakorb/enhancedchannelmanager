"""Shared AST analysis behind the raw-exception-text guards.

Two guards use it: the 3hob5 log guard
(``test_channels_router_log_redaction._raw_exception_log_calls``) and the
f88y3.5 text guard (``test_channel_pipeline_router_log_redaction``). Both ask
the same question, "is exception text rendered here without passing through a
redactor?", and used to answer it with two hand-kept pattern lists that missed
different shapes. The f88y3.5 security review probed both with
``"%s" % e``, ``"{}".format(e)``, ``e.args``, ``e.__cause__``, a re-bound
``err = e``, ``traceback.format_exc()``, ``self.logger`` / ``log`` receivers and
``logging.exception(f"...")``; each is recognised here and pinned by a bite
test in the guard modules.

What counts as an EXCEPTION EXPRESSION: a name bound by an enclosing
``except ... as`` clause, a name re-bound from one inside the same function
(``err = e``), and ``.args`` / ``.__cause__`` / ``.__context__`` of either
(subscripts included, so ``e.args[0]``). Other attributes (``e.status_code``,
``e.detail`` on ECM's own exceptions) are not exception text.

What counts as RENDERING one: ``str()`` / ``repr()``, an f-string field,
``"..." % exc`` (alone or in a tuple), ``"...".format(exc)``, a ``detail=exc``
keyword, and any ``traceback.format_*`` / ``print_exc`` call. A rendering is
safe when an enclosing call is a redactor, or when its own line carries
``# local-exception-text: <reason>``.
"""
from __future__ import annotations

import ast

REDACTORS = frozenset({
    "redact_exception",
    "redact_log_diagnostic",
    "scrub_upstream_error_text",
    "upstream_error_detail",
    "_safe_failure_message",
    "_safe_compensation_error",
    "_yaml_error_detail",
    "yaml_error_detail",
    "limit_message",
    "redact_secrets",
})
LOCAL_TEXT_MARKER = "# local-exception-text:"
EXCEPTION_TEXT_ATTRS = frozenset({"args", "__cause__", "__context__"})
LOGGER_NAMES = frozenset({"logger", "log", "_logger", "_log", "logging"})
LOGGER_ATTRS = frozenset({"logger", "_logger", "log"})
TRACEBACK_RENDERERS = frozenset({
    "format_exc", "format_exception", "format_exception_only", "format_tb",
    "format_stack", "print_exc", "print_exception",
})


def call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def is_logger(expr: ast.AST) -> bool:
    """``logger``, ``log``, ``logging`` and ``self.logger``-style receivers."""
    if isinstance(expr, ast.Name):
        return expr.id in LOGGER_NAMES
    return isinstance(expr, ast.Attribute) and expr.attr in LOGGER_ATTRS


class Module:
    def __init__(self, source: str):
        self.source = source
        self.lines = source.splitlines()
        self.tree = ast.parse(source)
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self._rebinds: dict[int, set[str]] = {}

    # -- scope ---------------------------------------------------------
    def ancestors(self, node: ast.AST):
        current = self.parents.get(node)
        while current is not None:
            yield current
            current = self.parents.get(current)

    def enclosing_function(self, node: ast.AST) -> ast.AST:
        for ancestor in self.ancestors(node):
            if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return ancestor
        return self.tree

    def _function_rebinds(self, function: ast.AST) -> set[str]:
        key = id(function)
        if key in self._rebinds:
            return self._rebinds[key]
        names: set[str] = set()
        self._rebinds[key] = names
        changed = True
        while changed:
            changed = False
            for node in ast.walk(function):
                if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                        and isinstance(node.targets[0], ast.Name)):
                    continue
                if self.enclosing_function(node) is not function:
                    continue
                target = node.targets[0].id
                if target in names:
                    continue
                handlers = self._handler_names(node)
                if self.is_exception_expr(node.value, handlers | names):
                    names.add(target)
                    changed = True
        return names

    def _handler_names(self, node: ast.AST) -> set[str]:
        return {
            ancestor.name for ancestor in self.ancestors(node)
            if isinstance(ancestor, ast.ExceptHandler) and ancestor.name
        }

    def bound_at(self, node: ast.AST) -> set[str]:
        return self._handler_names(node) | self._function_rebinds(
            self.enclosing_function(node)
        )

    # -- classification ------------------------------------------------
    @staticmethod
    def is_exception_expr(expr: ast.AST, bound: set[str]) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in bound
        if isinstance(expr, ast.Subscript):
            return Module.is_exception_expr(expr.value, bound)
        if isinstance(expr, ast.Attribute) and expr.attr in EXCEPTION_TEXT_ATTRS:
            return Module.is_exception_expr(expr.value, bound)
        return False

    def is_safe(self, node: ast.AST) -> bool:
        lineno = getattr(node, "lineno", None)
        if lineno is not None and LOCAL_TEXT_MARKER in self.lines[lineno - 1]:
            return True
        return any(
            isinstance(ancestor, ast.Call) and call_name(ancestor) in REDACTORS
            for ancestor in self.ancestors(node)
        )

    def rendering(self, node: ast.AST) -> str | None:
        """Label ``node`` if it renders exception text, else ``None``."""
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == "traceback" \
                and node.func.attr in TRACEBACK_RENDERERS:
            return f"traceback.{node.func.attr}()"
        if isinstance(node, (ast.FormattedValue, ast.Call, ast.BinOp, ast.keyword,
                             ast.Attribute)):
            bound = self.bound_at(node)
        else:
            return None
        if not bound:
            return None
        exc = lambda expr: self.is_exception_expr(expr, bound)  # noqa: E731
        if isinstance(node, ast.FormattedValue) and exc(node.value):
            return f"f-string {{{ast.unparse(node.value)}}}"
        if isinstance(node, ast.Call):
            name = call_name(node)
            if isinstance(node.func, ast.Name) and name in ("str", "repr") \
                    and node.args and exc(node.args[0]):
                return ast.unparse(node)
            if isinstance(node.func, ast.Attribute) and name == "format" and (
                any(exc(arg) for arg in node.args)
                or any(exc(kw.value) for kw in node.keywords)
            ):
                return "format(" + ", ".join(
                    ast.unparse(a) for a in node.args if exc(a)) + ")"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            right = node.right
            items = right.elts if isinstance(right, ast.Tuple) else [right]
            hits = [item for item in items if exc(item)]
            if hits:
                return "% " + ", ".join(ast.unparse(item) for item in hits)
        if isinstance(node, ast.keyword) and node.arg == "detail" and exc(node.value):
            return f"detail={ast.unparse(node.value)}"
        # ``e.args`` IS the message text, so using it as a plain value (a dict
        # entry, a list item) carries it as surely as ``str(e)``. Reported only
        # where no enclosing rendering above already names it.
        if isinstance(node, ast.Attribute) and node.attr == "args" and exc(node.value):
            parent = self.parents.get(node)
            while isinstance(parent, ast.Subscript):
                parent = self.parents.get(parent)
            if self._names_args_already(parent, bound):
                return None
            return ast.unparse(node)
        return None

    def _names_args_already(self, parent: ast.AST | None, bound: set[str]) -> bool:
        """True when ``parent`` is itself a rendering that would report it, or
        a logger call argument the log guard reports as ``bare``."""
        if parent is None:
            return False
        if isinstance(parent, ast.FormattedValue):
            return True
        if isinstance(parent, ast.Call):
            name = call_name(parent)
            if name in ("str", "repr", "format") or (
                isinstance(parent.func, ast.Attribute) and is_logger(parent.func.value)
            ):
                return True
        if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Mod):
            return True
        if isinstance(parent, ast.Tuple) and isinstance(
            self.parents.get(parent), ast.BinOp
        ):
            return True
        return isinstance(parent, ast.keyword) and parent.arg == "detail"

    def unsafe_renderings(self, root: ast.AST) -> list[tuple[int, str]]:
        found = []
        for node in ast.walk(root):
            label = self.rendering(node)
            if label is None or self.is_safe(node):
                continue
            lineno = getattr(node, "lineno", None) or getattr(
                self.parents.get(node), "lineno", 0)
            found.append((lineno, label))
        return found
