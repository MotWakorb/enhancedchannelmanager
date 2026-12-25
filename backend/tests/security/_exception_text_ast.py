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

HELPERS (bead enhancedchannelmanager-f88y3.11, security review). An exception
passed whole to a function used to drop out of sight: inside
``_degraded_section(key, exc)`` the name ``exc`` is a parameter, not an
``except`` name, so ``"... %s" % exc`` there went unflagged and reached the
backup export. Two rules close that:

* A parameter of a function DEFINED IN THE SAME MODULE is an exception
  expression when any call site passes it one (positionally or by keyword),
  followed to a fixed point, so a rendering inside the helper is reported at
  the helper's own line.
* ``unsafe_handoffs`` reports every other call that receives an exception
  whole: not a redactor, not a logger (the log guard owns those), not a type
  inspection (``isinstance`` and friends), and not a module function (followed
  above). Each one must carry ``# exception-handoff: <reason>`` on one of the
  call's lines.

WIDENED (bead enhancedchannelmanager-f88y3.13). Five more shapes, each pinned
by a bite test in ``test_channels_router_log_redaction``:

* ``sys.exc_info()`` / ``sys.exception()`` are exception expressions (index
  ``[0]``, the type, is not), and so is a name unpacked from one
  (``_, err, _ = sys.exc_info()``).
* ``traceback`` renderers are found under any import spelling:
  ``import traceback as tb`` and ``from traceback import format_exc [as f]``.
* TEXT NAMES: a name assigned (``=``, ``+=``, annotated) from an expression
  that renders exception text or carries a text name or a wrapped exception
  (``msg = str(e)``, ``line = f"...{msg}"``, ``ctx = {"error": e}``). Logging
  one is logging the text.
* WRAPPED: an exception expression reached through list, tuple, set, dict,
  starred or conditional-expression nodes (``[e]``, ``{"error": e}``).
* Any logger receiver: ``logger``-ish names (``audit_logger``, ``_LOG``,
  ``self._log``), a name or attribute assigned from ``logging.getLogger(...)``
  (or ``.getChild``), a ``getLogger(...)`` call itself, and an aliased
  ``logging`` module. A logger CALL is one of the standard logging methods on
  such a receiver.

Exceptions that never pass an ``except`` (review item S7-2): ``task.exception()``
/ ``fut.exception()`` (no arguments, not on a logger) is an exception
expression, and so is a name assigned ``[await] gather(...,
return_exceptions=True)``, an element of it (``tail[0]``) and a loop target that
takes its elements (``for r in tail``, ``enumerate(tail)``, ``zip(..., tail)``).
An ``isinstance(r, BaseException)`` narrowing is not followed, so the non-error
branch counts too.

PERSISTED SINKS (bead enhancedchannelmanager-f88y3.14). Text that is STORED
outlives the process and comes back through the UI and API: a ``TaskResult``
(the task-history row), a journal or notification call, an alert, a restore
``FailureDetail``, and a ``.message`` / ``.error`` style field or key.
``persisted_sink_leaks`` reports every rendering, text name, whole or wrapped
exception, and module helper that returns exception text, reaching one of
those. A ``# local-exception-text:`` marker does NOT excuse it there: that
marker says the text stays in the process. ``# stored-exception-text:
<reason>`` (on the rendering's line or the stored argument's) is the
exemption for text that is safe by construction, and also satisfies the text
guard.

WIDENED SINKS (bead enhancedchannelmanager-f88y3.18, SEC-8 review S8-2 and
S8-7). Each shape below is pinned by a bite test in
``test_f88y3_18_persisted_sink_gaps``:

* More stored field names (:data:`PERSISTED_FIELDS`): ``last_error``,
  ``failure_reason``, ``status_message``, ``description``, ``errors`` (as in
  ``details["errors"]``) and ``validation_error``.
* A stored field passed as a KEYWORD: to a constructor (any call whose name
  starts with a capital: an ORM row such as ``TaskExecution(error=...)`` or
  ``JournalEntry(description=...)``, a result object such as
  ``CertificateResult(error=...)``), to ``d.update(error=...)``,
  ``update(...).values(error=...)`` or ``dict(error=...)``. ``setattr(row,
  "error", ...)`` is a field assignment. ``bulk_insert_mappings`` rows are
  ``{"error": ...}`` literals, already a sink.
* ``row.<column> = json.dumps(...)`` stores whatever the JSON holds.
* ``self._set_progress(current_item=...)``: task progress is served by the API.
* A LIST that collects exception text (``errors.append(f"... {e}")``,
  ``.extend``, ``.insert``, ``.add``) is a text name, so storing it later
  (``"; ".join(errors)``) is reported.
* A HELPER that returns exception text from its own ``except`` block is
  reported where its result is stored, with or without an exception
  argument; methods called as ``self.<name>(...)`` / ``cls.<name>(...)`` are
  followed like module functions.
* A SINK ALIAS: ``from journal import log_entry as record`` or ``add =
  journal.log_entry`` makes ``record(...)`` / ``add(...)`` a sink call.
* Exception ATTRIBUTES that carry upstream text when stored: ``e.message``,
  ``e.msg``, ``e.strerror``, ``e.reason`` and ``e.text``.
* The stored-text marker excuses only the argument whose own lines carry it,
  not every argument of a multi-line sink call.
* A module function whose every ``return`` is a redactor call (such as
  ``tls/routes._redact`` returning ``redact_secret_values(...)``) is itself
  a redactor, and so are ``redact_secret_values`` and
  ``validator_refusal_text``.
* S8-7: the stored-text marker no longer excuses a LOG rendering. A log line
  needs a redactor or the local-text marker (``unsafe_renderings(...,
  for_log=True)``).

Known limits, not covered: a helper in ANOTHER module, an alias passed
through a container or a parameter, and text that crosses a ``return`` or
``raise`` into a caller in another module. The schedule-validator raises
are covered separately (``test_f88y3_18_persisted_sink_gaps``, S8-5).
"""
from __future__ import annotations

import ast
import re

REDACTORS = frozenset({
    "redact_exception",
    "redact_exception_text",
    "redact_log_diagnostic",
    "scrub_upstream_error_text",
    "upstream_error_detail",
    "_safe_failure_message",
    "_safe_compensation_error",
    "_yaml_error_detail",
    "yaml_error_detail",
    "limit_message",
    "redact_secrets",
    "redact_media_diagnostic",
    "stored_exception_text",
    # ECM's own validator text, else ``stored_exception_text`` (f88y3.18).
    "validator_refusal_text",
    # Known values by identity, then ``redact_secrets`` (tls/redaction.py).
    "redact_secret_values",
})
LOCAL_TEXT_MARKER = "# local-exception-text:"
STORED_TEXT_MARKER = "# stored-exception-text:"
HANDOFF_MARKER = "# exception-handoff:"
# Calls whose arguments are stored or sent on (see "PERSISTED SINKS").
PERSISTED_SINK_CALLS = frozenset({
    "TaskResult", "FailureDetail",
    "log_entry", "log_entries", "journal_lifecycle",
    "create_notification", "create_notification_internal", "update_notification",
    "notify", "_notify_task_result", "send_alert",
    "_save_probe_history", "_fail", "fail_selected_execution", "_write_marker",
    "_emit_abort", "_set_progress",
})
# Stored fields: ``row.error = ...``, ``outcome["error"] = ...``, a
# ``{"error": ...}`` literal and an ``error=`` keyword (see "WIDENED SINKS").
PERSISTED_FIELDS = frozenset({
    "message", "error", "error_message", "retry_error", "last_run_error",
    "last_error", "failure_reason", "status_message", "description", "errors",
    "validation_error", "last_renewal_error",
})
# Non-constructor calls whose stored-field keywords are stored.
KEYWORD_SINK_CALLS = frozenset({"update", "values", "dict"})
# Calls that add one element to a collection (see "WIDENED SINKS").
COLLECTION_ADDERS = frozenset({"append", "extend", "insert", "add", "appendleft"})
# Exception attributes that carry upstream text when stored.
STORED_EXCEPTION_TEXT_ATTRS = frozenset({"message", "msg", "strerror", "reason", "text"})
# Receive an exception but only read its type or identity.
TYPE_INSPECTORS = frozenset({
    "isinstance", "issubclass", "type", "id", "getattr", "hasattr", "callable",
})
EXCEPTION_TEXT_ATTRS = frozenset({"args", "__cause__", "__context__"})
LOGGER_NAMES = frozenset({"logger", "log", "_logger", "_log", "logging"})
LOGGER_ATTRS = frozenset({"logger", "_logger", "log"})
# ``log``/``logger`` as a whole word of a snake_case name (``_LOG``,
# ``task_log``) or ``logger`` anywhere (``audit_logger``, ``LOGGER``). Not
# ``catalog`` or ``dialog``.
LOGGER_NAME_RE = re.compile(r"(?i)(?:^|_)log(?:_|$)|logger")
LOG_METHODS = frozenset({
    "debug", "info", "warning", "warn", "error", "exception", "critical",
    "fatal", "log",
})
GETLOGGER_CALLS = frozenset({"getLogger", "getChild"})
TRACEBACK_RENDERERS = frozenset({
    "format_exc", "format_exception", "format_exception_only", "format_tb",
    "format_stack", "print_exc", "print_exception",
})
# Containers an exception can ride inside a log argument without rendering.
WRAPPERS = (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Starred, ast.IfExp)


def call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_logger_name(expr: ast.AST) -> bool:
    """A receiver spelled like a logger, without module context."""
    if isinstance(expr, ast.Name):
        return expr.id in LOGGER_NAMES or bool(LOGGER_NAME_RE.search(expr.id))
    if isinstance(expr, ast.Attribute):
        return expr.attr in LOGGER_ATTRS or bool(LOGGER_NAME_RE.search(expr.attr))
    return False


def is_task_exception_call(expr: ast.AST) -> bool:
    """``task.exception()`` / ``fut.exception()``: returns the exception. A
    logger's ``.exception(...)`` takes a message, so it never matches."""
    return (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "exception" and not expr.args and not expr.keywords
            and not _is_logger_name(expr.func.value))


def is_gather_with_exceptions(expr: ast.AST) -> bool:
    """``[await] asyncio.gather(..., return_exceptions=True)``: its results
    include the exceptions themselves."""
    if isinstance(expr, ast.Await):
        expr = expr.value
    return isinstance(expr, ast.Call) and call_name(expr) == "gather" and any(
        kw.arg == "return_exceptions" and isinstance(kw.value, ast.Constant)
        and bool(kw.value.value)
        for kw in expr.keywords
    )


def is_exc_info_call(expr: ast.AST) -> bool:
    """``sys.exc_info()``, ``exc_info()`` (imported) or ``sys.exception()``."""
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if isinstance(func, ast.Name):
        return func.id == "exc_info"
    return (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            and func.value.id == "sys" and func.attr in ("exc_info", "exception"))


class Module:
    def __init__(self, source: str):
        self.source = source
        self.lines = source.splitlines()
        self.tree = ast.parse(source)
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self._collect_aliases()
        self._rebinds: dict[int, set[str]] = {}
        self._texts: dict[int, set[str]] = {}
        self._stored_texts: dict[int, set[str]] = {}
        # Module-level functions by name, and the parameters of each that some
        # call site in this module hands an exception (see "HELPERS" above).
        self.functions: dict[str, list[ast.AST]] = {}
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.setdefault(node.name, []).append(node)
        # Methods by name, called as ``self.<name>(...)`` / ``cls.<name>(...)``
        # (f88y3.18).
        self.methods: dict[str, list[ast.AST]] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.methods.setdefault(item.name, []).append(item)
        self._collect_sink_aliases()
        self._collect_local_redactors()
        self._tainted: dict[int, set[str]] = {}
        self._propagate_into_helpers()

    def _collect_sink_aliases(self) -> None:
        """Names that call a persisted sink under another name (f88y3.18)."""
        self.sink_names = set(PERSISTED_SINK_CALLS)
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in PERSISTED_SINK_CALLS and alias.asname:
                        self.sink_names.add(alias.asname)
        changed = True
        while changed:
            changed = False
            for node in ast.walk(self.tree):
                if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                        and isinstance(node.targets[0], ast.Name)):
                    continue
                value = node.value
                name = (value.id if isinstance(value, ast.Name)
                        else value.attr if isinstance(value, ast.Attribute) else None)
                target = node.targets[0].id
                if name in self.sink_names and target not in self.sink_names:
                    self.sink_names.add(target)
                    changed = True

    def _collect_local_redactors(self) -> None:
        """Module functions whose every ``return`` is a redactor call, such as
        ``tls/routes._redact`` returning ``redact_secret_values(...)``
        (f88y3.18): a call to one is redacted text."""
        self.local_redactors: set[str] = set()
        changed = True
        while changed:
            changed = False
            for name, functions in self.functions.items():
                if name in self.local_redactors:
                    continue
                if all(self._returns_only_redactor_calls(f) for f in functions):
                    self.local_redactors.add(name)
                    changed = True

    def _returns_only_redactor_calls(self, function: ast.AST) -> bool:
        returns = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Return)
            and self._innermost_function(node) is function
        ]
        return bool(returns) and all(
            isinstance(node.value, ast.Call) and self.is_redactor_call(node.value)
            for node in returns
        )

    def _innermost_function(self, node: ast.AST) -> ast.AST | None:
        current = self.parents.get(node)
        while current is not None and not isinstance(
            current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        ):
            current = self.parents.get(current)
        return current

    def is_redactor_call(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if call_name(node) in REDACTORS:
            return True
        return isinstance(node.func, ast.Name) and node.func.id in getattr(
            self, "local_redactors", ()
        )

    def helper_functions(self, call: ast.Call) -> list[ast.AST]:
        """The module functions or methods ``call`` runs, if it names one."""
        func = call.func
        if isinstance(func, ast.Name):
            return self.functions.get(func.id, [])
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id in ("self", "cls"):
            return self.methods.get(func.attr, [])
        return []

    # -- imports and loggers ------------------------------------------
    def _collect_aliases(self) -> None:
        self.traceback_modules = {"traceback"}
        self.traceback_functions: dict[str, str] = {}
        self.logging_modules = {"logging"}
        self.getlogger_names = set(GETLOGGER_CALLS)
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "traceback":
                        self.traceback_modules.add(alias.asname or alias.name)
                    elif alias.name == "logging":
                        self.logging_modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "traceback":
                for alias in node.names:
                    if alias.name in TRACEBACK_RENDERERS:
                        self.traceback_functions[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module == "logging":
                for alias in node.names:
                    if alias.name == "getLogger":
                        self.getlogger_names.add(alias.asname or alias.name)
        # Names and attributes assigned a logger (``audit = getLogger(...)``,
        # ``self.out = logging.getLogger(...)``).
        self.logger_names: set[str] = set()
        self.logger_attrs: set[str] = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            if not self._is_getlogger_call(value):
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    self.logger_names.add(target.id)
                elif isinstance(target, ast.Attribute):
                    self.logger_attrs.add(target.attr)

    def _is_getlogger_call(self, expr: ast.AST) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name):
            return expr.func.id in self.getlogger_names
        return (isinstance(expr.func, ast.Attribute)
                and expr.func.attr in GETLOGGER_CALLS)

    def is_logger(self, expr: ast.AST) -> bool:
        """A logger receiver: see "WIDENED" in the module docstring."""
        if isinstance(expr, ast.Name):
            return (expr.id in LOGGER_NAMES or expr.id in self.logging_modules
                    or expr.id in self.logger_names
                    or bool(LOGGER_NAME_RE.search(expr.id)))
        if isinstance(expr, ast.Attribute):
            return (expr.attr in LOGGER_ATTRS or expr.attr in self.logger_attrs
                    or bool(LOGGER_NAME_RE.search(expr.attr)))
        return self._is_getlogger_call(expr)

    def is_logger_call(self, node: ast.AST) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in LOG_METHODS and self.is_logger(node.func.value))

    def traceback_renderer(self, node: ast.AST) -> str | None:
        """The real ``traceback`` function name ``node`` calls, if any."""
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id in self.traceback_modules \
                and func.attr in TRACEBACK_RENDERERS:
            return func.attr
        if isinstance(func, ast.Name):
            return self.traceback_functions.get(func.id)
        return None

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _params(function: ast.AST, bound_method: bool = False) -> tuple[list[str], set[str]]:
        args = function.args
        positional = [a.arg for a in (*args.posonlyargs, *args.args)]
        if bound_method and positional and positional[0] in ("self", "cls"):
            positional = positional[1:]
        return positional, set(positional) | {a.arg for a in args.kwonlyargs}

    def _propagate_into_helpers(self) -> None:
        calls = [
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.Call) and self.helper_functions(node)
        ]
        changed = True
        while changed:
            changed = False
            self._rebinds.clear()
            for call in calls:
                # No early exit on an empty ``bound``: ``sys.exc_info()[1]``
                # needs no ``except ... as`` name.
                bound = self.bound_at(call)
                bound_method = isinstance(call.func, ast.Attribute)
                for function in self.helper_functions(call):
                    positional, names = self._params(function, bound_method)
                    tainted = self._tainted.setdefault(id(function), set())
                    hits = {
                        positional[i] for i, arg in enumerate(call.args)
                        if i < len(positional) and not isinstance(arg, ast.Starred)
                        and self.is_exception_expr(arg, bound)
                    } | {
                        kw.arg for kw in call.keywords
                        if kw.arg in names and self.is_exception_expr(kw.value, bound)
                    }
                    if hits - tainted:
                        tainted |= hits
                        changed = True
        self._rebinds.clear()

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
        names: set[str] = set(self._tainted.get(key, ()))
        self._rebinds[key] = names
        changed = True
        while changed:
            changed = False
            for node in ast.walk(function):
                if isinstance(node, (ast.For, ast.AsyncFor)) \
                        and self.enclosing_function(node) is function:
                    for target in self._loop_bindings(node, names) - names:
                        names.add(target)
                        changed = True
                    continue
                if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
                    continue
                if self.enclosing_function(node) is not function:
                    continue
                target_node = node.targets[0]
                # ``tail = await gather(..., return_exceptions=True)``: the
                # result list, and each element, can be an exception (S7-2).
                if isinstance(target_node, ast.Name) and target_node.id not in names \
                        and is_gather_with_exceptions(node.value):
                    names.add(target_node.id)
                    changed = True
                    continue
                # ``_, err, _ = sys.exc_info()``: the middle element.
                if isinstance(target_node, ast.Tuple) and is_exc_info_call(node.value) \
                        and len(target_node.elts) >= 2 \
                        and isinstance(target_node.elts[1], ast.Name) \
                        and target_node.elts[1].id not in names:
                    names.add(target_node.elts[1].id)
                    changed = True
                    continue
                if not isinstance(target_node, ast.Name):
                    continue
                target = target_node.id
                if target in names:
                    continue
                handlers = self._handler_names(node)
                if self.is_exception_expr(node.value, handlers | names):
                    names.add(target)
                    changed = True
        return names

    @staticmethod
    def _loop_bindings(loop: ast.AST, names: set[str]) -> set[str]:
        """Loop targets that take an element of a bound result list:
        ``for r in tail``, ``for i, r in enumerate(tail)``,
        ``for p, r in zip(pages, tail)``."""
        def results(expr: ast.AST) -> bool:
            return isinstance(expr, ast.Name) and expr.id in names

        it, target = loop.iter, loop.target
        if results(it) and isinstance(target, ast.Name):
            return {target.id}
        if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name)
                and isinstance(target, ast.Tuple)):
            return set()
        elts = target.elts
        if it.func.id == "enumerate" and it.args and results(it.args[0]) \
                and len(elts) == 2 and isinstance(elts[1], ast.Name):
            return {elts[1].id}
        if it.func.id == "zip" and len(it.args) == len(elts):
            return {
                elt.id for arg, elt in zip(it.args, elts)
                if results(arg) and isinstance(elt, ast.Name)
            }
        return set()

    def text_names(self, function: ast.AST) -> set[str]:
        """Names in ``function`` assigned exception TEXT (see "WIDENED")."""
        key = id(function)
        if key in self._texts:
            return self._texts[key]
        names: set[str] = set()
        self._texts[key] = names
        changed = True
        while changed:
            changed = False
            for node in ast.walk(function):
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and node.value is not None:
                    target, value = node.target, node.value
                else:
                    continue
                if not isinstance(target, ast.Name) or target.id in names:
                    continue
                if self.enclosing_function(node) is not function:
                    continue
                if self.carries_text(value, names):
                    names.add(target.id)
                    changed = True
        return names

    def carries_text(self, expr: ast.AST, texts: set[str]) -> bool:
        bound = self.bound_at(expr)
        if self.is_exception_expr(expr, bound):
            return False  # a re-bound exception, reported as ``bare`` instead
        if self.unsafe_renderings(expr):
            return True
        if self.wrapped_exceptions(expr, bound):
            return True
        return any(
            isinstance(node, ast.Name) and node.id in texts and not self.is_safe(node)
            for node in ast.walk(expr)
        )

    def text_name_uses(self, expr: ast.AST, for_log: bool = False) -> list[str]:
        """Unredacted uses of a text name inside ``expr``."""
        texts = self.text_names(self.enclosing_function(expr))
        if not texts:
            return []
        return [
            node.id for node in ast.walk(expr)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
            and node.id in texts and not self.is_safe(node, allow_stored=not for_log)
        ]

    def wrapped_exceptions(self, expr: ast.AST, bound: set[str]) -> list[ast.AST]:
        """Exception expressions inside ``expr`` (not ``expr`` itself) reached
        only through container nodes, so they reach the log unrendered."""
        found = []
        for node in ast.walk(expr):
            if node is expr or not self.is_exception_expr(node, bound):
                continue
            if self.rendering(node) is not None or self.is_safe(node):
                continue
            current, wrapped = node, True
            while current is not expr:
                parent = self.parents[current]
                if not isinstance(parent, WRAPPERS) or (
                        isinstance(parent, ast.IfExp) and current is parent.test):
                    wrapped = False
                    break
                current = parent
            if wrapped:
                found.append(node)
        return found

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
            # ``sys.exc_info()[0]`` is the exception TYPE, not its text.
            if is_exc_info_call(expr.value) and isinstance(expr.slice, ast.Constant) \
                    and expr.slice.value == 0:
                return False
            return Module.is_exception_expr(expr.value, bound)
        if isinstance(expr, ast.Attribute) and expr.attr in EXCEPTION_TEXT_ATTRS:
            return Module.is_exception_expr(expr.value, bound)
        # ``None if task.cancelled() else task.exception()``: either branch.
        if isinstance(expr, ast.IfExp):
            return (Module.is_exception_expr(expr.body, bound)
                    or Module.is_exception_expr(expr.orelse, bound))
        return is_exc_info_call(expr) or is_task_exception_call(expr)

    def is_safe(self, node: ast.AST, allow_stored: bool = True) -> bool:
        """Under a redactor, or a marker on the node's line. A log rendering
        passes ``allow_stored=False``: the stored-text marker vouches for a
        stored value, not for a log line (S8-7)."""
        lineno = getattr(node, "lineno", None)
        if lineno is not None and (
            LOCAL_TEXT_MARKER in self.lines[lineno - 1]
            or (allow_stored and STORED_TEXT_MARKER in self.lines[lineno - 1])
        ):
            return True
        return any(self.is_redactor_call(ancestor) for ancestor in self.ancestors(node))

    def rendering(self, node: ast.AST) -> str | None:
        """Label ``node`` if it renders exception text, else ``None``."""
        renderer = self.traceback_renderer(node)
        if renderer is not None:
            return f"traceback.{renderer}()"
        if isinstance(node, (ast.FormattedValue, ast.Call, ast.BinOp, ast.keyword,
                             ast.Attribute)):
            # No early exit on an empty ``bound``: ``sys.exc_info()[1]`` needs
            # no ``except ... as`` name (f88y3.13).
            bound = self.bound_at(node)
        else:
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
            if name in ("str", "repr", "format") or self.is_logger_call(parent):
                return True
        if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Mod):
            return True
        if isinstance(parent, ast.Tuple) and isinstance(
            self.parents.get(parent), ast.BinOp
        ):
            return True
        return isinstance(parent, ast.keyword) and parent.arg == "detail"

    def unsafe_renderings(self, root: ast.AST, for_log: bool = False) -> list[tuple[int, str]]:
        found = []
        for node in ast.walk(root):
            label = self.rendering(node)
            if label is None or self.is_safe(node, allow_stored=not for_log):
                continue
            lineno = getattr(node, "lineno", None) or getattr(
                self.parents.get(node), "lineno", 0)
            found.append((lineno, label))
        return found

    def unsafe_handoffs(self, root: ast.AST) -> list[tuple[int, str]]:
        """Calls that receive an exception whole and are not accounted for."""
        found = []
        for node in ast.walk(root):
            if not isinstance(node, ast.Call):
                continue
            bound = self.bound_at(node)
            exc = lambda expr: self.is_exception_expr(expr, bound)  # noqa: E731
            hits = [
                ast.unparse(arg) for arg in node.args
                if not isinstance(arg, ast.Starred) and exc(arg)
            ] + [
                f"{kw.arg}={ast.unparse(kw.value)}" for kw in node.keywords
                if kw.arg and exc(kw.value)
            ]
            if not hits:
                continue
            name = call_name(node)
            if self.is_redactor_call(node) or name in TYPE_INSPECTORS:
                continue
            if self.is_logger_call(node):
                continue
            if isinstance(node.func, ast.Name) and name in self.functions:
                continue  # followed: its parameter is an exception expression
            if self.rendering(node) is not None or self.is_safe(node):
                continue  # reported (or exempted) as a rendering
            lines = self.lines[node.lineno - 1:(node.end_lineno or node.lineno)]
            if any(HANDOFF_MARKER in line for line in lines):
                continue
            found.append((node.lineno, f"{name}({', '.join(hits)})"))
        return found

    # -- persisted sinks (f88y3.14) --------------------------------------
    def _stored_safe(self, node: ast.AST, sink_lines: tuple[str, ...] = ()) -> bool:
        """Safe to STORE: under a redactor, or a stored-text marker on the
        node's own line or the sink's. A local-text marker does not count."""
        if any(STORED_TEXT_MARKER in line for line in sink_lines):
            return True
        lineno = getattr(node, "lineno", None)
        if lineno is not None and STORED_TEXT_MARKER in self.lines[lineno - 1]:
            return True
        return any(self.is_redactor_call(ancestor) for ancestor in self.ancestors(node))

    def _stored_attribute_text(self, node: ast.AST) -> str | None:
        """``e.message`` / ``e.strerror`` style text of an exception (f88y3.18)."""
        if not (isinstance(node, ast.Attribute) and node.attr in STORED_EXCEPTION_TEXT_ATTRS):
            return None
        if not self.is_exception_expr(node.value, self.bound_at(node)):
            return None
        return ast.unparse(node)

    def _stored_renderings(self, root: ast.AST, sink_lines=()) -> list[tuple[int, str]]:
        found = []
        for node in ast.walk(root):
            label = self.rendering(node) or self._stored_attribute_text(node)
            if label is None or self._stored_safe(node, sink_lines):
                continue
            lineno = getattr(node, "lineno", None) or getattr(
                self.parents.get(node), "lineno", 0)
            found.append((lineno, label))
        return found

    def _collection_addition(self, node: ast.AST):
        """``(name, value)`` for ``name.append(value)`` and friends, else None."""
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            return None
        call = node.value
        if not (isinstance(call.func, ast.Attribute) and call.func.attr in COLLECTION_ADDERS
                and isinstance(call.func.value, ast.Name) and call.args):
            return None
        return call.func.value, call.args[-1]

    def _helper_text_calls(self, value: ast.AST, sink_lines=()) -> list[ast.Call]:
        """Module helper or method calls in ``value`` whose result is
        exception text: given an exception and returning text from it, or
        returning text from their own ``except`` block (f88y3.18)."""
        found = []
        bound = self.bound_at(value)
        for node in ast.walk(value):
            if not isinstance(node, ast.Call):
                continue
            functions = self.helper_functions(node)
            if not functions or self._stored_safe(node, sink_lines):
                continue
            hits = [a for a in [*node.args, *(k.value for k in node.keywords)]
                    if self.is_exception_expr(a, bound)]
            if any(self._helper_returns_own_text(f) for f in functions) or (
                hits and any(self._helper_returns_text(f) for f in functions)
            ):
                found.append(node)
        return found

    def stored_text_names(self, function: ast.AST) -> set[str]:
        """Like ``text_names``, but only a redactor or a stored-text marker
        makes an assignment safe (a local-text marker does not)."""
        key = id(function)
        if key in self._stored_texts:
            return self._stored_texts[key]
        names: set[str] = set()
        self._stored_texts[key] = names
        changed = True
        while changed:
            changed = False
            for node in ast.walk(function):
                is_addition = False
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and node.value is not None:
                    target, value = node.target, node.value
                elif self._collection_addition(node) is not None:
                    # ``errors.append(f"... {e}")``: the list now holds text.
                    target, value = self._collection_addition(node)
                    is_addition = True
                else:
                    continue
                if not isinstance(target, ast.Name) or target.id in names:
                    continue
                if self.enclosing_function(node) is not function:
                    continue
                if not is_addition and self.is_exception_expr(value, self.bound_at(value)):
                    continue  # a re-bound exception (``err = e``), not text
                if self._stored_renderings(value) or self._stored_exceptions(value) or any(
                    isinstance(n, ast.Name) and n.id in names and not self._stored_safe(n)
                    for n in ast.walk(value)
                ) or self._helper_text_calls(value):
                    names.add(target.id)
                    changed = True
        return names

    def _stored_exceptions(self, value: ast.AST, sink_lines=()) -> list[ast.AST]:
        """``value`` itself, or a node reached from it only through container
        nodes, that IS an exception (not its text: that is a rendering)."""
        bound = self.bound_at(value)
        found = []
        for node in ast.walk(value):
            if not self.is_exception_expr(node, bound) or self._stored_safe(node, sink_lines):
                continue
            if any(self.rendering(sub) is not None for sub in ast.walk(node)):
                continue  # ``e.args[0]``: reported as the rendering ``e.args``
            current, wrapped = node, True
            while current is not value:
                parent = self.parents[current]
                if not isinstance(parent, WRAPPERS) or (
                        isinstance(parent, ast.IfExp) and current is parent.test):
                    wrapped = False
                    break
                current = parent
            if wrapped:
                found.append(node)
        return found

    def _helper_returns_text(self, function: ast.AST) -> bool:
        texts = self.stored_text_names(function)
        for node in ast.walk(function):
            if not (isinstance(node, ast.Return) and node.value is not None):
                continue
            if self.enclosing_function(node) is not function:
                continue
            if self._stored_renderings(node.value) or any(
                isinstance(n, ast.Name) and n.id in texts and not self._stored_safe(n)
                for n in ast.walk(node.value)
            ):
                return True
        return False

    def _helper_returns_own_text(self, function: ast.AST) -> bool:
        """A ``return`` inside one of the function's own ``except`` blocks
        hands back that exception's text (f88y3.18)."""
        key = ("own", id(function))
        if key in self._stored_texts:
            return bool(self._stored_texts[key])
        self._stored_texts[key] = set()
        texts = self.stored_text_names(function)
        for node in ast.walk(function):
            if not (isinstance(node, ast.Return) and node.value is not None):
                continue
            if self.enclosing_function(node) is not function:
                continue
            if not any(isinstance(a, ast.ExceptHandler) for a in self.ancestors(node)):
                continue
            if self._stored_renderings(node.value) or self._stored_exceptions(node.value) or any(
                isinstance(n, ast.Name) and n.id in texts and not self._stored_safe(n)
                for n in ast.walk(node.value)
            ):
                self._stored_texts[key] = {"own"}
                return True
        return False

    def _stored_text_in(self, value: ast.AST, sink_lines) -> list[tuple[int, str]]:
        found = list(self._stored_renderings(value, sink_lines))
        texts = self.stored_text_names(self.enclosing_function(value))
        for node in ast.walk(value):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) \
                    and node.id in texts and not self._stored_safe(node, sink_lines):
                found.append((node.lineno, node.id))
        for node in self._stored_exceptions(value, sink_lines):
            found.append((node.lineno, ast.unparse(node)))
        for node in self._helper_text_calls(value, sink_lines):
            found.append((node.lineno, ast.unparse(node)))
        return found

    def _persisted_sink(self, node: ast.AST):
        """``(label, values)`` when ``node`` stores text, else None."""
        if isinstance(node, ast.Call):
            name = call_name(node)
            if name in self.sink_names:
                return name, [*node.args, *(kw.value for kw in node.keywords)]
            if name == "setattr" and len(node.args) == 3 \
                    and isinstance(node.args[1], ast.Constant) \
                    and node.args[1].value in PERSISTED_FIELDS:
                return f"setattr({node.args[1].value!r})", [node.args[2]]
            if name and (name[:1].isupper() or name in KEYWORD_SINK_CALLS):
                stored = [kw for kw in node.keywords if kw.arg in PERSISTED_FIELDS]
                if stored:
                    return f"{name}({stored[0].arg}=)", [kw.value for kw in stored]
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr in PERSISTED_FIELDS:
                    return f".{target.attr}", [node.value]
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
                        and target.slice.value in PERSISTED_FIELDS:
                    return f"[{target.slice.value!r}]", [node.value]
                # ``row.details = json.dumps({...})``: the column stores the JSON.
                if isinstance(target, ast.Attribute) and isinstance(node.value, ast.Call) \
                        and call_name(node.value) == "dumps":
                    return f".{target.attr} = dumps", [node.value]
        if isinstance(node, ast.Dict):
            # ``{"error": ...}``: a failure record appended to a stored list
            # (journal ``after_value``, task ``details``, probe history).
            pairs = [
                (key.value, value) for key, value in zip(node.keys, node.values)
                if isinstance(key, ast.Constant) and key.value in PERSISTED_FIELDS
            ]
            if pairs:
                return f"{{{pairs[0][0]!r}}}", [value for _, value in pairs]
        return None

    def _node_lines(self, node: ast.AST) -> tuple[str, ...]:
        start = getattr(node, "lineno", 1)
        return tuple(self.lines[start - 1:(getattr(node, "end_lineno", None) or start)])

    def persisted_sink_leaks(self, root: ast.AST) -> list[tuple[int, str]]:
        """Exception text that reaches a stored sink (see "PERSISTED SINKS").

        A stored-text marker excuses the argument whose own lines carry it,
        not the whole call (f88y3.18)."""
        found = []
        for node in ast.walk(root):
            sink = self._persisted_sink(node)
            if sink is None:
                continue
            label, values = sink
            for value in values:
                for lineno, what in self._stored_text_in(value, self._node_lines(value)):
                    found.append((lineno, f"{label}: {what}"))
        return found
