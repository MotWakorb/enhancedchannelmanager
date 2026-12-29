"""Every FFmpeg/ffprobe spawn passes both input whitelists (bead enhancedchannelmanager-zazmk.4).

ECM runs ffmpeg and ffprobe on untrusted IPTV URLs, and Alpine's ffmpeg package
(bead fvbx4) registers protocols and capture devices ECM's own build never had
(SRT, RIST, SFTP, ZeroMQ, Blu-ray, ALSA, PulseAudio, V4L2, X11, KMS, ...). The
``-protocol_whitelist`` and ``-format_whitelist`` options are what keep that
surface unreachable, so this module reads the application source itself rather
than the whitelist constants: a new call site that forgets either option fails
here before it can ship.

How call sites are found (AST, not regex), over every non-test module under
``backend/``:

1. Every call to a process-spawning API (``asyncio.create_subprocess_exec``,
   ``subprocess.Popen``/``run``/..., ``os.exec*``/``spawn*``/``posix_spawn*``,
   ``os.system``/``popen``, and names imported from ``subprocess``) has its argv
   resolved: list literals, ``*cmd`` and ``cmd`` names traced to the enclosing
   function's (or module's) last ``cmd = [...]`` plus any later ``cmd += [...]``,
   and ``+`` concatenations of lists.
2. A spawn is an FFmpeg spawn when an argv element is, or resolves to, a string
   whose basename is ``ffmpeg`` or ``ffprobe`` (directly, after
   ``/usr/bin/timeout ...``, or via a variable holding the binary path,
   including ``shutil.which("ffmpeg")``).
3. For each input (each ``-i`` value; for ffprobe without ``-i``, its final
   positional argument) both options must appear after the program and before
   that input, each followed by a value built only from ``*_WHITELIST``
   constants.
4. Independently, every ``"ffmpeg"``/``"ffprobe"`` string in the application
   must belong to a call site from step 2, or be a ``shutil.which`` lookup
   argument. An argv built in a helper and spawned elsewhere, or a spawn API this
   module does not know, therefore fails as an unverified reference instead of
   passing silently.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
FFMPEG_PROGRAMS = frozenset({"ffmpeg", "ffprobe"})
WHITELIST_OPTIONS = ("-protocol_whitelist", "-format_whitelist")
SKIPPED_DIRECTORIES = frozenset(
    {"tests", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
)
SPAWN_ATTRIBUTES = frozenset(
    {
        "create_subprocess_exec",
        "create_subprocess_shell",
        "subprocess_exec",
        "subprocess_shell",
        "Popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "getoutput",
        "getstatusoutput",
        "system",
        "popen",
        "posix_spawn",
        "posix_spawnp",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    }
)
SPAWN_MODULES = frozenset({"asyncio", "subprocess", "os"})
# The five FFmpeg spawns that exist today. The detector must keep finding them:
# a scan that silently stops seeing call sites would otherwise pass vacuously.
KNOWN_CALL_SITES = {
    ("stream_prober.py", "_run_ffprobe_once"),
    ("stream_prober.py", "_run_resdet_pipeline"),
    ("stream_prober.py", "_detect_black_screen_sample"),
    ("routers/stream_preview.py", "_preview_response"),
    ("tasks/playback_probe.py", "_sample_stream"),
}
# "ffmpeg"/"ffprobe" strings that name something other than a program to run.
# Each entry is (path, enclosing function, string) and carries its reason.
NON_SPAWN_REFERENCES = {
    # The readiness check's label for the ``shutil.which("ffprobe")`` lookup in
    # _check_ffprobe: a metrics label and a response key, never argv.
    ("routers/health.py", "readiness_check", "ffprobe"),
    # The casefolded name of Dispatcharr's built-in FFmpeg stream profile in
    # BUILTIN_STREAM_PROFILE_NAMES (bead owwh7): a profile name compared with
    # the names Dispatcharr returns, never argv.
    ("locked_stream_profiles.py", "<module>", "ffmpeg"),
}


@dataclass
class CallSite:
    path: str
    function: str
    line: int
    program: str
    problems: list[str] = field(default_factory=list)


@dataclass
class ScanResult:
    call_sites: list[CallSite] = field(default_factory=list)
    unverified_references: list[str] = field(default_factory=list)

    def failures(self) -> list[str]:
        failures = [
            f"{site.path}:{site.line} ({site.function}): {problem}"
            for site in self.call_sites
            for problem in site.problems
        ]
        return failures + self.unverified_references


_CONDITIONAL = ast.Constant(value="<conditional whitelist option>")


def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }


def _enclosing_scope(node: ast.AST, parents: dict) -> ast.AST:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            return node
    return node


def _scope_name(scope: ast.AST) -> str:
    return getattr(scope, "name", "<module>")


def _subprocess_imports(tree: ast.Module) -> set[str]:
    """Local names bound by ``from subprocess|asyncio|os import <spawn>``."""
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module in SPAWN_MODULES
        for alias in node.names
        if alias.name in SPAWN_ATTRIBUTES
    }


def _is_spawn(call: ast.Call, imported: set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in imported
    if not isinstance(func, ast.Attribute) or func.attr not in SPAWN_ATTRIBUTES:
        return False
    if func.attr in {"subprocess_exec", "subprocess_shell"}:
        return True  # loop.subprocess_exec(...)
    root = func.value
    while isinstance(root, ast.Attribute):
        root = root.value
    return isinstance(root, ast.Name) and root.id in SPAWN_MODULES


class _Resolver:
    """Resolve argv expressions to element lists within one module."""

    def __init__(self, tree: ast.Module, parents: dict):
        self.tree = tree
        self.parents = parents

    def _bindings(self, scope: ast.AST, name: str, before: int) -> list[ast.AST]:
        """Assignments to ``name`` in ``scope`` before ``before``, in order."""
        found = []
        if isinstance(scope, ast.Module):
            # Module scope: top-level statements only, never function locals.
            candidates = scope.body
        else:
            candidates = ast.walk(scope)
        for node in candidates:
            if getattr(node, "lineno", before) >= before:
                continue
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets
            ):
                found.append(("assign", node))
            elif isinstance(node, ast.AnnAssign) and isinstance(
                node.target, ast.Name
            ) and node.target.id == name and node.value is not None:
                found.append(("assign", node))
            elif (
                isinstance(node, ast.AugAssign)
                and isinstance(node.op, ast.Add)
                and isinstance(node.target, ast.Name)
                and node.target.id == name
            ):
                found.append(("extend", node))
        found.sort(key=lambda item: (item[1].lineno, item[1].col_offset))
        last_assign = max(
            (i for i, (kind, _) in enumerate(found) if kind == "assign"),
            default=None,
        )
        if last_assign is None:
            return []
        return [node.value for _, node in found[last_assign:]]

    def name_values(self, name: ast.Name, context: ast.AST) -> list[ast.AST]:
        scope = _enclosing_scope(context, self.parents)
        values = self._bindings(scope, name.id, context.lineno)
        if not values and scope is not self.tree:
            values = self._bindings(self.tree, name.id, 10**9)
        return values

    def elements(self, node: ast.AST, context: ast.AST, depth: int = 0) -> list[ast.AST]:
        """Flatten an argv expression into its element nodes."""
        if depth > 8:
            return [node]
        if isinstance(node, (ast.List, ast.Tuple)):
            out = []
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    out.extend(self.elements(element.value, context, depth + 1))
                else:
                    out.append(element)
            return out
        if isinstance(node, ast.Starred):
            return self.elements(node.value, context, depth + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.elements(node.left, context, depth + 1) + self.elements(
                node.right, context, depth + 1
            )
        if isinstance(node, ast.Name):
            values = self.name_values(node, context)
            if values and all(
                isinstance(v, (ast.List, ast.Tuple, ast.BinOp, ast.IfExp))
                for v in values
            ):
                out = []
                for value in values:
                    if isinstance(value, ast.IfExp):
                        # A conditional extension: keep both branches so an
                        # ``-i`` in either is an input, but a whitelist option
                        # present on only some paths never counts.
                        for branch in (value.body, value.orelse):
                            out.extend(
                                _CONDITIONAL
                                if _literal(element) in WHITELIST_OPTIONS
                                else element
                                for element in self.elements(branch, context, depth + 1)
                            )
                    else:
                        out.extend(self.elements(value, context, depth + 1))
                return out
        return [node]

    def string_value(self, node: ast.AST, context: ast.AST) -> str | None:
        """A string constant, a name bound to one, or ``shutil.which(<str>)``."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "which"
            and node.args
        ):
            return self.string_value(node.args[0], context)
        if isinstance(node, ast.Name):
            values = self.name_values(node, context)
            if len(values) == 1:
                return self.string_value(values[0], context)
        return None


def _program(value: str | None) -> str | None:
    if value is None:
        return None
    base = value.strip().split()[0].rsplit("/", 1)[-1] if value.strip() else ""
    return base if base in FFMPEG_PROGRAMS else None


def _whitelist_value_ok(node: ast.AST) -> bool:
    """The option value is built only from ``*_WHITELIST`` constants."""
    if isinstance(node, ast.IfExp):
        return _whitelist_value_ok(node.body) and _whitelist_value_ok(node.orelse)
    if isinstance(node, ast.Name):
        return node.id.endswith("_WHITELIST")
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("_WHITELIST")
    return False


def _check_argv(elements: list[ast.AST], start: int, program: str, resolver, call) -> list[str]:
    literals = [_literal(element) for element in elements]
    inputs = [i + 1 for i in range(start + 1, len(elements) - 1) if literals[i] == "-i"]
    if not inputs and program == "ffprobe" and len(elements) > start + 1:
        inputs = [len(elements) - 1]
    if not inputs:
        return [f"{program} spawn has no identifiable input (-i)"]
    problems = []
    previous = start
    for input_index in inputs:
        window = range(previous + 1, input_index)
        for option in WHITELIST_OPTIONS:
            positions = [i for i in window if literals[i] == option]
            if not positions:
                problems.append(
                    f"{program} input at argv[{input_index}] is not preceded by {option}"
                )
                continue
            value_index = positions[-1] + 1
            if value_index >= input_index or not _whitelist_value_ok(elements[value_index]):
                problems.append(
                    f"{option} value for argv[{input_index}] is not a *_WHITELIST constant"
                )
        previous = input_index
    return problems


def scan_source(source: str, path: str) -> ScanResult:
    tree = ast.parse(source, filename=path)
    parents = _parents(tree)
    resolver = _Resolver(tree, parents)
    imported = _subprocess_imports(tree)
    result = ScanResult()
    covered: set[int] = set()  # id() of string nodes that belong to a call site

    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not _is_spawn(call, imported):
            continue
        elements = []
        for argument in call.args:
            elements.extend(resolver.elements(argument, call))
        for keyword in call.keywords:
            if keyword.arg == "args":
                elements.extend(resolver.elements(keyword.value, call))
        programs = [
            (index, _program(resolver.string_value(element, call)))
            for index, element in enumerate(elements)
        ]
        programs = [(index, name) for index, name in programs if name]
        if not programs:
            continue
        index, program = programs[0]
        site = CallSite(
            path=path,
            function=_scope_name(_enclosing_scope(call, parents)),
            line=call.lineno,
            program=program,
        )
        func = call.func
        attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if attr in {"create_subprocess_shell", "subprocess_shell", "system", "popen", "getoutput", "getstatusoutput"} or any(
            k.arg == "shell" and not (isinstance(k.value, ast.Constant) and k.value.value is False)
            for k in call.keywords
        ):
            site.problems.append(f"{program} must not be spawned through a shell")
        else:
            site.problems.extend(_check_argv(elements, index, program, resolver, call))
        result.call_sites.append(site)
        for element in elements:
            for node in ast.walk(element):
                covered.add(id(node))
            if isinstance(element, ast.Name):
                for value in resolver.name_values(element, call):
                    for node in ast.walk(value):
                        covered.add(id(node))

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if _program(node.value) is None or node.value.strip() != node.value or " " in node.value:
            continue
        if id(node) in covered:
            continue
        parent = parents.get(node)
        if (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Attribute)
            and parent.func.attr == "which"
        ):
            # shutil.which("ffprobe"): an availability lookup. A spawn that
            # uses its result is still checked through the variable it binds.
            continue
        function = _scope_name(_enclosing_scope(node, parents))
        if (path, function, node.value) in NON_SPAWN_REFERENCES:
            continue
        result.unverified_references.append(
            f"{path}:{node.lineno}: {node.value!r} is not part of a verified spawn argv"
        )
    return result


def scan_tree(root: Path) -> ScanResult:
    total = ScanResult()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if SKIPPED_DIRECTORIES & set(relative.parts[:-1]) or path.name.startswith("test_"):
            continue
        found = scan_source(path.read_text(encoding="utf-8"), relative.as_posix())
        total.call_sites.extend(found.call_sites)
        total.unverified_references.extend(found.unverified_references)
    return total


# --- the application ---------------------------------------------------------


def test_every_application_ffmpeg_spawn_whitelists_protocols_and_formats():
    result = scan_tree(BACKEND)
    assert result.failures() == []


def test_the_scan_still_finds_every_known_ffmpeg_call_site():
    found = {(site.path, site.function) for site in scan_tree(BACKEND).call_sites}
    assert KNOWN_CALL_SITES <= found, sorted(KNOWN_CALL_SITES - found)


# --- the guard itself: deliberately bad call sites must fail ------------------

GOOD_DIRECT = '''
import asyncio
async def probe(url):
    cmd = [
        "ffprobe", "-v", "error",
        "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST,
        "-format_whitelist", RELAY_FORMAT_WHITELIST,
        "-print_format", "json", url,
    ]
    return await asyncio.create_subprocess_exec(*cmd)
'''

BAD_SOURCES = {
    "direct argv missing -format_whitelist": '''
import asyncio
async def probe(url):
    return await asyncio.create_subprocess_exec(
        "ffmpeg", "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST, "-i", url, "-f", "null", "-"
    )
''',
    "whitelists after the input": '''
import subprocess
def preview(url):
    command = ["ffmpeg", "-i", url,
               "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST,
               "-format_whitelist", RELAY_FORMAT_WHITELIST, "-f", "mpegts", "-"]
    return subprocess.Popen(command)
''',
    "via /usr/bin/timeout without whitelists": '''
import asyncio
async def grab(url):
    return await asyncio.create_subprocess_exec(
        "/usr/bin/timeout", "--signal=KILL", "10s", "ffmpeg", "-nostdin", "-i", url, "pipe:1"
    )
''',
    "binary held in a which() variable": '''
import shutil, subprocess
FFMPEG = shutil.which("ffmpeg")
def run(url):
    return subprocess.run([FFMPEG, "-i", url, "-f", "null", "-"], check=True)
''',
    "binary held in a string constant": '''
import asyncio
FFPROBE_BIN = "/usr/bin/ffprobe"
async def probe(url):
    return await asyncio.create_subprocess_exec(FFPROBE_BIN, "-show_streams", url)
''',
    "whitelist value is a literal, not a constant": '''
import asyncio
async def probe(url):
    return await asyncio.create_subprocess_exec(
        "ffprobe", "-protocol_whitelist", "file,http,srt",
        "-format_whitelist", RELAY_FORMAT_WHITELIST, url
    )
''',
    "second input not whitelisted": '''
import asyncio
async def mix(a, b):
    return await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST,
        "-format_whitelist", RELAY_FORMAT_WHITELIST, "-i", a,
        "-i", b, "-f", "null", "-",
    )
''',
    "imported Popen name": '''
from subprocess import Popen as spawn
def preview(url):
    return spawn(["ffmpeg", "-i", url, "-f", "mpegts", "-"])
''',
    "shell string": '''
import subprocess
def preview(url):
    return subprocess.run("ffmpeg -i " + url, shell=True)
''',
    "argv built in a helper, spawned elsewhere": '''
import asyncio
def build(url):
    return ["ffmpeg", "-i", url, "-f", "null", "-"]
async def run(url):
    return await asyncio.create_subprocess_exec(*build(url))
''',
    "whitelists only on one branch of a later +=": '''
import subprocess
def preview(url, safe):
    command = ["ffmpeg"]
    command += [
        "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST,
        "-format_whitelist", RELAY_FORMAT_WHITELIST,
    ] if safe else []
    command += ["-i", url, "-f", "null", "-"]
    return subprocess.Popen(command)
''',
}


def test_a_compliant_spawn_passes():
    result = scan_source(GOOD_DIRECT, "fixture.py")
    assert [site.program for site in result.call_sites] == ["ffprobe"]
    assert result.failures() == []


@pytest.mark.parametrize("name", sorted(BAD_SOURCES))
def test_a_non_compliant_spawn_fails(name):
    result = scan_source(BAD_SOURCES[name], "fixture.py")
    assert result.failures(), name


def test_a_new_bad_call_site_in_a_copy_of_the_application_fails(tmp_path):
    """The real tree plus one new, unguarded module fails the application scan."""
    copy = tmp_path / "backend"
    for path in BACKEND.rglob("*.py"):
        relative = path.relative_to(BACKEND)
        if SKIPPED_DIRECTORIES & set(relative.parts[:-1]):
            continue
        target = copy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    assert scan_tree(copy).failures() == []
    (copy / "tasks/new_thumbnailer.py").write_text(
        BAD_SOURCES["direct argv missing -format_whitelist"]
    )
    failures = scan_tree(copy).failures()
    assert len(failures) == 1 and failures[0].startswith("tasks/new_thumbnailer.py:")
