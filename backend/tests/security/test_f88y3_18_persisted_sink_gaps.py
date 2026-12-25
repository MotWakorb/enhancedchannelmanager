"""The persisted-sink guard's gaps, and the schedule-validator refusal text
(bead enhancedchannelmanager-f88y3.18, SEC-8 review S8-2, S8-5 and S8-7).

WHAT WAS WRONG
--------------

The f88y3.14 sink guard (``_exception_text_ast.persisted_sink_leaks``) saw a
``TaskResult``, a journal or notification call and a ``.message`` /
``.error`` field, but not:

* other stored field names (``last_error``, ``description``,
  ``validation_error``, ...), a stored field passed as a KEYWORD to an ORM
  row or a result object, ``setattr(row, "error", ...)``, ``row.details =
  json.dumps(...)`` or task progress;
* exception text collected in a list and stored later, a helper (including a
  ``self.`` method) that returns it, a sink imported under another name, or
  exception attributes such as ``e.message`` and ``e.strerror``;
* a stored-text marker on ONE argument of a multi-line call excused all of
  them, and the same marker excused a LOG rendering (S8-7).

The widened guard found real leaks: ``tls/acme_client.py`` stored the raw
ACME or network error as the certificate result, which becomes the stored
last renewal error and the API message.

The schedule and run parameter validators' ``ValueError`` text was stored
and returned as is (``task_engine``'s ``ScheduleParameterError``, the
channel pipeline's selected-execution row, the tasks router's 422 detail),
on the strength of a marker that said "ECM's own fixed refusal text". That
held for the ``raise`` statements in the validators, but not for a
``ValueError`` a dependency raised inside one (S8-5).

WHAT THIS PINS
--------------

* A bite test for each new sink shape, and that the safe spellings pass.
* VALIDATOR GUARD: every ``raise`` a validator reaches, in its own module or
  through an ``import`` of a backend module, carries no exception text.
* ``log_utils.validator_refusal_text`` keeps a refusal only when the
  innermost frame that raised it is ECM backend source, and the three
  storing call sites use it.
* Runtime: the ACME client's stored error and the tasks router's refusal
  detail carry no secret from the underlying exception.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from tests.security._exception_text_ast import Module
from tests.security.test_channels_router_log_redaction import (
    SECRETS,
    UNREGISTERED_URL,
    _error,
)

BACKEND = Path(__file__).resolve().parents[2]


def _sink_leaks(source: str) -> list[str]:
    module = Module(source)
    return sorted(
        {f"{lineno}: {label}" for lineno, label in module.persisted_sink_leaks(module.tree)},
        key=lambda s: (int(s.split(":")[0]), s),
    )


def _sample(*body: str, prefix: str = "") -> str:
    """``body`` lines start at line 5 plus the lines of ``prefix``, inside an
    ``except ... as e``."""
    return prefix + "def run():\n  try:\n    pass\n  except Exception as e:\n" + "".join(
        f"    {line}\n" for line in body
    )


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text[:400]!r}"


# ---------------------------------------------------------------------------
# The widened sink shapes (S8-2)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("body", "expected"), [
    # More stored field names.
    (["settings.last_error = str(e)"], ["5: .last_error: str(e)"]),
    (["row.failure_reason = f'x {e}'"], ["5: .failure_reason: f-string {e}"]),
    (["details['errors'] = [str(e)]"], ["5: ['errors']: str(e)"]),
    # A stored field passed as a keyword.
    (["session.add(TaskExecution(error=str(e)))"], ["5: TaskExecution(error=): str(e)"]),
    (["return CertificateResult(success=False, error=str(e))"],
     ["5: CertificateResult(error=): str(e)"]),
    (["JournalEntry(description=f'failed: {e}')"],
     ["5: JournalEntry(description=): f-string {e}"]),
    (["row.update(last_error=str(e))"], ["5: update(last_error=): str(e)"]),
    (["stmt.values(error=str(e))"], ["5: values(error=): str(e)"]),
    (["setattr(row, 'error', str(e))"], ["5: setattr('error'): str(e)"]),
    # A JSON column, and task progress.
    (["row.details = json.dumps({'detail': str(e)})"], ["5: .details = dumps: str(e)"]),
    (["self._set_progress(current_item=str(e))"], ["5: _set_progress: str(e)"]),
    # Exception attributes that carry upstream text.
    (["return TaskResult(success=False, error=e.message)"], ["5: TaskResult: e.message"]),
    (["row.error = e.strerror"], ["5: .error: e.strerror"]),
    # Safe spellings of the same shapes.
    (["session.add(TaskExecution(error=stored_exception_text(e)))"], []),
    (["setattr(row, 'error', 'fixed')"], []),
    (["setattr(row, 'name', str(e))"], []),
    (["row.details = json.dumps({'detail': 'fixed'})"], []),
    (["Widget(label=str(e))"], []),
    (["row.error = e.status_code"], []),
    (["return CertificateResult(success=False, error=validator_refusal_text(e))"], []),
])
def test_widened_sink_shapes_bite(body, expected):
    assert _sink_leaks(_sample(*body)) == expected


def test_a_collected_list_of_exception_text_is_stored_text():
    leaky = _sample(
        "errors.append(f'failed: {e}')",
        "return TaskResult(success=False, message='; '.join(errors))",
        prefix="errors = []\n",
    )
    assert "6: {'error'}" not in " ".join(_sink_leaks(leaky))
    assert any("TaskResult" in leak and "errors" in leak for leak in _sink_leaks(leaky))
    safe = leaky.replace("f'failed: {e}'", "stored_exception_text(e)")
    assert _sink_leaks(safe) == []


def test_a_method_helper_that_returns_exception_text_is_followed():
    source = (
        "class Task:\n"
        "    def _describe(self, exc):\n"
        "        return 'failed: ' + str(exc)\n"
        "\n"
        "    def run(self):\n"
        "        try:\n"
        "            pass\n"
        "        except Exception as e:\n"
        "            return TaskResult(success=False, error=self._describe(e))\n"
    )
    assert _sink_leaks(source) == ["9: TaskResult: self._describe(e)"]
    safe = source.replace("'failed: ' + str(exc)", "stored_exception_text(exc)")
    assert _sink_leaks(safe) == []


def test_a_helper_returning_text_from_its_own_except_is_followed():
    source = (
        "def _probe():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception as exc:\n"
        "        return str(exc)\n"
        "\n"
        "def run():\n"
        "    return TaskResult(success=False, error=_probe())\n"
    )
    assert _sink_leaks(source) == ["8: TaskResult: _probe()"]


@pytest.mark.parametrize("alias", [
    "from journal import log_entry as record\n",
    "import journal\nrecord = journal.log_entry\n",
])
def test_a_sink_under_another_name_is_a_sink(alias):
    lines = alias.count("\n")
    leaks = _sink_leaks(_sample("record(category='task', message=str(e))", prefix=alias))
    assert leaks == [f"{5 + lines}: record: str(e)"]


def test_a_local_redactor_wrapper_counts_as_a_redactor():
    prefix = (
        "def _redact(settings, text):\n"
        "    return redact_secret_values(text, (settings.dns_api_token,))\n"
    )
    safe = _sample("return CertificateResult(error=_redact(s, f'failed: {e}'))", prefix=prefix)
    assert _sink_leaks(safe) == []
    # A wrapper with any non-redacting return is not a redactor.
    leaky_prefix = prefix.replace(
        "    return redact_secret_values",
        "    if not text:\n        return text\n    return redact_secret_values",
    )
    leaky = _sample("return CertificateResult(error=_redact(s, f'failed: {e}'))",
                    prefix=leaky_prefix)
    assert _sink_leaks(leaky) == ["9: CertificateResult(error=): f-string {e}"]


def test_a_stored_marker_excuses_only_its_own_argument():
    body = [
        "return ActionResult(",
        "    description=f'x {e}',  # stored-exception-text: fixed text by construction",
        "    error=str(e),",
        ")",
    ]
    assert _sink_leaks(_sample(*body)) == ["7: ActionResult(description=): str(e)"]


def test_a_stored_marker_no_longer_excuses_a_log_rendering():
    """S8-7: a log line needs a redactor or the local-text marker."""
    module = Module(_sample(
        "logger.error('x %s', str(e))  # stored-exception-text: fixed text by construction"
    ))
    assert module.unsafe_renderings(module.tree, for_log=True) == [(5, "str(e)")]
    assert module.unsafe_renderings(module.tree) == []
    local = Module(_sample("logger.error('x %s', str(e))  # local-exception-text: x"))
    assert local.unsafe_renderings(local.tree, for_log=True) == []


# ---------------------------------------------------------------------------
# S8-5: the validator guard
# ---------------------------------------------------------------------------
VALIDATOR_NAMES = frozenset({"validate_schedule_parameters", "validate_run_parameters"})


def _module_path(dotted: str) -> Path | None:
    for candidate in (BACKEND / (dotted.replace(".", "/") + ".py"),
                      BACKEND / dotted.replace(".", "/") / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


class _Source:
    """One parsed backend module: its functions and backend imports."""

    def __init__(self, path: Path):
        self.path = path
        self.module = Module(path.read_text())
        self.functions: dict[str, list[ast.AST]] = {}
        self.imports: dict[str, tuple[str, str]] = {}
        for node in ast.walk(self.module.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (node.module, alias.name)


def _validator_reach() -> list[tuple[_Source, ast.AST]]:
    """Every function a task validator reaches: its own module's functions
    and methods called by name, ``self.`` or ``cls.``, and functions imported
    from another backend module (followed the same way)."""
    sources: dict[Path, _Source] = {}

    def source(path: Path) -> _Source:
        if path not in sources:
            sources[path] = _Source(path)
        return sources[path]

    pending: list[tuple[_Source, ast.AST]] = []
    for path in sorted((BACKEND / "tasks").glob("*.py")):
        parsed = source(path)
        for name in VALIDATOR_NAMES:
            pending.extend((parsed, function) for function in parsed.functions.get(name, []))
    assert pending, "no task validator found: the guard has nothing to check"

    seen: set[int] = set()
    reached = []
    while pending:
        parsed, function = pending.pop()
        if id(function) in seen:
            continue
        seen.add(id(function))
        reached.append((parsed, function))
        for call in ast.walk(function):
            if not isinstance(call, ast.Call):
                continue
            target = call.func
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) \
                    and target.value.id in ("self", "cls"):
                name = target.attr
            elif isinstance(target, ast.Name):
                name = target.id
            else:
                continue
            if name in parsed.functions:
                pending.extend((parsed, f) for f in parsed.functions[name])
            elif name in parsed.imports:
                module_name, imported = parsed.imports[name]
                path = _module_path(module_name)
                if path is not None:
                    other = source(path)
                    pending.extend((other, f) for f in other.functions.get(imported, []))
    return reached


def _raise_problems(parsed: _Source, function: ast.AST) -> list[str]:
    """A ``raise`` whose exception carries exception text, or that re-raises
    a caught exception by name."""
    module = parsed.module
    problems = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        where = f"{parsed.path.relative_to(BACKEND)}:{node.lineno}"
        if module.is_exception_expr(node.exc, module.bound_at(node)):
            problems.append(f"{where}: re-raises a caught exception")
            continue
        for _, label in module.unsafe_renderings(node.exc):
            problems.append(f"{where}: {label}")
        for name in module.text_name_uses(node.exc):
            problems.append(f"{where}: text name {name}")
    return problems


def test_the_validator_guard_reaches_across_modules():
    reached = {
        (str(parsed.path.relative_to(BACKEND)), getattr(function, "name", ""))
        for parsed, function in _validator_reach()
    }
    assert ("selected_pipeline_rules.py", "load_selected_rule_snapshots") in reached
    assert ("tasks/dbas_restore.py", "validate_run_parameters") in reached


def test_no_validator_raise_carries_exception_text():
    problems = [p for parsed, f in _validator_reach() for p in _raise_problems(parsed, f)]
    assert problems == []


@pytest.mark.parametrize(("raise_line", "expected"), [
    ("raise ValueError(f'bad value: {e}')", "f-string {e}"),
    ("raise ValueError(str(e)) from e", "str(e)"),
    ("raise e", "re-raises a caught exception"),
])
def test_the_validator_raise_check_bites(raise_line, expected):
    path = BACKEND / "tasks" / "_f88y3_18_probe_never_committed.py"
    parsed = _Source.__new__(_Source)
    parsed.path = path
    parsed.module = Module(_sample(raise_line))
    function = next(n for n in ast.walk(parsed.module.tree) if isinstance(n, ast.FunctionDef))
    problems = _raise_problems(parsed, function)
    assert len(problems) == 1 and problems[0].endswith(expected), problems
    literal = Module(_sample("raise ValueError(f'rule_ids must be unique, got {len(ids)}')"))
    parsed.module = literal
    function = next(n for n in ast.walk(literal.tree) if isinstance(n, ast.FunctionDef))
    assert _raise_problems(parsed, function) == []


# ---------------------------------------------------------------------------
# S8-5: the runtime origin check
# ---------------------------------------------------------------------------
def _raised_from(filename: str, message: str) -> ValueError:
    code = compile(f"raise ValueError({message!r})", filename, "exec")
    try:
        exec(code, {})  # noqa: S102 - a fixed one-line raise, to give the frame a filename
    except ValueError as error:
        return error
    raise AssertionError("the probe did not raise")


def test_validator_refusal_text_keeps_ecm_own_refusal():
    from log_utils import validator_refusal_text

    error = _raised_from(str(BACKEND / "tasks" / "probe.py"), "rule_ids must be unique")
    assert validator_refusal_text(error) == "rule_ids must be unique"


@pytest.mark.parametrize("filename", [
    "/usr/lib/python3.12/json/decoder.py",
    str(BACKEND / ".venv" / "lib" / "python3.12" / "site-packages" / "dep" / "parse.py"),
    "<string>",
])
def test_validator_refusal_text_maps_a_dependency_error(filename):
    from log_utils import validator_refusal_text

    text = validator_refusal_text(_raised_from(filename, f"bad {UNREGISTERED_URL}"))
    _assert_clean(text)
    assert text == "ValueError (see the server log for details)"


@pytest.mark.parametrize("filename", ["<string>", "<frozen dep>", "dep/parse.py"])
def test_validator_refusal_text_maps_a_pseudo_or_relative_filename_run_from_the_backend(
    filename, monkeypatch
):
    """Production runs from the backend directory (``cd /app``), and so do the
    gate and CI. A filename that is not absolute (exec'd or generated code
    reports ``<string>``) must not resolve against that directory and pass
    as ECM's own source."""
    from log_utils import validator_refusal_text

    monkeypatch.chdir(BACKEND)
    text = validator_refusal_text(_raised_from(filename, f"bad {UNREGISTERED_URL}"))
    _assert_clean(text)
    assert text == "ValueError (see the server log for details)"


def test_validator_refusal_text_maps_a_real_stdlib_parse_error():
    from log_utils import validator_refusal_text

    with pytest.raises(ValueError) as caught:
        json.loads("{" + UNREGISTERED_URL)
    text = validator_refusal_text(caught.value)
    _assert_clean(text)
    assert text == "JSONDecodeError (see the server log for details)"


def test_the_refusal_storing_sites_use_the_origin_check():
    for relative in ("task_engine.py", "routers/tasks.py", "tasks/channel_pipeline.py"):
        source = (BACKEND / relative).read_text()
        assert "validator_refusal_text(" in source, relative
    tasks_router = (BACKEND / "routers" / "tasks.py").read_text()
    assert "detail=str(e)" not in tasks_router


def test_the_tasks_router_never_returns_a_dependency_error_as_the_refusal():
    from routers import tasks as tasks_router

    # Raised inside a dependency and quoting its input; re-raising it here
    # keeps the dependency's frame innermost.
    dependency_error = _raised_from(
        "/usr/lib/python3/dist-packages/dep/parse.py", f"cannot parse {UNREGISTERED_URL}"
    )

    class _Task:
        @classmethod
        def validate_schedule_parameters(cls, parameters):
            raise dependency_error

        validate_run_parameters = validate_schedule_parameters

    class _Registry:
        def get_task_class(self, task_id):
            return _Task

    with patch("task_registry.get_registry", return_value=_Registry()):
        for check in (tasks_router._validate_schedule_parameters,
                      tasks_router._validate_run_parameters):
            with pytest.raises(HTTPException) as caught:
                check("probe_task", {"x": 1})
            assert caught.value.status_code == 422
            _assert_clean(str(caught.value.detail))


def test_the_tasks_router_keeps_a_validator_own_refusal():
    from routers import tasks as tasks_router

    class _Task:
        @classmethod
        def validate_schedule_parameters(cls, parameters):
            raise ValueError("rule_ids must be unique")

    class _Registry:
        def get_task_class(self, task_id):
            return _Task

    with patch("task_registry.get_registry", return_value=_Registry()):
        with pytest.raises(HTTPException) as caught:
            tasks_router._validate_schedule_parameters("probe_task", {})
    assert caught.value.detail == "rule_ids must be unique"


# ---------------------------------------------------------------------------
# Runtime: the ACME client's stored error
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("step", ["request_certificate", "complete_challenge"])
async def test_acme_failure_stores_no_upstream_text(tmp_path, step):
    from tls.acme_client import ACMEClient

    client = ACMEClient("ops@example.invalid", staging=True,
                        account_key_path=tmp_path / "account.key")
    client.initialize = AsyncMock(side_effect=_error())
    result = await getattr(client, step)("ecm.example.invalid")
    assert result.success is False
    _assert_clean(result.error or "")
    assert result.error == "RuntimeError (see the server log for details)"
