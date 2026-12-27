"""The MCP server's vendored log scrubber is at least as strict as the backend's.

Beads enhancedchannelmanager-f88y3.32, f88y3.35 and f88y3.37. The MCP image
is built from ``mcp-server/`` alone, so ``mcp-server/log_redaction.py``
carries a stdlib-only copy of the backend's log scrubber
(``log_utils._redact_persistent_string`` and everything it calls) instead of
importing it. Three checks keep the copy honest, in the backend suite, where
both are importable:

1. **Closure.** Starting from ``_redact_persistent_string``, every function,
   pattern and constant the backend scrubber reaches (across ``log_utils``,
   ``obfuscate``, ``cloud_storage.upload_security`` and
   ``credential_sentinel``) must exist in the MCP module under the same name
   and be the same: a function's syntax tree (docstrings, annotations and the
   imports of those backend modules removed, ``obfuscate.X`` read as ``X``),
   a pattern's text and flags, a constant's value. A rule added to the
   backend chain, or an edit to one it already has, fails here until it is
   copied. Only :data:`MCP_OWN` (the registered-value store, which has its own
   bounds in the MCP process) is exempt, and is tested by behaviour below.
2. **Corpus.** Every string in the backend's own redaction tests
   (:data:`CORPUS_MODULES`: string literals, module constants and
   ``parametrize`` values) is run
   through both scrubbers, and every token the backend removes must be gone
   from the MCP output too.
3. **Registered values.** A registered value is removed by MCP in every
   spelling the backend sweeps (``log_utils._sensitive_forms``: raw,
   percent-encoded, ``+``-encoded, JSON-escaped and quote-doubled).

Two more checks close what the syntax-tree comparison cannot see
(enhancedchannelmanager-f88y3.41): every stdlib name a copied function reads
is the backend's own object in the MCP module (``quote`` is
``urllib.parse.quote``) and no builtin it calls is shadowed, and every
copied function is the definition in the MCP file itself, not a
``functools.wraps`` stub (``inspect.getsource`` follows ``__wrapped__``) or
a function bound from elsewhere. The copy itself must be exactly what
``scripts/sync_mcp_log_redaction.py`` generates (f88y3.39).

The secrets are built from patterned parts (docs/pytest_conventions.md).
"""
import ast
import builtins
import functools
import importlib.util
import inspect
import re
import textwrap
import types
import urllib.parse
from pathlib import Path

import pytest

import credential_sentinel
import log_utils
import obfuscate
from cloud_storage import upload_security

TESTS_DIR = Path(__file__).resolve().parents[1]
MCP_MODULE_PATH = TESTS_DIR.parents[1] / "mcp-server" / "log_redaction.py"

BACKEND_MODULES = (log_utils, obfuscate, upload_security, credential_sentinel)
# How the backend chain refers to its sibling modules inside a function.
IMPORT_ALIASES = {
    "obfuscate": obfuscate,
    "cloud_storage.upload_security": upload_security,
    "credential_sentinel": credential_sentinel,
    "log_utils": log_utils,
}
ROOTS = (
    (log_utils, "_redact_persistent_string"),
    (log_utils, "_sensitive_forms"),
    # The httpx and httpcore record rewrite (bead evoj1).
    (log_utils, "_redact_http_client_message"),
    (log_utils, "HTTP_CLIENT_LOGGER_NAMES"),
    # Hierarchy membership for that rewrite (bead obyyh).
    (log_utils, "is_http_client_logger"),
)
# Reached by the backend chain but implemented by the MCP module itself.
MCP_OWN = frozenset({"get_registered_sensitive_value_forms"})

CORPUS_MODULES = (
    "unit/test_f88y3_24_xtream_log_shapes.py",
    "unit/test_f88y3_26_url_credential_shapes.py",
    "unit/test_f88y3_26_outbound_scrub.py",
    "unit/test_f88y3_29_log_sink_redaction.py",
    "unit/test_f88y3_34_webhook_secret_shapes.py",
    "unit/test_f88y3_38_scrubber_gaps.py",
    "unit/test_f88y3_40_nested_encoded_webhooks.py",
    "unit/test_poaft_wrapped_urls_and_short_hook_tokens.py",
    "unit/test_jnxki_partial_encoding.py",
    "unit/test_log_diagnostic_redaction.py",
    "unit/test_webhook_path_token_redaction.py",
    "security/test_alert_method_secret_log_scrub.py",
    "security/test_engine_log_redaction.py",
    "security/test_persistent_log_credential_urls.py",
    "security/test_f88y3_12_backup_log_redaction.py",
    "routers/test_webhook_alert_method_api.py",
)
_MAX_CORPUS_TEXT = 20_000


def _load_mcp_module(name="ecm_mcp_log_redaction"):
    spec = importlib.util.spec_from_file_location(name, MCP_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mcp_redaction():
    return _load_mcp_module()


# ---------------------------------------------------------------------------
# 1. Closure
# ---------------------------------------------------------------------------

def _is_backend_import(node) -> bool:
    if isinstance(node, ast.Import):
        return all(alias.name in IMPORT_ALIASES for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return node.module in IMPORT_ALIASES
    return False


class _Normalize(ast.NodeTransformer):
    """Drop what may differ between the copies without changing behaviour."""

    def _strip_docstring(self, node):
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]

    def visit_FunctionDef(self, node):
        self._strip_docstring(node)
        node.returns = None
        self.generic_visit(node)
        return node

    def visit_arg(self, node):
        node.annotation = None
        return node

    def visit_Import(self, node):
        return None if _is_backend_import(node) else node

    def visit_ImportFrom(self, node):
        return None if _is_backend_import(node) else node

    def visit_Attribute(self, node):
        self.generic_visit(node)
        if isinstance(node.value, ast.Name) and node.value.id in IMPORT_ALIASES:
            return ast.copy_location(ast.Name(id=node.attr, ctx=node.ctx), node)
        return node


def _function_tree(fn) -> ast.FunctionDef:
    return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]


def _normalized_dump(fn) -> str:
    return _normalized_source_dump(textwrap.dedent(inspect.getsource(fn)))


def _normalized_source_dump(source: str) -> str:
    tree = _Normalize().visit(ast.parse(source).body[0])
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and not node.body:
            node.body = [ast.Pass()]
    return ast.dump(tree, include_attributes=False)


def _references(fn, module):
    """``(module, name)`` for every global a function reads, resolved."""
    tree = _function_tree(fn)
    local_imports = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in IMPORT_ALIASES:
            for alias in node.names:
                local_imports[alias.asname or alias.name] = (IMPORT_ALIASES[node.module], alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in IMPORT_ALIASES:
                    local_imports[alias.asname or alias.name] = (IMPORT_ALIASES[alias.name], None)
    refs = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            target = local_imports.get(node.value.id)
            target_module = target[0] if target else getattr(module, node.value.id, None)
            if target_module in BACKEND_MODULES:
                refs.append((target_module, node.attr))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in local_imports and local_imports[node.id][1] is not None:
                refs.append(local_imports[node.id])
            elif node.id in vars(module):
                refs.append((module, node.id))
    return refs


def _reached():
    """Every backend ``name -> (module, object)`` the scrubber chain reaches."""
    reached, queue = {}, list(ROOTS)
    collisions = []
    while queue:
        module, name = queue.pop()
        obj = getattr(module, name)
        if isinstance(obj, types.ModuleType):
            continue
        if name in reached:
            if reached[name][1] is not obj and not _same_value(reached[name][1], obj):
                collisions.append(name)
            continue
        if callable(obj) and not isinstance(obj, re.Pattern) and inspect.getmodule(obj) not in BACKEND_MODULES:
            continue  # stdlib (quote, unquote, ...)
        reached[name] = (module, obj)
        if name in MCP_OWN:
            continue
        if inspect.isfunction(obj):
            queue.extend(_references(obj, inspect.getmodule(obj)))
    return reached, collisions


def _same_value(ours, theirs) -> bool:
    if isinstance(theirs, re.Pattern):
        return isinstance(ours, re.Pattern) and (ours.pattern, ours.flags) == (theirs.pattern, theirs.flags)
    if inspect.isfunction(theirs):
        return inspect.isfunction(ours) and _normalized_dump(ours) == _normalized_dump(theirs)
    if isinstance(theirs, tuple):
        return isinstance(ours, tuple) and len(ours) == len(theirs) and all(
            _same_value(a, b) for a, b in zip(ours, theirs)
        )
    return type(ours) is type(theirs) and ours == theirs


def test_closure_walk_reaches_the_whole_chain():
    """Instrument check: the walk sees the rules the chain is known to call."""
    reached, collisions = _reached()
    assert collisions == []
    for name in (
        "redact_secrets", "_SECRET_KV_RE", "_MASK_RULES", "redact_text_url_credentials",
        "_URL_RE", "_redact_token_path_segments", "_webhook_secret_segments",
        "_redact_xc_path_shapes", "_redact_schemeless_userinfo", "_SCHEMELESS_USERINFO_RE",
        "_redact_reencoded_urls", "_redact_decoded_url_layer", "_TELEGRAM_BOT_TOKEN_RE",
        "URL_CREDENTIAL_QUERY_KEYS", "_LOG_EXTRA_QUERY_KEYS", "_XC_KINDS",
        "REDACTION_SENTINEL", "_sensitive_forms", "get_registered_sensitive_value_forms",
        "_redact_http_client_message", "_HTTP_CLIENT_URL_RE", "journal_url_origin",
        "_HOSTNAME_RE", "JOURNAL_URL_UNPARSEABLE", "HTTP_CLIENT_LOGGER_NAMES",
        "is_http_client_logger", "HTTP_CLIENT_LOGGER_ROOTS",
    ):
        assert name in reached, name
    assert len(reached) > 60


def test_mcp_copies_every_rule_the_backend_chain_reaches(mcp_redaction):
    reached, _collisions = _reached()
    missing = sorted(name for name in reached if not hasattr(mcp_redaction, name))
    differ = sorted(
        name for name, (_module, theirs) in reached.items()
        if name not in MCP_OWN and hasattr(mcp_redaction, name)
        and not _same_value(getattr(mcp_redaction, name), theirs)
    )
    assert (missing, differ) == ([], []), (
        "mcp-server/log_redaction.py is out of step with the backend scrubber; "
        "copy these from the backend module named in the closure walk"
    )


# ---------------------------------------------------------------------------
# 1a. Bindings the syntax-tree comparison cannot see (enhancedchannelmanager-f88y3.41)
#
# The closure walk compares copied definitions by source, and skips stdlib
# and builtin names. ``inspect.getsource`` follows ``__wrapped__``, so a
# ``functools.wraps`` stub bound over a copied function showed the original's
# source; a rebound ``quote`` or a shadowed builtin was never looked at.
# ---------------------------------------------------------------------------

_MISSING = object()


def _code_global_names(fn) -> set:
    """Every global name a function's code (nested code included) reads."""
    names, stack = set(), [fn.__code__]
    while stack:
        code = stack.pop()
        names.update(code.co_names)
        stack.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    return names


def _foreign_binding_problems(mcp) -> list:
    """Stdlib and builtin names the chain reads that the MCP module binds differently."""
    reached, _collisions = _reached()
    problems = []
    for name, (_module, obj) in sorted(reached.items()):
        if name in MCP_OWN or not inspect.isfunction(obj):
            continue
        backend_globals = obj.__globals__
        for ref in sorted(_code_global_names(obj)):
            if ref in reached:
                continue
            theirs = backend_globals.get(ref, _MISSING)
            ours = vars(mcp).get(ref, _MISSING)
            if theirs is _MISSING:
                builtin = getattr(builtins, ref, _MISSING)
                if builtin is not _MISSING and ours is not _MISSING and ours is not builtin:
                    problems.append((name, ref, "shadows a builtin"))
                continue
            if isinstance(theirs, types.ModuleType):
                if theirs in BACKEND_MODULES:
                    continue
            elif not (callable(theirs) and inspect.getmodule(theirs) not in BACKEND_MODULES):
                continue  # a backend constant: compared by the closure walk when reached
            if ours is not theirs:
                problems.append((name, ref, "is not the backend's binding"))
    return problems


def test_stdlib_and_builtin_bindings_are_the_backend_objects(mcp_redaction):
    """``m.quote is urllib.parse.quote``, ``m.re is re``, and no builtin the
    chain calls is shadowed, for every such name a copied function reads."""
    assert _foreign_binding_problems(mcp_redaction) == []


def test_binding_check_reads_the_stdlib_names():
    """Instrument check: the names the bead lists are among those checked."""
    reached, _collisions = _reached()
    read = set()
    for name, (_module, obj) in reached.items():
        if name not in MCP_OWN and inspect.isfunction(obj):
            read |= _code_global_names(obj)
    assert {"quote", "unquote", "urlsplit", "parse_qsl", "urlencode", "json", "ipaddress", "len"} <= read


@pytest.mark.parametrize("ref, replacement", [
    ("quote", lambda value, safe="/", **kwargs: value),
    ("urlsplit", lambda url, *args, **kwargs: urllib.parse.urlsplit("http://x")),
    ("len", lambda value: 0),
    ("any", lambda values: False),
])
def test_binding_check_detects_a_rebound_or_shadowed_name(ref, replacement):
    mcp = _load_mcp_module("ecm_mcp_log_redaction_rebound_" + ref)
    setattr(mcp, ref, replacement)
    assert any(problem[1] == ref for problem in _foreign_binding_problems(mcp))


def _mcp_function_problem(name, ours, mcp) -> str:
    """Why ``ours`` is not the copied definition in the MCP file, or ``""``."""
    if not inspect.isfunction(ours):
        return "not a function"
    if hasattr(ours, "__wrapped__"):
        return "carries __wrapped__"
    if ours.__qualname__ != name or ours.__name__ != name:
        return "is %s" % ours.__qualname__
    if ours.__module__ != mcp.__name__ or ours.__code__.co_filename != str(MCP_MODULE_PATH):
        return "is not defined in mcp-server/log_redaction.py"
    return ""


def test_copied_functions_are_the_definitions_in_the_mcp_file(mcp_redaction):
    reached, _collisions = _reached()
    problems = sorted(
        (name, _mcp_function_problem(name, getattr(mcp_redaction, name), mcp_redaction))
        for name, (_module, obj) in reached.items()
        if name not in MCP_OWN and inspect.isfunction(obj)
        and _mcp_function_problem(name, getattr(mcp_redaction, name), mcp_redaction)
    )
    assert problems == []


def test_a_wraps_stub_over_a_copied_function_is_detected():
    """Instrument check: the stub has the original's source through
    ``__wrapped__`` (so the syntax-tree check alone passes it) but returns
    its input unscrubbed."""
    mcp = _load_mcp_module("ecm_mcp_log_redaction_wraps_stub")
    original = mcp._redact_authority_userinfo

    @functools.wraps(original)
    def stub(netloc):
        return netloc

    mcp._redact_authority_userinfo = stub
    assert _same_value(mcp._redact_authority_userinfo, obfuscate._redact_authority_userinfo)
    assert _mcp_function_problem("_redact_authority_userinfo", stub, mcp) == "carries __wrapped__"


def test_a_function_bound_from_elsewhere_is_detected():
    mcp = _load_mcp_module("ecm_mcp_log_redaction_foreign")
    mcp._redact_authority_userinfo = obfuscate._redact_authority_userinfo
    assert _mcp_function_problem("_redact_authority_userinfo", mcp._redact_authority_userinfo, mcp)


def test_redact_text_is_the_persistent_log_scrub(mcp_redaction):
    """``redact_text`` runs the copied chain, not a scrubber of its own."""
    tree = _function_tree(mcp_redaction.redact_text)
    calls = [n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    assert calls == ["_redact_persistent_string"]


def test_equality_check_detects_a_changed_rule(mcp_redaction):
    """Instrument check: a one-token edit to a copied function is a difference."""
    source = textwrap.dedent(inspect.getsource(obfuscate._redact_authority_userinfo))
    mutated = source.replace("REDACTED + netloc", "netloc + netloc")
    assert mutated != source
    theirs = _normalized_dump(obfuscate._redact_authority_userinfo)
    assert _normalized_source_dump(mutated) != theirs
    assert _normalized_source_dump(source) == theirs
    assert _normalized_dump(mcp_redaction._redact_authority_userinfo) == theirs


# ---------------------------------------------------------------------------
# 1b. The sync script (enhancedchannelmanager-f88y3.39)
# ---------------------------------------------------------------------------

SYNC_SCRIPT_PATH = TESTS_DIR.parents[1] / "scripts" / "sync_mcp_log_redaction.py"


@pytest.fixture(scope="module")
def sync_script():
    spec = importlib.util.spec_from_file_location("ecm_sync_mcp_log_redaction", SYNC_SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcp_copy_is_what_the_sync_script_generates(sync_script):
    """The check mode CI relies on: a stale copy is a one-command fix,
    ``python scripts/sync_mcp_log_redaction.py``."""
    current = MCP_MODULE_PATH.read_text(encoding="utf-8")
    rendered = sync_script.render(current)
    assert rendered == current, "run: python scripts/sync_mcp_log_redaction.py"


def test_sync_script_walks_from_the_same_roots(sync_script):
    assert {name for _module, name in sync_script.ROOTS} == {name for _module, name in ROOTS}
    assert sync_script.MCP_OWN == MCP_OWN


def _backend_copy(tmp_path):
    for _name, relpath in [
        ("credential_sentinel", "credential_sentinel.py"),
        ("cloud_storage.upload_security", "cloud_storage/upload_security.py"),
        ("obfuscate", "obfuscate.py"),
        ("log_utils", "log_utils.py"),
    ]:
        target = tmp_path / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((TESTS_DIR.parent / relpath).read_text(encoding="utf-8"), encoding="utf-8")
    return tmp_path


def test_sync_check_detects_a_changed_backend_rule(sync_script, tmp_path):
    """Instrument check: a one-token edit to a copied backend function, and a
    new rule the chain calls, both change what the script generates."""
    backend = _backend_copy(tmp_path)
    current = MCP_MODULE_PATH.read_text(encoding="utf-8")
    assert sync_script.render(current, backend) == current
    path = backend / "obfuscate.py"
    source = path.read_text(encoding="utf-8")
    mutated = source.replace("return REDACTED + netloc[last.start():]", "return netloc")
    assert mutated != source
    path.write_text(mutated, encoding="utf-8")
    assert sync_script.render(current, backend) != current
    path.write_text(source.replace(
        "    if not text or (\"\\n\" not in text and \"\\r\" not in text):",
        "    text = _poaft_probe(text)\n"
        "    if not text or (\"\\n\" not in text and \"\\r\" not in text):",
    ) + "\n\ndef _poaft_probe(text):\n    return text\n", encoding="utf-8")
    rendered = sync_script.render(current, backend)
    assert "def _poaft_probe(text):" in rendered


def test_sync_check_refuses_a_name_the_mcp_module_does_not_import(sync_script, tmp_path):
    backend = _backend_copy(tmp_path)
    path = backend / "obfuscate.py"
    source = path.read_text(encoding="utf-8")
    path.write_text(source.replace(
        "def _unfinished_head_part(head: str) -> int:\n",
        "def _unfinished_head_part(head: str) -> int:\n    hashlib.sha256(b'')\n",
    ), encoding="utf-8")
    with pytest.raises(sync_script.SyncError, match="hashlib"):
        sync_script.render(MCP_MODULE_PATH.read_text(encoding="utf-8"), backend)


def test_sync_cli_check_mode_reports_a_stale_copy_and_writes_nothing(sync_script, tmp_path, monkeypatch):
    stale = MCP_MODULE_PATH.read_text(encoding="utf-8").replace(
        "_WRAPPED_URL_MAX_JOINS = 64", "_WRAPPED_URL_MAX_JOINS = 65", 1,
    )
    target = tmp_path / "log_redaction.py"
    target.write_text(stale, encoding="utf-8")
    monkeypatch.setattr(sync_script, "MCP_MODULE_PATH", target)
    assert sync_script.main(["--check"]) == 1
    assert target.read_text(encoding="utf-8") == stale
    assert sync_script.main([]) == 0
    assert target.read_text(encoding="utf-8") == MCP_MODULE_PATH.read_text(encoding="utf-8")
    assert sync_script.main(["--check"]) == 0


# ---------------------------------------------------------------------------
# 2. Corpus
# ---------------------------------------------------------------------------

def _strings(value, out, depth=0):
    if depth > 6:
        return
    if isinstance(value, str):
        if 3 <= len(value) <= _MAX_CORPUS_TEXT:
            out.add(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            _strings(key, out, depth + 1)
            _strings(item, out, depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _strings(item, out, depth + 1)
    elif hasattr(value, "values") and type(value).__name__ == "ParameterSet":
        _strings(tuple(value.values), out, depth + 1)


def _harvest(relative: str) -> set:
    path = TESTS_DIR / relative
    name = "ecm_parity_corpus_" + re.sub(r"\W", "_", relative)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found: set = set()
    # Literals written inline in a test body, then the values the module
    # builds (constants and ``parametrize`` arguments, f-strings included).
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Constant):
            _strings(node.value, found)
    holders = [module] + [v for k, v in vars(module).items() if isinstance(v, type) and k.startswith("Test")]
    for holder in holders:
        for key, value in vars(holder).items():
            if key.startswith("__"):
                continue
            if callable(value):
                for mark in getattr(value, "pytestmark", []):
                    if mark.name == "parametrize" and len(mark.args) > 1:
                        _strings(mark.args[1], found)
            elif holder is module:
                _strings(value, found)
    return found


_TOKEN_RE = re.compile(r"[A-Za-z0-9]{3,}")


def _leaks(text: str, backend_out: str, mcp_out: str) -> list:
    removed = {t for t in _TOKEN_RE.findall(text) if t not in backend_out}
    return sorted(t for t in removed if t in mcp_out)


@pytest.fixture(scope="module")
def corpus():
    return {relative: _harvest(relative) for relative in CORPUS_MODULES}


def test_corpus_harvest_is_not_empty(corpus):
    """Instrument check: every listed module yields strings that the backend scrubs."""
    for relative, texts in corpus.items():
        scrubbed = [t for t in texts if log_utils._redact_persistent_string(t) != t]
        assert scrubbed, relative
    assert sum(len(texts) for texts in corpus.values()) > 500


def test_corpus_check_detects_a_weaker_scrubber(corpus):
    """Instrument check: a scrubber that skips one backend rule leaks on the corpus."""
    log_utils._reset_sensitive_values_for_tests()
    texts = set().union(*corpus.values())

    def weaker(text):
        return obfuscate.redact_text_url_credentials(upload_security.redact_secrets(text))

    leaked = [t for t in texts if _leaks(t, log_utils._redact_persistent_string(t), weaker(t))]
    assert leaked


@pytest.mark.parametrize("relative", CORPUS_MODULES)
def test_mcp_removes_every_token_the_backend_removes(mcp_redaction, corpus, relative):
    log_utils._reset_sensitive_values_for_tests()
    with mcp_redaction._registered_lock:
        mcp_redaction._registered.clear()
    failures = []
    for text in sorted(corpus[relative]):
        backend_out = log_utils._redact_persistent_string(text)
        mcp_out = mcp_redaction.redact_text(text)
        leaked = _leaks(text, backend_out, mcp_out)
        if leaked:
            failures.append((text[:160], leaked[:5]))
        # Failing closed hides a broken copy (a NameError is "strict" too).
        if mcp_out == mcp_redaction.REDACTED and backend_out != log_utils.REDACTION_SENTINEL:
            failures.append((text[:160], "MCP failed closed"))
    assert failures[:10] == [], "%d corpus strings leak through MCP" % len(failures)


# ---------------------------------------------------------------------------
# 3. Registered values
# ---------------------------------------------------------------------------

_REGISTERED = "Rg" * 4 + "Fk\"q'&/ +%" + "Zz" * 3


def test_registered_value_is_removed_in_every_backend_spelling():
    mcp = _load_mcp_module("ecm_mcp_log_redaction_registry")
    mcp.register_sensitive_values(_REGISTERED)
    forms = log_utils._sensitive_forms(_REGISTERED)
    assert len(forms) == 6
    for form in sorted(forms):
        text = "upstream said <" + form + "> twice"
        assert form not in mcp.redact_text(text), form
        assert mcp.redact_text(text) == "upstream said <" + mcp.REDACTED + "> twice"


def test_short_and_sentinel_values_are_not_registered():
    mcp = _load_mcp_module("ecm_mcp_log_redaction_registry_short")
    mcp.register_sensitive_values("Ab3", mcp.REDACTED, None, "")
    assert mcp.get_registered_sensitive_value_forms() == ()


def test_registry_is_bounded():
    mcp = _load_mcp_module("ecm_mcp_log_redaction_registry_bound")
    for index in range(mcp._MAX_REGISTERED + 5):
        mcp.register_sensitive_values("Bd" * 5 + "%04d" % index)
    assert len(mcp._registered) == mcp._MAX_REGISTERED
    assert "Bd" * 5 + "0000" not in mcp.get_registered_sensitive_value_forms()


def test_sentinel_matches_the_backend(mcp_redaction):
    assert mcp_redaction.REDACTED == log_utils.REDACTION_SENTINEL


def test_both_scrubbers_leave_clean_text_alone(mcp_redaction):
    clean = "[MCP] GET /api/channels failed: 404 Not Found http://ecm:6100/api/channels?page=2"
    assert mcp_redaction.redact_text(clean) == clean
    assert log_utils._redact_persistent_string(clean) == clean
